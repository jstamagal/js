---
name: js-runtime-loop
description: "How a js turn runs, from the user message to the final answer: runtime.run_turn_async, the model call and its retries (turn_call), streaming (turn_stream), tool-call normalization and parallel dispatch (tool_calls, tool_args, turn_dispatch), steering, ^C and what survives it, the events and `on` hooks, turn limits and output-cap recovery, %%PASS%%/%%LOOP%%/%%HALT%% and --loop (loop_controller), TurnSetting rows (turn_settings) and how they reach ToolContext and subagents, run_assembly and Conversation, and tracing a turn through debug.log / events.jsonl. Load it before you read, change, debug or test anything in js/runtime.py, js/turn_*.py, js/loop_controller.py, js/events.py, js/tool_calls.py, js/tool_args.py, js/conversation.py, js/run_assembly.py or js/debug_trace.py, or when someone asks why tools did or did not run in parallel, why a turn stopped, what a steer or ^C keeps, or how to drive a turn from Python."
---

# js runtime loop

A turn is one call of `js.runtime.run_turn_async(cfg, system, messages, telemetry, ...)`.
It streams a model call, records the reply, runs the reply's tool calls as one
batch, records the results, and calls the model again, until the model
answers without tool calls or a limit ends the turn. It mutates `messages` in
place; the caller saves them.

Everything runs on one asyncio event loop. Model I/O is async. Tool handlers
are sync and run on worker threads, so the loop stays free; `task` and
named-agent calls (fan-out) and async handlers (MCP tools, `tool_discovery`)
are awaited on the loop itself.

Paths below are relative to the js checkout. Line numbers drift, but names don't.

## The life of one turn

| # | Step | Where |
|---|------|-------|
| 1 | Settle the run once: Config + agent + model → `SettledRun` (system prompt, registry, `turn_kwargs()`) | `run_assembly.settle` |
| 2 | Append the user message, run the turn, save in `finally` | `Conversation.turn` (`-p`, swarm, subagents); `repl._do_turn` (REPL) |
| 3 | Apply login defaults and overrides, build the frozen `ModelRequest` | `runtime.with_login_defaults`, `runtime._turn_request` |
| 4 | Narrow the registry (`tool_ceiling`, alias profile), build `TurnConvo`, start an MCP host if the turn owns one, then `runnable` and `lazy_surface` | `run_turn_async` |
| 5 | Copy this turn's settings onto the ToolContext | `runtime._prepare_turn_context` → `turn_settings.install` |
| 6 | `turn_start` event; run line when TRACE is on; inside the `try`, restore the saved lazy tool surface | `TurnEvents.start`, `runtime._trace_banner`, `turn_surface.SurfaceJournal.restore` |
| 7 | Loop `for iteration in range(cfg.max_tool_iterations)` (`TURN_ROUNDS_MAX`, default 500) | `run_turn_async` |
| 8 | Model call: budget check (compaction), stream, retries, overflow / cap / reasoning / image recovery | `turn_call.ModelCaller.call`, `turn_budget.TurnBudget.fit` |
| 9 | Record the assistant message: drop cut-off tool args, normalize the batch, append to history + SDK convo, `response` event | `runtime._record_assistant`, `tool_calls.normalize_tool_call_batch` |
| 10 | No tool calls: a cap-cut reply gets a resume nudge (`OUTPUT_RESUMES_MAX`), else `turn_end` `stop` / `incomplete` | `runtime._send_resume_nudge` |
| 11 | `tool_call` event per call (hooks may refuse/rewrite), then `approve` per call | `runtime._record_tool_results` |
| 12 | Run the batch | `turn_dispatch.dispatch_batch` |
| 13 | Cap results per batch, narrow read coverage, `tool_result` events, append all results in one go | `_record_tool_results` (its `finally`) |
| 14 | `checkpoint()` off the loop (saves the session mid-turn) | `run_turn_async` |
| 15 | Repeated-error steer / end; then take a steer message at this tool boundary | `tool_errors.ToolErrorTracker`, `runtime._take_steer` |
| 16 | `finally`: close streams, reset context vars and turn status, close an MCP host the turn owns | `run_turn_async` |

