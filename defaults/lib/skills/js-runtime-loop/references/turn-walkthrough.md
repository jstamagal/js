# One turn, step by step

Everything here is read from `js/runtime.py`, `js/turn_call.py`,
`js/turn_stream.py`, `js/turn_budget.py` and their callers. Function names are
exact. Line numbers are left out on purpose because they drift.

## Contents

- [Who calls the loop](#who-calls-the-loop)
- [The signature](#the-signature)
- [Setup, before the first model call](#setup-before-the-first-model-call)
- [The round](#the-round)
- [One model call: ModelCaller.call](#one-model-call-modelcallercall)
- [Mid-turn compaction: TurnBudget](#mid-turn-compaction-turnbudget)
- [Recording the reply: _record_assistant](#recording-the-reply-_record_assistant)
- [Output-cap handling and its notices](#output-cap-handling-and-its-notices)
- [After the batch](#after-the-batch)
- [Exit paths](#exit-paths)
- [Cancellation and what is preserved](#cancellation-and-what-is-preserved)
- [Steering in each front end](#steering-in-each-front-end)
- [Threads and loops](#threads-and-loops)

## Who calls the loop

| Caller | Path to `run_turn_async` |
|---|---|
| `js -p` | `prompt_run` → `Conversation.turn` (startup exchanges via `agent_messages.initialize`), on a loop from `owning_loop.run_owning_loop` |
| REPL | `repl.Turns.advance` → supervisor job `Turns._start` → `Turns.run_turn` → `Conversation.turn` |
| Subagent (`task`) | `toolkit/subagents.py` → `agent_messages.initialize` + `Conversation.turn`, awaited on the parent's loop |
| Swarm member | `swarm_run` → `Conversation.turn` with `settled.turn_kwargs(...)` |
| `js --bench` | `bench.py` → `run_turn_async` / `agent_messages.initialize` |
| ACP | `acp_agent` → `acp_turn.run_turn` (runs a js child process) |
| Your Python | `Conversation(cfg, system, registry=...).ask(text)` or `run_turn_async` directly |

`run_assembly.settle(cfg, ...)` produces the `SettledRun` that `-p`, the REPL,
`js --bench` and swarm start from. `SettledRun.turn_kwargs()` gives the
`run_turn_async` keyword arguments: `tool_registry`, `sampling`, and
`reasoning_effort_override` when an effort is named. The model and its route
are the ones in `cfg`; to run a turn on another model, route the config first
(`run_assembly.route`).

## The signature

```python
async def run_turn_async(cfg, system, messages, telemetry,
    trace=True,
    reasoning_effort_override=_UNSET, max_output_override=_UNSET,
    tool_registry=None, tool_context=None, suppress_output=False,
    sampling=None, call_stats=None, event_hooks=None, mcp_host=None,
    steer=None, event_sink=None, approve=None,
    *, skill_catalog=None, checkpoint=None) -> None
```

- `messages`: the history as js records (`{"role", "content", ...}`). It is
  mutated in place. The turn appends assistant records, tool records, nudges
  and steers.
- `telemetry`: `runtime.Telemetry(session_file=None, trace_sink=None, sink=None, ...)`.
  `Telemetry()` records nothing.
- `tool_context`: defaults to `toolkit.STOCK_CONTEXT`, the shared one the REPL
  uses. Pass your own for isolation.
- `suppress_output`: answer and reasoning output events are marked
  `suppressed`, so the console draws nothing. Events still fire.
- `steer`: `() -> dict | None` or an awaitable of that, called at tool boundaries.
- `event_sink`: `(event, payload) -> None`. Sees every turn event plus `usage`.
  An exception in it is logged (`event_sink_error`) and swallowed.
- `approve`: `(call_dict) -> None | str` (or awaitable). A string refuses the
  call, and the model reads that string as the result.
- `checkpoint`: `() -> None`, run with `asyncio.to_thread` after each batch.
- `call_stats`: a list that gets one dict per model call (`ttft_s`, `stream_s`, `written`,
  `output_tokens`, `prompt_tokens`, `cached_tokens`, `tok_per_s`,
  `finish_reason`, `n_tool_calls`). `js --bench` and `--stats-json` read it.
- `_UNSET` vs `None` for effort / max output: `_UNSET` means "use cfg", and
  `None` means "send none".

## Setup, before the first model call

1. `sampling` defaults to `login_defaults.sampling(cfg)`.
2. `cfg = login_defaults.for_turn(cfg)` applies the saved login defaults of
   cfg's model.
3. `settings.bind_live_settings(cfg.settings)`: what `settings.live_value` reads in this turn.
4. `request = _turn_request(cfg, ...)` builds a frozen `turn_call.ModelRequest`
   (model, provider_id, base_url, api_key, effort, max_out, thinking_budget,
   headers, extra, sampling, cache_key, settings). `_cache_key` hashes agent id +
   session file path to `js-<hex>` (max 64 chars), or None without a session.
5. Registry narrowing, first part:
   - `tool_context.tool_ceiling` set (a subagent's ceiling): `registry.within(ceiling)`, and the MCP host is dropped.
   - `tool_calls.resolve_alias_profile(settings["TOOL_ALIASES"], model, provider)` → `with_public_aliases`.
6. `TurnConvo(system, messages, provider_id=, model=, vision=, tool_aliases=)`
   holds the history as SDK messages (`convo.ai`), rendered when first asked for.
7. A turn creates and owns an `MCPHost` only when no host was passed, there is
   no ceiling, and `cfg.mcp.servers` is non-empty. It closes the host in
   `finally`. Then comes the rest of the narrowing, which needs the host:
   - `runnable(context)`: tools that cannot run here are left off. Each one emits a `tool_unpublished` telemetry record with the reason, for example a missing API key.
   - `lazy_surface(cwd, mcp_host=, disabled_skills=, skill_catalog=)`: the surface the model sees, which grows through `tool_discovery`.
8. `SurfaceJournal(...)` is built here. Its `restore()` runs later, as the
   first statement inside the `try`, after `turn_start`: it reloads the lazy
   surface saved under the agent in the session file (in any directory, so
   it survives `/cd`), then journals every change.
9. `_prepare_turn_context(context, cfg, request, registry, event_hooks, approve)`:
   - `context.config`: `cfg` with the request's effort, output cap and vision; what subagents inherit
   - `turn_settings.install(context, cfg)`: the on-context TurnSetting rows
   - resets the per-turn counters (`last_*`, `context_tokens`, `turn_status`)
   - `context.tool_call_hooks = event_hooks` (subagents answer to these)
   - `context.tool_approval = Approval(approve, running_loop)`
10. `TurnEvents(...).start(len(messages))` emits `turn_start`.
11. With `trace`, `_trace_banner` prints the run line: `host= model= key=set|none wire= provider= base= ctx= max_out= [effort=] connect_timeout= first_byte_timeout= vision= tools=`. The console (`ConsoleSink._on_run_line`) draws it only when its fields differ from the last it drew for that telemetry, so the REPL shows it once and again after a change.
12. Next come `StreamSink`, `TurnBudget`, `CallLimits.from_settings`, `ModelCaller`,
    and `ToolErrorTracker.from_settings`. Context vars are set for the output
    sink, the network role/label, network notices and the usage meter
    (`usage_mod.start(Meter(..., on_call=events.on_usage))`).
13. `_note_user_skill` marks a skill the user invoked in the opening message as loaded.

## The round

```text
while True:                                     # ends when the model stops
    reply = await caller.call(phase="preflight" | "midturn")
    pending, incomplete, dispatch_registry = _record_assistant(reply, ...)
    resuming? → _send_resume_nudge; continue
    no pending → turn_end "incomplete" | "stop"; return
    await _record_tool_results(pending, ..., repeats=RepeatedCalls)
    checkpoint (to_thread)
    tracker.steer_due() → _steer_off_repeated_errors
    steer → _take_steer
```

`phase` is `"preflight"` before the first reply is recorded and `"midturn"`
after. It only labels the budget check.

## One model call: ModelCaller.call

The request goes out again until a reply is kept or an error is raised. Every
reason to send again is counted: the retry budget, the overflow rounds, one
larger cap, one resend without signed reasoning, one without images.
Each attempt:

1. `sink.clear()`, then `mcp_host.refresh()`.
2. `specs = alias(registry.openai_specs())`, re-read on every attempt, so a
   tool loaded last round is offered now.
3. The first attempt only runs `await budget.fit(phase=, specs=)` (see below); when it changed the history, tool definitions it dropped are appended again. Steps 1 to 3 are `_prepare`.
4. `_stream(...)` emits the `prompt` event, records the request for the cache
   keepalive, and calls `model_client.stream_model_async(... on_text=sink.text,
   on_reasoning=sink.reasoning, trace_request=..., trace_sink=...)`. The function
   is looked up on the module at each call, and that lookup is the test seam.
   It returns a `ModelStreamResult` (text, tool_calls, reasoning, usage,
   finish_reason, assistant_message, first_token_s, elapsed_s, written).
5. `_reply(...)`:
   - records usage (`usage_mod.record`) and sets `context.last_prompt_tokens`, `last_cached_tokens` and `last_output_tokens`
   - runs prompt-cache break detection (`compaction.note_response`)
   - writes the `turn_complete` telemetry record (this record is per call, despite its name)
   - appends to `call_stats` and emits the `call_stats` output event
6. Recovery, checked in this order:
   - **Silent overflow** (`silent_overflow`: prompt tokens > window, or a cap-cut empty reply at ≥99% of the window). With `SILENT_OVERFLOW_RECOVERY on` and overflow rounds left, js sheds history (`budget.recover_overflow`) and resends. If text was already shown, the reply is kept and marked `usage_stale`.
   - **Cut off by its cap** (`cut_off_by_cap`: max-output incomplete and no runnable call). Once per turn, if nothing has been shown, js resends with `escalated_max_output(...)` = `min(OUTPUT_TOKENS_RETRY_MAX, model ceiling, room left in window)`, which has to exceed the old cap. Notice: `MAX_OUTPUT_ESCALATED` / `MAX_OUTPUT_DEFAULT_ESCALATED`.
   - Otherwise the reply is returned.
7. On `ai.ProviderAPIError`:
   - The request with the larger cap failed for good, refused or out of retries: the reply that was cut at the configured cap is returned after all (`max_output_escalation_rejected`); resume nudges carry on from it.
   - The recoveries (`ModelCaller._recovered`), in order. Each takes the error and says whether it changed the request; the first that did sends it again.
     - `_shed_history`: a context overflow with rounds left, `recover_overflow` (`context_overflow_error`; a silent one from step 6 goes through it too).
     - `_drop_signed_reasoning` (`SIGNED_REASONING_RECOVERY on`, once per call): Anthropic thinking → `history_record.restart_thinking_turn`, otherwise `drop_signed_reasoning`. Then `convo.rebuild()`.
     - `_drop_images`: an image rejection while the convo has vision: `mark_text_only(model)`, `convo.drop_vision()` (`images_refused`).
   - Otherwise `retry.next_delay` says how long to wait before the retry: `Retry-After`, or `retry.backoff(...)`. None after `RETRY_COUNT_MAX` retries, when Retry-After exceeds `RETRY_WAIT_MAX`, or when the error's verdict (`provider_errors.judge`) is not to retry: this emits `error` and `turn_end error` and raises.
   - `ConfigurationError`, `InstallationError`, `UnsupportedProviderError`, `ValueError`: `fatal_error`, `error`, `turn_end error`, then raise.

Overflow rounds (`COMPACTION_OVERFLOW_ROUNDS_MAX`, 3) and the single escalated
resend are counted **across the whole turn** (`self._overflow_rounds`,
`self._escalated`). Transport retries are counted per call.

Stream clocks come from `retry.StreamLimits.from_settings`: `CONNECT_TIMEOUT`
15, `FIRST_BYTE_TIMEOUT` 0 (off), `STREAM_IDLE_TIMEOUT` 300.

## Mid-turn compaction: TurnBudget

`fit(phase, specs, force=False, overflow_round=0)` runs before the first attempt
of every model call. It does nothing when `COMPACTION_AUTO` is off (unless
forced) or the window is unknown. It emits a `context_budget` record. When
`status.should_compact` holds, it escalates and stops as soon as the budget is met:

1. Clear old tool-result bodies. While the prompt cache is warm this is
   deferred (`context_clearing_deferred`), because rewriting mid-history breaks
   the cache.
2. Summarize everything before the current user message
   (`last_user_message_index`, which skips `steered` and `resume_nudge`
   messages).
3. Run the deferred clearing now.
4. Summarize the current turn itself, keeping its tail
   (`COMPACTION_KEEP_RECENT_TOKENS`, halved for each overflow round when forced).

Every rewrite calls `_rewritten()`: token state reset, `convo.rebuild()`,
`context.compacted_during_turn = True`, cache marked broken. Between-turn
compaction is not done here. That is `Conversation.maybe_compact` /
`conversation.maybe_auto_compact_async` after the turn.

## Recording the reply: _record_assistant

1. `pending_calls` are built from `result.tool_calls`.
2. **Truncated tool arguments.** When the reply is incomplete and some call's
   arguments are not a whole JSON object, **every** call in the reply is
   dropped. Its text becomes the `incomplete-tool-call` snippet ("Response
   incomplete (REASON); dropped truncated tool call arguments for TOOLS. Send
   large content across several smaller calls."). A truncated `write` has its
   content held (`held.hold_failed_call`), so the model can finish it with
   `from_held`. Telemetry record: `tool_call_dropped`.
3. `dispatch_registry = registry.dispatch_registry()` freezes what may run.
4. `tool_calls.normalize_tool_call_batch(...)` (see tool-dispatch.md): every
   distinct call is kept; an exact duplicate in the same reply is dropped.
5. `history_record.assistant_record(...)` builds the record: text, tool_calls,
   reasoning, reasoning blocks, provider metadata, incomplete_reason, model and
   provider. A signed reasoning part after a dropped or renamed call is left
   out, because its signature no longer matches.
6. `convo.append(record)` adds it. Every later request sends what
   `history_record.history_to_ai_messages` builds from the record, in this turn
   as in a resumed session.
7. `sink.clear()`. The reply is now recorded, so a later ^C does not append it again.
8. `record_provider_usage` takes the provider's count and returns what
   `context.context_tokens` holds.
9. A `response` event is emitted only when there is text: `{text, finish_reason[, incomplete_reason]}`.

## Output-cap handling and its notices

| Situation | What happens | Shown |
|---|---|---|
| Reply cut by cap, nothing shown yet, first time this turn | resend once with the escalated cap | `Reply hit its output cap of N; sending again with M.` |
| Still cut, no tool calls, `OUTPUT_RESUMES_MAX` (3) not spent | keep the partial reply; append user message `output-limit-resume` with `"resume_nudge": True`; next round | `Reply hit its output cap; asking the model to resume, n of 3.` (stderr) |
| Cut with dangling tool args | drop the calls and append the notice to the reply text | the notice in the answer |
| Incomplete and not resuming | ends `incomplete` when there are no calls | `Response incomplete: REASON` (stderr) |

The resume nudge text (`defaults/etc/snippets/output-limit-resume.md`) is "Output
token limit hit. Resume directly, no apology, no recap of what you were
doing. Pick up mid-thought if that is where the cut happened. Break remaining
work into smaller pieces." If you see that as a "user" message in a
transcript, it is the loop, not the operator.

## After the batch

- `checkpoint()`: `Conversation.checkpoint` →
  `memory.persist_messages(..., refresh_text=False)`. A killed process keeps every
  completed batch.
- `ToolErrorTracker`: each ERROR result from the same tool with the same
  signature (quotes, paths and numbers blanked) adds to a streak. At
  `TOOL_ERRORS_MAX` (4), one steered user message is sent, with one
  `repeated-tool-error` line for each tool that is due ("Stop retrying TOOL;
  the same error repeated COUNT times. Change approach."). The turn goes on
  whatever the model does next. A different error or a success resets the
  streak. `jail.Refusal` results are not counted.
- `RepeatedCalls` (in `_record_tool_results`, after the batch cap): a call with
  the tool and arguments of the one before it (key order aside), across
  replies, extends a run. At 3, 5 and 8 in a row its result ends with the
  `repeated-tool-call` reminder and a `tool_call_repeated` telemetry record. The
  call always runs.
- `steer`: a returned dict is appended with a timestamp, plus a `steered`
  telemetry record and the `Steered.` notice; a dict js built from task results
  or the board (`board.handover`, key `handover`, dropped here) gets no notice.

## Exit paths

- Normal ends return after `events.end_waiting(reason)`.
- `except BaseException`:
  - cancel the turn's `Approval` (pending decisions are revoked)
  - `sink.close()`
  - **CancelledError / KeyboardInterrupt**: `sink.commit_partial(messages)`, then `turn_end cancelled`
  - **Exception**: `turn_end error` (unless already ended); the caller says what failed
  - re-raise
- `finally`: `close_reasoning`, `console.settle_tool_trace`, reset the usage
  meter / network role / output sink, `turn_status.reset()`, close an owned MCP host.

## Cancellation and what is preserved

| Moment of ^C | Kept | Lost |
|---|---|---|
| Streaming text | partial text (+reasoning) as an assistant record, `incomplete_reason: "cancelled"` | the rest of the reply |
| Between reply and dispatch | the assistant record with its tool calls | nothing; the REPL adds orphan results for the calls |
| Mid-batch | results of calls that finished (`DispatchProgress.records`), capped and appended in `_record_tool_results`'s `finally` | queued calls (never started), plus orphan markers for them |
| Waiting on approval | — | pending decisions cancelled |

How a running sync call is stopped: `dispatch_batch` cancels approval, then
calls `context.stops.stop()`, which ends every wait a tool registered with
`context.stoppable(stop)` (kills a command's process tree, SIGINTs a kernel
cell, shuts an HTTP connection; `shell` `wait` only stops waiting) and each one
begun afterwards as it begins. The loop waits on the shielded worker future, so
the batch is drained before the cancellation goes up.

REPL `Turns.run_turn` on CancelledError:
- emits the `cancel` event
- if the turn added anything, or the session is ending (`state.running` is false): "Turn interrupted. Partial work kept.", `turn_interrupted` mark, `memory.balance_orphaned_tool_calls`
- otherwise: `TURN_ABORTED` is said, the user message is discarded, queued notes are re-queued, `turn_aborted` mark
- a discarded message's line, or a steered message the model had added nothing after (`_untake`, taken out of the history again), goes back to the input line (`Turns.give_back`)

The REPL's ^C handler (`Turns.interrupt`) cancels the running turn and drops
everything that waits; the typed lines among it go back to the input line
(`screen.give_back`). Its Esc handler
(`Repl._on_escape`) first cancels only the running batch of tool calls
(`ToolContext.stop_tools`, the task in `context.stops.batch`):
`_record_tool_results` sees that the turn itself is not cancelled, gives every
call of the batch a result, and the loop goes on.

## Steering in each front end

| Front end | `steer` callable | What it hands the turn |
|---|---|---|
| REPL | `Turns._take_steer` | `STEER_MODE now`: lines typed mid-turn (joined, skill-expanded, attachments built), plus finished background-task notes |
| `-p` | `prompt_run` `finished_tasks` (`turn_kwargs.setdefault("steer", ...)`) | finished background-task notes |
| Subagent (no `steered` flag) | its window's lines, its inbox and its tasks' results, read together by the `steer` of `subagents._run_one_task_async` | lines typed in the subagent's window, messages sent to the worker |
| Swarm | `swarm` member `steer` | its bus inbox, plus the results of its own subagents, as one steered message |
| ACP | `PromptClient.steer` in the js child (`prompt_run`); the parent's `acp_turn.TurnInput.steer` writes it to the child's stdin | a prompt that arrives within `ACP_STEER_TIMEOUT` after a `cancel` |

`STEER_MODE` values: `now` (default), `batch`, `one`
(`setting_choices.STEER_MODES`). A steer can only arrive at a tool boundary, and
one that waits brings it on (`StopScope.wake`). A
turn that answers without tool calls takes none, and in `now` mode the
leftover lines run as the next message.

## Threads and loops

- One event loop per front end. `-p` holds one `owning_loop.owned_loop()` for all its turns and the
  subagents they start; `js --bench` uses `owning_loop.run_owning_loop(coro)` per run. Either
  is `asyncio.Runner`, then `model_client.close_shared_http_clients()` on that
  loop, then a filter for the SDK's asyncgen-shutdown noise.
- The REPL sets a 32-thread default executor (`js-dispatch`) for commands and
  `run_in_executor` work.
- Tool dispatch does not use the default executor. Sync calls run on the
  `js-tool-call` threads (`turn_dispatch._call_threads`), one executor kept for
  the life of the process, with no most: a call that never returns keeps its
  thread. A group of sync calls takes one, and a read-only group up to
  `PARALLEL_TOOLS_MAX`. `checkpoint` runs on `asyncio.to_thread`.
- `owning_loop.one_per_pass` lets one waiting turn through per pass of the loop,
  before a request is made ready and after a reply came: many subagents there at
  once leave the loop time to read keys and draw.
- Fan-out stays on the loop so that a parent turn never parks a dispatch thread
  its own descendants need (`subagents.dispatch_fan_out_async`).
- `Approval` decisions run on the loop of the turn that took them. Subagents
  and kernel cells reach it with `run_coroutine_threadsafe` /
  `refusal_from_thread`.
