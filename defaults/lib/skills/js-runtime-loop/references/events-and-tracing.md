# Events, hooks and tracing a turn

js has three separate streams. Keep them apart.

| Stream | What | Consumers |
|---|---|---|
| **Turn events** | `events.CANONICAL_EVENT_NAMES`, raised by `turn_stream.TurnEvents.emit_waiting` | `on` hooks (`EventHooks`), the `event_sink` callback (`--json-stream`, swarm, bench) |
| **Output events** | `output.event(name, ...)` to `output.sink_of(telemetry)`: answer chunks, reasoning, notices, the run line, tool exchanges, `call_stats` | the console / screen, `--json-stream` (reasoning, retry) |
| **Telemetry records** | `Telemetry.event(kind, **fields)` | `--debug-file` as `FLIGHT {json}` lines; the failures among them in `<chat>/session.jsonl` as `event:` marks; `Telemetry.event_observer` |

## Contents

- [Turn events](#turn-events)
- [on hooks](#on-hooks)
- [event_sink and --json-stream](#event_sink-and---json-stream)
- [Telemetry records](#telemetry-records)
- [Where to look](#where-to-look)
- [Flags and settings](#flags-and-settings)
- [How to trace a turn](#how-to-trace-a-turn)

## Turn events

Order for one turn with one tool batch (captured by `scripts/offline_turn.py`):

```text
turn_start  prompt  usage  tool_call×N  tool_result×N  prompt  usage  response  turn_end
```

`stream` fires for each text chunk while the model streams. (The scripted
model in the example returns whole results, so it has none.) `response` comes
before the batch when the reply has text and tool calls.

| Event | Emitted by | Payload |
|---|---|---|
| `turn_start` | `TurnEvents.start` | model, provider_id, message_count |
| `prompt` | `ModelCaller._stream`, each request | model, provider_id, message_count, tool_count, tool_names |
| `stream` | `StreamSink.text`, each chunk | text |
| `response` | `_record_assistant`, only when there is text | text, finish_reason[, incomplete_reason] |
| `tool_call` | `_record_tool_results` | id, name (canonical), arguments (JSON text) |
| `tool_result` | `_record_tool_results` `finally` | id, name, result (an edit's with its diff, which the model does not get) |
| `error` | `TurnEvents.failed` (`ModelCaller._fail`, the end of `_run_turn`), `TurnEvents.refused` for a reply that ended on `content_filter` or `refusal`; `repl_state.say_failed` for what failed outside a turn | error, retryable, body |
| `turn_end` | `TurnEvents.end_waiting` | reason, model, provider_id, + extras (`finish_reason`, `incomplete_reason`, `error`); the sink also gets `usage` |
| `pre_compact` / `post_compact` | `compaction` via `TurnBudget` (`emit=events.emit_waiting`) | phase, forced, focus, model, messages, keep_from / summarized |
| `mcp_log`, `mcp_progress`, `mcp_resource_updated`, `mcp_server_error`, `mcp_catalog_collision` | `mcp/host.py` (`mcp_host.event_sink = events.emit_beside`) | notification params + server |
| `input` | REPL `Turns._start` and `Turns._take_steer`, `-p` | text, attachments |
| `cancel` | REPL `Turns.run_turn`, `-p` | reason="cancelled" |
| `session_start` / `session_end` | REPL, `-p` (`repl_state.session_payload`) | session, agent, model, cwd, messages |

The last three go through `repl_state.emit_repl_event`: they reach **hooks only**, not `event_sink`. `usage` is not a canonical event.
It reaches only `event_sink`, once per model call (`TurnEvents.on_usage`).

`turn_end` reasons: `stop`, `incomplete`, `error`, `cancelled`.

To add an event, add the name to `CANONICAL_EVENT_NAMES` and emit it through
the turn's `TurnEvents` (`await events.emit_waiting(...)`). Then it reaches both hooks and
sink. `EventHooks.emit` raises ValueError for an unknown name. `TurnEvents.emit_waiting`
calls the sink *before* the hooks, so a misspelled name reaches `event_sink`
first and only then raises.

## on hooks

- `on <event> <handler>` (jsrc or REPL): `setcmd.on_command` →
  `EventHooks.add`. The event name is normalized (lower case, `-`→`_`). A `^`
  prefix sets `EventHook.suppress`. The same hook twice is stored once.
- `on <event> "PATTERN" <handler>` runs only when the event's text (`events.PATTERN_TEXT`)
  fits the wildcard. Of the handlers with a pattern only the best fit runs
  (`EventHook.rank`: the most characters that are no wildcard, then the alphabet); the
  same pattern again replaces its handler. Handlers without one all run.
- A handler may be a `{ }` block (`jsrc_line.read_block`). Whatever reads a jsrc reads it
  through `jsrc_line.commands_in`, which joins the lines of a block. `EventHooks._answer`
  gives the dispatcher its commands one by one, in order; one that fails does not stop the rest.
- `on ^EVENT` keeps back what js prints for the event: `EventHooks.keeps_back(name)`
  asks it of a name in `events.DEFAULT_OUTPUT` (event → output events and messages).
  `console.ConsoleSink.emit` asks once for every output event, through
  `Telemetry.hooks`, which each turn sets to its table. What prints outside the
  sink asks itself: the REPL's echo, its opening lines and its exit summary. A new
  line js prints for an event goes through the sink, under a name in that table.
  What js prints before its event (`events.PRINTED_FIRST`) waits in `EventHooks.hold`
  until the handlers have run. A `^` handler that failed has its error printed by
  `EventHooks.emit`, and gives the output back.
  Failed and refused calls always show. A failed turn's line asks for itself, after the
  `error` event (`repl_state.say_failed`). Other sinks (`--json-stream`) get every event.
- Dispatcher: in the REPL (`repl.py` `_event_dispatcher`), a handler is a REPL
  command line, expanded with `setcmd.expand_line`. Outside the REPL
  (`standalone_hooks.table`), only `stands_alone` commands are admitted, `/exec` among them.
- `emit` runs the handlers in order, each under `events.current_call()`
  (`HandlerCall`). A handler exception becomes `EventHandlerResult.error`
  (telemetry `event_handler_error`) and never aborts the turn. An event
  emitted by a handler reaches the observers but runs no handler, so a hook
  cannot loop. One that used `/say` starts a turn, so `EventHooks.spend` sets it
  aside until a turn ends with `stop` while no handler's message waits (`says_wait`).
- `emit` keeps its thread until a handler's `exec` has ended, `emit_waiting` leaves the
  loop free. On the REPL's loop only `emit_waiting` is used, or typing would freeze. Code
  that cannot await has `TurnEvents.emit_started` (the caller gets what to await: the
  `stream` event, whose wait `model_client` keeps out of the provider's time limit) and
  `emit_beside` (nothing waits but `turn_end`: the MCP events).
- `EventHooks.stop` ends the commands that run: a second Ctrl-C, a quit while a turn is
  being cancelled, and the first Ctrl-C for those of `session_start` and `error`.
- A `turn_state` command of a handler runs once the turn has ended (`repl_commands._after_the_turns`).
- Only `tool_call` (`REFUSABLE_EVENTS`) carries a refusal or a rewrite back
  (see tool-dispatch.md §3).
- Subagent turns get `events.RefusableOnly(parent_hooks)`, which forwards
  `tool_call` and drops everything else.

## event_sink and --json-stream

`run_turn_async(event_sink=fn)` calls `fn(event, payload)` for every
`TurnEvents.emit_waiting`, plus `usage`. Subagent turns never reach it.

`--json-stream` wires `headless.JsonEvents.runtime_event` as the sink and
writes one JSON object per line, `{..., "type": kind}`:

| Line `type` | From |
|---|---|
| `start` | the run (`version: 2`) |
| `text` `{delta}` | `stream` (deltas coalesced, `DELTA_FLUSH_S` 0.05) |
| `reasoning` `{delta}` | the output bus |
| `retry` `{attempt, attempts, delay, message}` | the output bus |
| `tool_call` `{id, name, arguments}` | `tool_call` (arguments parsed when JSON) |
| `tool_result` `{id, name, result, ok, bytes, lines, summary}` | `tool_result` |
| `error` `{message, retryable}` | `error` |
| `end` `{answer, session, provider, model, effort, usage, ok, exit_code[, stop_reason]}` | `json_run` at exit |

`stop_reason`: `incomplete` from a cap → `max_tokens`; content filter / refusal → `refusal`. A run that ends on
`%%LOOP%%` and its repeats report as one run.

## Telemetry records

`Telemetry.event(kind, **fields)` calls `event_observer` if one is set. With a
`trace_sink` (`--debug-file`) it writes `FLIGHT {"ts", "kind", ...}` there under
`output.LOCK`. With a `session_file` it also passes a kind in
`runtime._RECORDED_EVENTS` to `memory.append_event`, which appends the mark
`event:{"kind", ...}` to the chat. A write that fails ends the trace or is let
go: telemetry never breaks the loop.

Recorded in the chat: `context_clear_failed`, `context_compaction_failed`,
`context_overflow_silent`, `event_handler_error`, `event_sink_error`,
`fatal_error`, `images_refused`, `max_output_escalation_rejected`,
`prompt_cache_break`, `provider_retry`, `provider_retry_stopped`,
`retriable_error`, `retry_after_too_long`, `signed_reasoning_dropped`,
`thinking_turn_restarted`, `tool_exception`. What a turn did otherwise is in its
messages. A compaction attempt writes its own `compaction` mark
(`js/compaction_attempt.py`).

Kinds the loop files write:

- model call: `turn_complete` (per call: latency_ms, finish_reason, n_tool_calls, incomplete_reason, prompt_tokens, cached_tokens), `retriable_error`, `retry_after_too_long`, `fatal_error`, `context_overflow_error`, `context_overflow_silent`, `max_output_escalated`, `max_output_escalation_rejected`, `signed_reasoning_dropped`, `thinking_turn_restarted`, `images_refused`, `prompt_cache_break`
- budget: `context_budget` (phase, context_tokens, context_window, effective_input_limit, tokens_until_compaction, used_provider_usage), `context_clearing_deferred`, `context_results_cleared`, `context_compacted`, `context_compaction_skipped`, `context_compaction_failed`, `context_clear_failed`
- recording: `tool_call_dropped`, `tool_call_batch_normalized`, `tool_name_repaired`, `max_output_resume`
- tools: `tool_unpublished`, `tool_scheduled`, `tool_call_refused`, `tool_call_rewritten`, `tool_invalid`, `tool_unknown`, `tool_error`, `tool_ok`, `tool_exception` (`via: "kernel"` for kernel-cell calls)
- loop: `tool_error_steered`, `tool_call_repeated` (tool, call_id, repeats), `tool_call_stopped` (tool, call_id), `steered`
- events: `event_handler_error`, `event_sink_error`

`FLIGHT` lines of an offline run, without the `FLIGHT ` prefix:

```json
{"ts": 1795971089.158, "kind": "context_budget", "phase": "preflight", "context_tokens": 31672, "context_window": 1000000, "effective_input_limit": 995904, ...}
{"ts": 1795971089.158, "kind": "turn_complete", "model": "offline-test", "latency_ms": 9, "finish_reason": "tool_calls", "n_tool_calls": 1, ...}
{"ts": 1795971089.173, "kind": "tool_call_batch_normalized", "received": 1, "retained": 1, "duplicate": 0, "invalid": 0}
{"ts": 1795971089.174, "kind": "tool_scheduled", "tool": "read", "call_id": "c1"}
{"ts": 1795971089.175, "kind": "tool_ok", "tool": "read", "call_id": "c1", "latency_ms": 0}
```

## Where to look

A chat is `~/.js/var/sessions/<project>/<chat>/` (see `js/paths.py`).

| File | Written when | Holds |
|---|---|---|
| `session.jsonl` | always for a saved chat | the history, checkpointed after each batch; `event:` marks for failures and compaction attempts |
| `session.txt` | after each write of the record | its readable form: messages and tool calls, no tool output, no marks |
| `agents/<name>-NN/` | each subagent | the child's own `session.jsonl` and `session.txt`, its failures included. Its telemetry has no trace sink, so `--debug-file` holds the main agent's calls only |
| the `--debug-file` | only with the flag | request dumps (`emit_request_trace`): `━━ REQUEST (model_client) ━━` header JSON (model_id, provider_id, base_url, message_count, tool_count, tool_names, params), then on the first request of a turn `── SYSTEM PROMPT (unclipped) ──` and `── TOOL SCHEMAS (N) ──`, then `── MESSAGES (+N) ──` with only the messages new since the last dump; every telemetry record as `FLIGHT {json}`; under `-p`, the concise trace and the answer |

A run that saves no chat keeps no record; `--debug-file` works there too.

The request dump shows what js hands the SDK. The provider's own reshaping
to its wire format happens later and is not in it. The cursor that dumps
only new messages is `TurnConvo.sent`/`schemas`. Any history rewrite
(compaction, reasoning drop, vision drop) calls `rebuild()` and re-dumps
everything.

## Flags and settings

| Flag / setting | Effect |
|---|---|
| `DEBUG` (default off) | everything on the console: calls whole, reasoning, run line, stats, connections. `trace=False` in a turn draws none of its calls |
| `--debug` | DEBUG on (an `--extra` still wins); `-p` also shows each user line, the calls and the streamed answer on stdout, and does not print the answer again at the end. Writes no file |
| `-d` | ignored |
| `--debug-file PATH` | the request trace, appended to PATH (`debug_trace.open_trace`), in `-p` and the REPL; can't be combined with `--debug` |
| `--json`, `--json-stream` | one final object / JSON Lines on stdout |
| `--stats-json`, `--stats-csv` | per-call stats from `call_stats` |

Plain `-p`: stdout gets only the final answer; what the agent says before its tool
calls and the rows that count them go to stderr (`prompt_run`).

## How to trace a turn

1. Find the chat directory. The newest chat is
   `ls -td ~/.js/var/sessions/*/*/ | head -1`. The `JS_HOME` an agent's shell
   receives is the home in use; the run's `--home` or `JS_HOME` can move it.
2. Read `session.txt`, then list the failures the chat recorded:
   ```bash
   jq -c 'select(.kind=="mark") | .marker | select(startswith("event:")) | .[6:] | fromjson' session.jsonl
   ```
3. For more, run the turn again with `--debug-file trace.log`. List what
   happened:
   ```bash
   rg '^FLIGHT ' trace.log | cut -c8- | jq -c '{kind, tool, call_id, reason, finish_reason, phase}'
   ```
   What a model call received is in the matching `━━ REQUEST` block; the
   schemas and system prompt are in the first block of that turn.
4. Why tools did not run together: compare `tool_scheduled` timestamps with
   each `tool_ok` and its `latency_ms`. Serial calls finish one after another.
5. Why a turn stopped: look for the `turn_end` reason (`--json-stream`, or
   `event_sink`). In `FLIGHT` lines, look for the last `turn_complete`
   `finish_reason`/`incomplete_reason`, `tool_error_steered`, or a
   `retriable_error` run ending in `retry_after_too_long`.
6. Reproduce offline: copy `scripts/offline_turn.py`, script the replies the
   provider gave, and pass a `runtime.Telemetry` whose `event_observer` is a
   `(kind, fields)` function to capture the telemetry records.