Full step-by-step with every branch: [references/turn-walkthrough.md](references/turn-walkthrough.md).

### How a turn ends (`turn_end` reason)

`stop` · `incomplete` (cap or filter, no runnable calls, nudges spent) ·
`max_iterations` (`TURN_ROUNDS_MAX` rounds) · `retry_budget_exhausted`
(`ModelCaller.call` returned None) · `tool_error_limit` (same tool error after
the steer) · `error` (provider error or exception, propagates) · `cancelled`
(CancelledError / KeyboardInterrupt, propagates). Once the loop's `try`
is entered, every `turn_start` gets exactly one `turn_end`. A failure in the
few setup lines between `turn_start` and the `try` (run line, `CallLimits`,
`ToolErrorTracker`) leaves `turn_start` unpaired.

`TURN_ROUNDS_MAX` counts **loop rounds**, not HTTP requests. One round can
send several requests (retries, overflow resends, one escalated resend), and a
resume nudge uses up a round.

## Tool dispatch in one screen

1. `normalize_tool_call_batch`: resolve aliases, repair a proxy-cloaked name,
   repair the JSON (`tool_args.repair_jsonish`), coerce stringified values to the
   schema (`coerce_to_schema`), drop undeclared `_`-keys, **drop exact
   duplicates** (same tool + same arguments), then check for unknown tools,
   validate against the schema and apply tools.yaml argument bans, then cap at
   `REPLY_TOOL_CALLS_MAX` (50), make duplicate ids unique. Invalid calls stay
   in the batch with `validation_error` set. The model reads that error as the
   call's result.
2. Authorization is frozen to `registry.dispatch_registry()`, the surface that
   model call saw. A tool loaded by `tool_discovery` in the same reply cannot be
   called in that reply.
3. `dispatch_batch` sorts calls three ways:
   - **fan-out** (`task`, named agents; `_js_fan_out` on the handler): awaited on the loop
   - **async handler** (`inspect.iscoroutinefunction`; MCP, `tool_discovery`): awaited on the loop
   - **sync leaf** (everything else): run in `_dispatch_tool_calls` on a single `js-runtime-leaf` thread
4. Among sync leaves, **consecutive read-only calls run together** (pool
   `js-runtime-read`, up to `PARALLEL_TOOLS_MAX`, default 8). **Any other call
   runs alone**, after the calls before it. read, read, patch, read →
   [read ∥ read] → patch → read. Read-only means `Tool.read_only` or
   `read_only_when(args)`: `read`, `fs_search`, the web searches, `lsp`,
   `skill`, `jev`, a GET/HEAD `fetch` that saves nothing, `browse` without a
   screenshot. **`shell` is not read-only, so two shell calls never overlap.**
5. Batch with no async leaf: every fan-out call and the whole sync-leaf group
   run **concurrently** (so a `patch` can run beside a `task`). Batch with any
   async leaf: everything runs **in model order**, one fan-out/async call at a
   time, with the sync leaves between them flushed in order.
6. Results come back in model order. `tool_result` events and history records
   are written **after the whole batch finishes**, not as each call ends.

Deep dive, including caps, error streaks and read coverage: [references/tool-dispatch.md](references/tool-dispatch.md).

## Steering, ^C, and what survives

- **Steer** = a user message appended at a tool boundary,
  after a batch's results, when another round follows. The model reads it
  before its next call. It never interrupts a running call or stream. The REPL,
  `-p` and swarm mark it `"steered": True`, so `last_user_message_index` does
  not treat it as the start of a new turn. Subagent steers (window lines, job
  inbox) carry no such flag.
- REPL `STEER_MODE` (default `now`): `now` puts lines typed mid-turn in
  `steer_inbox`, the turn takes them at its next boundary, and leftovers run
  as one message after the turn. `batch` joins the lines queued behind a turn
  into one message. `one` queues each line as its own turn.
- `-p` steers with finished background-task notes only (a protocol client
  adds its own `PromptClient.steer`). ACP has no steer verb:
  a `cancel` followed by a prompt within `ACP_STEER_TIMEOUT` (2s) steers
  instead of cancelling (`acp_agent.Agent.cancel`).
