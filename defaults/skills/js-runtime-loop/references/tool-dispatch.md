# Tool calls: from the model's reply to the result it reads

The path: `ModelStreamResult.tool_calls` → `runtime._record_assistant`
(normalize) → `runtime._record_tool_results` (hooks, approval) →
`turn_dispatch.dispatch_batch` (run) → `_run_call` (parse, run, cap, trace) →
back in `_record_tool_results` (batch cap, `tool_result` events, history records)
→ `TurnConvo.append` → the next model call sends them.

## Contents

- [1. Normalization: tool_calls.normalize_tool_call_batch](#1-normalization-tool_callsnormalize_tool_call_batch)
- [2. Argument repair and coercion: tool_args](#2-argument-repair-and-coercion-tool_args)
- [3. Hooks and approval](#3-hooks-and-approval)
- [4. Dispatch: turn_dispatch.dispatch_batch](#4-dispatch-turn_dispatchdispatch_batch)
- [5. One call: turn_dispatch._run_call](#5-one-call-turn_dispatch_run_call)
- [6. Back into the history](#6-back-into-the-history)
- [7. Result caps](#7-result-caps)
- [8. Error streaks](#8-error-streaks)
- [9. Cancellation inside a batch](#9-cancellation-inside-a-batch)
- [Recipes](#recipes)

## 1. Normalization: tool_calls.normalize_tool_call_batch

Input: `PendingToolCall(id, name, arg_chunks)` for each call in the reply.
Output: the retained calls plus `_ToolBatchStats(received, retained, duplicate,
invalid, repaired)`, logged as the `tool_call_batch_normalized` telemetry
record. Each repaired name also gets a `tool_name_repaired` record.

For each call, in order:

1. `registry.resolve(name)`. If that misses, `registry.repaired_name(name)`
   undoes a proxy-cloaked name. `canonical_tool_call_name` maps an alias back to
   the canonical name, so history never records an alias.
2. `repair_jsonish(raw)`. A parse failure sets `validation_error = "could not
   parse arguments: ..."`.
3. `tool.prepare_args(parsed)` (a tool's own shape mapping) →
   `tool_args.coerce_to_schema` → `tool_args.without_underscore_extras`.
4. Duplicate key: (canonical name, sorted compact JSON of the arguments).
   **Exact duplicates are dropped** (counted in `duplicate`). A dropped
   duplicate also loses its `ToolCallPart` when the assistant message is rewritten
   (`assistant_message_with_tool_calls`), along with any signed reasoning part
   after it. The model gets no result for that id, and the history never shows the call.
5. The history keeps the model's own argument text when nothing changed and it
   was a JSON object. That keeps the provider's prompt-cache prefix stable.
   Otherwise the compact repaired JSON is kept.
6. Unknown tool → `registry.unavailable_error(name)`, `unavailable=True`. If
   the reply also ran `tool_discovery(load="native:X")`, the error adds "A
   load in this same response cannot authorize a sibling call."
7. `tool_args.schema_error(arguments, schema)` runs jsonschema, cached per schema.
8. `registry.argument_refusal(tool, arguments)` applies tools.yaml argument bans
   (`refused=True`).
9. An invalid `write` holds its content (`held.hold_failed_call`), so the model
   can resend it with `from_held` instead of resending the whole file.
10. A repeated id gets `<id>_2`, `_3`... so each result answers exactly one call.
    `source_index` keeps the position in the batch.

Invalid calls **stay in the batch**. `_dispatch_tool_calls` turns their
`validation_error` into the result ("ERROR: invalid arguments for X: ...", or
the bare error for unavailable/refused). It counts it in the error tracker,
except for unavailable calls, and traces it.

## 2. Argument repair and coercion: tool_args

- `repair_jsonish(raw)`: tries raw, stripped, and a double-encoded string
  unwrapped. Each of those is tried with a closing `}` added and with trailing
  commas outside strings removed. `json.loads(strict=False)` lets raw newlines
  and tabs through. The result must be a dict.
- `coerce_to_schema(value, schema)`: only for a property whose declared types
  exclude `string`. `"[...]"` becomes a list or object when it parses to exactly
  that, and `"15"` becomes an int/number/bool/null when it parses as that type.
  It walks `properties` / `items` / `anyOf` / `oneOf` and leaves `$ref`
  unresolved.
- `TOOL_ARGUMENT_STRICT on` turns off repair and coercion (plain `json.loads`,
  must be an object).
- `canonical_tool_args` / `sanitize_assistant_message`: make sure the history's
  tool-call args are a JSON object. The SDK's integrity pass would blank
  anything else to `{}`, and the model would then see its own call as empty.

## 3. Hooks and approval

In `_record_tool_results`, before anything runs:

1. A `tool_scheduled` telemetry record for each call.
2. For each call: `events.emit("tool_call", id=, name=<canonical>, arguments=<canonical JSON text>)`.
   - `events.refusal_of(emission)` (the first refusal wins): the call becomes
     `validation_error=refusal, refused=True` and never runs. The model reads
     the refusal (`tool_call_refused`).
   - `events.arguments_of(emission)` (the last rewrite wins):
     `tool_calls.rewritten_call` re-validates the new arguments against the
     schema and the bans. If they fail, the call is refused. If they pass, the
     call **runs with the rewritten arguments while the history keeps the
     model's** (`tool_call_rewritten`).
3. Otherwise, with an approval set: `await context.tool_approval.refusal(call)`,
   one call at a time. If the approve callable raises, the call is refused
   ("ERROR: X was not run: the approval failed: ...").

Writing a guard: `on tool_call /exec <command>`. The command reads the event
JSON on stdin (`JS_EVENT` is in its environment). Exit 2 refuses, with the
first stderr line (else stdout) as the reason, `ERROR:`-prefixed. Exit 3
rewrites, with stdout a JSON object of new arguments. Hitting the timeout
refuses (`EXEC_TIMEOUT`). `hookexec.py`, `repl_hook_commands.py`.

## 4. Dispatch: turn_dispatch.dispatch_batch

```text
classify each call (skipping unresolvable/invalid):
  fan_out      = subagents.is_fan_out_handler(tool.handler)   # task
  async_leaves = inspect.iscoroutinefunction(tool.handler)    # MCP, tool_discovery
  sync leaves  = the rest

if async_leaves:                  # strict model order
    for each call: flush pending sync leaves (sync_calls), then await that one async/fan-out call
elif fan_out:                     # concurrent
    gather(each fan-out call as a task, sync_calls(all sync leaves))
else:
    sync_calls(all)
```

`sync_calls(calls)` runs `_dispatch_tool_calls` on a new one-thread
`ThreadPoolExecutor` (`js-runtime-leaf`) and awaits it through
`asyncio.shield`. Inside `_dispatch_tool_calls`:

1. Calls with `validation_error` get their error result right away.
2. Calls named `task` whose handler is *not* fan-out (a custom tool called
   `task`) run concurrently in a `js-runtime-task` pool. The stock `task` is
   fan-out and never reaches this step.
3. The rest are split by `_read_write_groups(indices, read_only)`:
   - consecutive calls where `limit > 1 and _is_read_only_call(...)` share a group
   - any other call is a group of its own
   - a group of more than one runs in a `js-runtime-read` pool of
     `min(PARALLEL_TOOLS_MAX, len(group))` and is waited on before the next group starts
4. Before starting, each queued call checks `progress.stopped` (set on ^C).

`_is_read_only_call` is False for an unresolvable call, an invalid call, or
arguments that do not parse. Otherwise it is `toolkit.core.call_is_read_only(tool,
args)`, which is `tool.read_only`, or `tool.read_only_when(args)` (an exception
there counts as not read-only).

Stock read-only tools: `read`, `fs_search`, `serper_search`, `docs_search`, `skill`, `jev`, `who`,
`tasks`, `pi_read`. Conditionally read-only: `fetch` (GET/HEAD with no `save`) and
`browse` (no `screenshot`). **Not read-only: `shell`, `write`, `patch`,
`remove`, kernel, `task`**.

Concurrent calls print their exchange whole (`trace_together=True`), so
interleaved output stays readable. A single call prints its header before it
runs.

Worked timing, from `scripts/offline_turn.py` (each tool sleeps 0.3 s):

```text
look(a) ran 0.03s-0.33s on js-runtime-read_0
look(b) ran 0.03s-0.33s on js-runtime-read_1
change(c) ran 0.33s-0.63s on js-runtime-leaf_0
look(d) ran 0.63s-0.93s on js-runtime-leaf_0
```

## 5. One call: turn_dispatch._run_call

`_CallWay` picks how the handler runs: `_ON_THREAD` (`toolkit.core.call_tool`),
`_ON_LOOP` (`call_tool_async`) or `_FAN_OUT` (`subagents.dispatch_fan_out_async`,
not scoped, no read reconciliation). Steps:

1. `repair_jsonish` again. On failure: `tool_error` record, result
   `ERROR: could not parse arguments for X: ...`.
2. `registry.resolve`. Unknown: `tool_unknown`, `registry.unavailable_error`
   (plus the held `write` content), capped.
3. `console.trace_call` (the header; deferred when concurrent).
4. The handler runs under `_call_scopes`: the turn's output sink, `call_scope(call_id)`,
   and `registry_scope` with `cell_call_observer`, so tool calls a kernel cell
   makes are traced and logged too.
5. Success: `tool_ok` (latency_ms). Exception: `tool_exception`, result
   `ERROR running X: Type: msg`. A `SnippetError` propagates and ends the run.
6. `as_output(result)`: `.model` is what the model gets, and `.whole` is what
   the operator sees.
7. `error_tracker.record(name, result)` adds the `<retry>` note to an ERROR.
8. `result_caps.cap_result(result, TOOL_RESULT_MAX, context=)` is the per-result
   cap, applied last. Inline spill past `TOOL_RESULT_INLINE_MAX` goes to the chat's `tool-results/`.
9. `reconcile_read_delivery`: when a cap clipped a `read`, its read coverage is
   narrowed to the lines actually delivered, so `patch` cannot edit lines the
   model never saw.
10. `console.trace_result`.

## 6. Back into the history

In `_record_tool_results`'s `finally`, which also runs on cancellation:

1. `dispatch_records` = the outcomes in `progress.records`, in model order.
2. `result_caps.cap_batch_results(results, PARALLEL_RESULTS_MAX, context=)`
   (200000 bytes for the whole batch). The biggest results lose bytes first:
   a clipped result is spilled whole to the chat's `tool-results/` and keeps a
   head and the notice naming the file ("over its share of
   PARALLEL_RESULTS_MAX"); one already spilled keeps its notice. Only when the
   file cannot be written is it cut with `[truncated: PARALLEL_RESULTS_MAX (N)
   reached]`. Read coverage is reconciled again. A call made the same 3, 5 or
   8 times in a row then gets the `repeated-tool-call` reminder after its
   result (`tool_calls.RepeatedCalls`).
3. `context.reads.settle()`.
4. For each: the `tool_result` event (`id`, canonical `name`, `result`), then
   `tool_result_messages.tool_result_record(id, name, result)` timestamped
   with when that call finished.
5. `convo.append(*records)`: **one append for the batch**, so its media
   follow all of its tool messages.

Before dispatch, `context.reads.keep_shown(_tool_results_in(messages))`
lets a repeated `read` return a stub naming the earlier result, but only
while that result is still in the history the model sees.

## 7. Result caps

| Setting (default) | Applies to | Where |
|---|---|---|
| `TOOL_RESULT_MAX` (262144) | one result; a ToolResult (MCP) past it spills its text to a file | `cap_result` in `_run_call` |
| `TOOL_RESULT_INLINE_MAX` (51200) | inline part before spilling to a file | `cap_result` |
| `PARALLEL_RESULTS_MAX` (200000) | sum of one batch | `cap_batch_results` |
| `TOOL_MEDIA_MAX` | media block data | `result_caps._cap_media` |
| `SHELL_OUTPUT_MAX` | shell's own output | `toolkit/shell.py` |

## 8. Error streaks

`tool_errors.ToolErrorTracker` (thread-safe, because leaves and fan-out record
from different threads):
- `record(tool, result)`: a non-ERROR result or an `Output` resets the
  tool's streak. An ERROR with the same signature as the last one adds to it.
  It returns the result as it was.
- `steer_due()` → `runtime._steer_off_repeated_errors` (once per streak, at
  `TOOL_ERRORS_MAX`). Nothing ends the turn.

## 9. Cancellation inside a batch

- `sync_calls` catches CancelledError: it sets `progress.stopped`, calls
  `context.stops.stop()` (see `ToolContext.stoppable`), then waits on the
  shielded future until the worker returns, and re-raises. Quitting ends that
  wait too (`abandon_stuck_calls`).
- The outer `except BaseException` in `dispatch_batch` cancels fan-out jobs and
  drains them (`gather(..., return_exceptions=True)` under shield).
- Child turns of a cancelled fan-out call get CancelledError and run their own
  exit path (`turn_end cancelled`, partial commit).

## Recipes

**Make a tool parallel-safe.** Give its `Tool(...)` `read_only=True`, or
`read_only_when=lambda args: ...`, only if it writes nothing. A wrong
`read_only` lets it run beside a later read of the file it changes.

**Serialize synchronous tools.** Fan-out calls can still run concurrently. Use `set PARALLEL_TOOLS_MAX 1`
(`at_least_one` reader: 0 becomes 1).

**Change the grouping rule.** Edit `_read_write_groups` and keep it pure. There
are tests in `tests/test_runtime_offline_integration.py` and
`tests/test_tool_runtime_smoke.py`.

**Make shell calls overlap.** That is the background mode of the shell tool
(`timeout` / handle, `SHELL_WAIT`), not dispatch. Dispatch keeps `shell`
exclusive because it can write anything.

**Block or reshape calls from a script.** `on tool_call /exec guard.sh` in
jsrc. It covers subagents too, through `RefusableOnly`. From Python, pass
`approve=` to `run_turn_async` / `Conversation.ask`.