- **^C mid-stream**: `StreamSink.commit_partial` appends what streamed as an
  assistant record with `incomplete_reason: "cancelled"`.
- **^C mid-batch**: queued calls never start. Running sync calls cannot be
  killed as threads, so `_interrupt_inflight` kills the shell command's process
  tree, interrupts the kernel cell and stops `fs_search`, then waits for them.
  Finished results are recorded. The REPL then saves, marks `turn_interrupted`
  and gives calls that never ran orphan results
  (`memory.balance_orphaned_tool_calls`). A turn with no progress is discarded
  and marked `turn_aborted`.
- `-p`: SIGTERM is raised as KeyboardInterrupt, the run exits 130, and
  `Conversation.turn`'s `finally` saves.

## Events, hooks, tracing: the short version

- Turn events go through `TurnEvents.emit` to the `on` hooks **and** the
  `event_sink` callback: `turn_start`, `prompt` (each model call), `stream`
  (each text chunk), `response`, `tool_call`, `tool_result`, `error`,
  `turn_end` (the sink also gets `usage`), plus `pre_compact`/`post_compact`
  and `mcp_*`. `input`, `cancel`, `session_start`/`session_end` come from the
  REPL / `-p` layer and reach hooks only.
- Only `tool_call` can be refused or rewritten (`events.REFUSABLE_EVENTS`).
  `/exec` exit 2 refuses, exit 3 with a JSON object on stdout rewrites. The
  history keeps the model's arguments. A subagent turn answers only to the
  parent's `tool_call` hooks (`events.RefusableOnly`) and never reaches the
  parent's `event_sink`.
- **`<chat>/debug.log`** (`REQUEST_LOG on`, the default): full request dumps
  (system prompt and tool schemas once per turn, then only new messages) plus
  every telemetry record as a `FLIGHT {json}` line. Under `-p` it also gets the
  teed stdout.
- **`<chat>/events.jsonl`** holds the same telemetry records as bare JSON lines,
  written **only when `DEBUG_LOG on`** (off by default).
- `-d`/`--debug` shows the trace and answer live and tees them into the log.
  `--debug-file PATH` adds a second log, next to the autolog. `TRACE`
  (default on) prints the run line and the tool exchanges.

Grep recipe: `rg '^FLIGHT ' <chat>/debug.log | cut -c8- | jq -c '{kind,tool,reason}'`.
Everything else: [references/events-and-tracing.md](references/events-and-tracing.md).

## Settings a turn reads

A setting the turn reads is one `TurnSetting(attr, KEY, reader, on_context=)`
row in `js/turn_settings.py`. The row makes `attr` a field of `Config` (via
`ConfigSettings`). With `on_context=True` it is also a field of `ToolContext`,
copied there each turn by `install()`, and a subagent takes it from its
parent through `inherit()` (`subagents._child_context`). How to add one:
[references/settings-assembly-and-loops.md](references/settings-assembly-and-loops.md#adding-a-turnsetting).

## "I need to change X" → edit here

| Change | File / function |
|---|---|
| Loop order, a new end reason, when steer is taken, checkpoint | `js/runtime.py` `run_turn_async` |
| What gets recorded for a reply, cut-off tool args, the batch-cap note | `runtime._record_assistant` |
| Hooks / approval before a call runs, how results are appended | `runtime._record_tool_results` |
| Retries, backoff, Retry-After, overflow, escalated output cap, signed-reasoning or image fallback | `js/turn_call.py` `ModelCaller.call`; clocks and budget in `js/retry.py` |
| Mid-turn compaction (when, which step) | `js/turn_budget.py` `TurnBudget.fit` / `recover_overflow` |
| What streams to the screen, partial text on ^C | `js/turn_stream.py` `StreamSink` |
| Event emission, `usage` tally, `turn_end` payload | `turn_stream.TurnEvents`; names in `js/events.py` `CANONICAL_EVENT_NAMES` |
| Parallelism, threads, ^C draining | `js/turn_dispatch.py` `dispatch_batch`, `_dispatch_tool_calls`, `_read_write_groups` |
| One call's parse → run → cap → trace | `turn_dispatch._run_call` |
| Which calls count as read-only | the tool's `read_only=` / `read_only_when=` in `js/toolkit/*.py` |
| Batch normalization, dedup, alias profiles | `js/tool_calls.py` |
| JSON repair, string-to-type coercion, schema errors | `js/tool_args.py` |
| Same-error counting and the `<retry>` note | `js/tool_errors.py` |
| Per-result / per-batch result caps | `js/result_caps.py` (`cap_result`, `cap_batch_results`) |
| A setting the turn or a tool reads | `js/turn_settings.py` `TURN_SETTINGS` (+ `js/settings.py`, `defaults/jsrc`) |
| How a run picks model, prompt and registry | `js/run_assembly.py` `settle` |
| Save / replay around a turn for library use | `js/conversation.py` `Conversation` |
| `%%PASS%%`/`%%LOOP%%`/`%%HALT%%` | `js/agent_messages.py` `control_word`, `initialize` |
| `--loop`, exit codes 75/76 | `js/loop_controller.py` |
| Request dump / debug.log format | `js/debug_trace.py`; FLIGHT lines in `runtime.Telemetry.event` |
| REPL queue, STEER_MODE, ^C handler | `js/repl.py` `_turn_consumer`, `_supervised_turn`, `_on_line`, `_do_turn` |
| Subagent turn setup | `js/toolkit/subagents.py` `_child_context`, `dispatch_fan_out_async` |

## Mistakes agents make here

- **"All tools run in parallel."** No. Only consecutive read-only sync calls
  overlap. `shell`, `write`, `patch` and kernel calls each run alone, and one
  MCP call in the batch puts the whole batch in model order.
- **Expecting `tool_result` per call as it finishes.** The events and history
  records for a batch come together after it ends. Live per-call output comes
  from the console trace (`console.trace_result`), not from events.
- **Writing `%LOOP%` / `%HALT%`.** The control words are `%%PASS%%`,
  `%%LOOP%%`, `%%HALT%%`, as the **last line of a user file's expanded text**
  (`N-user.md`), so `!{sh ...}` can print them. Only `-p` turns them into exit
  codes (75 / 76). The REPL, subagents, swarm and `--bench` stop the exchanges
  there and carry on.
- **Looking for `run_turn` (sync), `--blocking`, `js/turn_events.py`,
  `js/turn_status.py`, `tests/test_runtime.py`.** None exist. Use
  `owning_loop.run_owning_loop(runtime.run_turn_async(...))` from sync code.
  Events are `turn_stream.TurnEvents`, status is `toolkit.core.TurnStatus`,
  and the tests are `tests/test_runtime_*.py` + `tests/test_turn_*.py`.
  (`acp_turn.run_turn` is the ACP bridge, not the loop.)
- **Calling `asyncio.run` around a turn.** Use `owning_loop.run_owning_loop`:
  it closes the shared HTTP clients on that loop and filters the SDK's
  asyncgen-teardown noise.
- **Reading debug.log for events and finding nothing, or reading events.jsonl
  that isn't there.** debug.log has them as `FLIGHT ` lines. events.jsonl needs
  `set DEBUG_LOG on`.
- **Adding a setting as an env var or a module constant.** It must be a
  registered setting, and a `TurnSetting` row if a turn reads it.
- **Mutating `cfg` in a turn.** The loop uses `dataclasses.replace`. The
  context gets `context.config`, a replaced copy for this turn, which is what
  subagents inherit.
- **Editing `messages` from another task mid-turn.** The turn owns the list
  until it returns. The REPL refuses `turn_state` commands (`/reset`, `/wipe`,
  `/compact`, `/session`, `/cd`, `/drop`) while a turn runs.
- **Expecting a per-turn `TOOL_ARGUMENT_STRICT`.** It has a TurnSetting row,
  but `tool_args` reads it with `_settings.live_value`, so a subagent's or a
  replaced cfg's value does not change it.
- **Forgetting that approval is serial.** `approve` is awaited one call at a
  time before the batch starts, so a slow approver holds up the whole batch.
  Approval skips calls that are already invalid, but `on tool_call` hooks
  still see them.
- **Assuming orphaned tool calls are healed everywhere.** The REPL runs
  `memory.balance_orphaned_tool_calls` before every new user message.
  `Conversation.turn` does not.
- **Letting a `SnippetError` be caught as a tool error.** It is re-raised
  through dispatch and ends the run (a missing snippet is a broken install).
  `-p` exits 1 on an error, 2 on a SnippetError, 130 on ^C/SIGTERM.
- **Asserting on wording in tests.** Pin behaviour: event order, history
  roles, which calls ran, `turn_end` reason.

## Run and test it offline

```bash
uv run python defaults/skills/js-runtime-loop/scripts/offline_turn.py   # from the js checkout
just test-runtime                       # 6 core files: offline integration, tool smoke, turn_stream/surface/budget/call
just test-file tests/test_turn_resilience.py   # also: test_turn_settings, test_turn_exception,
                                               # test_turn_input_liveness, test_turn_output_cap_notice,
                                               # test_runtime_cluster_fixes/_repairs/_result_semantics,
                                               # test_loop_controller, test_loop_events, test_events
just test-on vader                      # full suite, off the owner's machine
```

`scripts/offline_turn.py` runs one real turn with a scripted model (it patches
`model_client.stream_model_async`, the same seam as `tests/turn_driver.py`'s
`script`). It prints every event and shows the read‖read → write → read
timing. Driving turns from tests and from your own Python:
[references/settings-assembly-and-loops.md](references/settings-assembly-and-loops.md#driving-a-turn-from-python).

## Source map

| File | Holds |
|---|---|
| `js/runtime.py` | `run_turn_async`, `Telemetry` (flight records), `_record_assistant`, `_record_tool_results`, steer/error-limit helpers, cache key |
| `js/turn_call.py` | `ModelCaller` (one model call and every resend), `ModelRequest`, `ModelReply`, `CallLimits`, `cut_off_by_cap`, `silent_overflow` |
| `js/turn_stream.py` | `TurnEvents` (hooks + event_sink + usage tally), `StreamSink` (answer/reasoning output, partial commit) |
| `js/turn_budget.py` | `TurnConvo` (SDK message list, trace cursor, aliases), `TurnBudget` (fit / overflow recovery), `last_user_message_index` |
| `js/turn_dispatch.py` | `dispatch_batch`, `_dispatch_tool_calls`, `_run_call`, read/write grouping, cancel draining |
| `js/turn_settings.py` | `TURN_SETTINGS`, readers, `project`/`install`/`inherit`, `ConfigSettings`/`ContextSettings` |
| `js/turn_surface.py` | `SurfaceJournal`: lazy tool surface saved in / restored from the session file |
| `js/tool_calls.py` | `PendingToolCall`, `normalize_tool_call_batch`, alias profiles, assistant-message rewrite, `rewritten_call` |
| `js/tool_args.py` | `repair_jsonish`, `coerce_to_schema`, `schema_error`, `canonical_tool_args` |
| `js/tool_errors.py` | `ToolErrorTracker` (same-error streaks, steer, limit) |
| `js/events.py` | `CANONICAL_EVENT_NAMES`, `EventHooks`, `RefusableOnly`, `Approve`/`Approval` |
| `js/loop_controller.py` | `--loop` runner, `after_run`, `LOOP_EXIT`=75 / `HALT_EXIT`=76 |
| `js/agent_messages.py` | startup exchanges, control words |
| `js/owning_loop.py` | `run_owning_loop`: a coroutine on its own loop, cleanly closed |
| `js/conversation.py` | `Conversation` (library-level session + turn), mode/model-switch notes, between-turn compaction |
| `js/run_assembly.py` | `settle`, `SettledRun.turn_kwargs`, `resume`, `route` |
| `js/debug_trace.py` | `DebugTraceSink`, `StdoutTee`, `debug_autolog_path`, `emit_request_trace` |
| `js/toolkit/core.py` | `Tool`, `ToolContext`, `TurnStatus`, `call_tool`, `call_tool_async`, `call_is_read_only` |
| `js/repl.py` / `js/prompt_run.py` / `js/acp_agent.py` | the callers: queue + steer + ^C (REPL), `-p` run and exit codes, ACP steer-by-cancel |
