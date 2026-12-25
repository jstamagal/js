# Turn settings, run assembly, Conversation, control words and --loop

## Contents

- [TurnSetting: one row, two dataclasses, every subagent](#turnsetting-one-row-two-dataclasses-every-subagent)
- [Adding a TurnSetting](#adding-a-turnsetting)
- [What a subagent turn inherits](#what-a-subagent-turn-inherits)
- [run_assembly: from Config to a settled run](#run_assembly-from-config-to-a-settled-run)
- [Conversation](#conversation)
- [Driving a turn from Python](#driving-a-turn-from-python)
- [%%PASS%% / %%LOOP%% / %%HALT%%](#pass--loop--halt)
- [--loop and the loop controller](#--loop-and-the-loop-controller)

## TurnSetting: one row, two dataclasses, every subagent

`js/turn_settings.py`:

```python
@dataclass(frozen=True)
class TurnSetting:
    attr: str                    # attribute on Config, and on ToolContext when on_context
    key: str                     # registered setting key (js/settings.py REGISTRY)
    read: Callable[[Any], Any]   # stored value -> effective value, or INVALID
    on_context: bool = False     # also a ToolContext field; a subagent takes it from its parent
```

How the table is wired:
- **Fields.** `ConfigSettings = make_dataclass(... every row ...)` is the base
  of `config.Config`. `ContextSettings` (on_context rows only) is the base of
  `toolkit.core.ToolContext`. Each field defaults to `row.default()`, the
  `defaults/settings.json` value run through the reader.
- **Readers.** `integer`, `at_least_one`, `optional_integer`, `flag`
  (bool only), `text`, `optional_text`, `choice(key)`, `names` (tuple
  of stripped strings), `paths`, `variable_map`, `header_lines`, `entries`.
  A reader returns `INVALID` for a value it cannot use. `_in_range` also
  enforces the int range rules that `set` enforces.
- **`project(settings, fallback=None)`** gives attr → value for every row.
  A missing or invalid value falls back to `fallback.<attr>`, and failing that
  to the jsrc default. Callers: `config.from_env` (`**project(js_root_settings)`),
  REPL `ReplState.config_for_turn` (`project(self.settings, fallback=active)`,
  so a `/set` applies from the next turn), `login_defaults`.
- **`install(context, cfg)`** copies the on_context rows onto the ToolContext.
  It runs in `runtime._prepare_turn_context` at the start of **every** turn.
- **`inherit(parent_context)`** returns the on_context rows as ToolContext
  kwargs. It is called in `toolkit/subagents._child_context`.

So: a tool handler reads `context.<attr>`. The loop and the model call read
`cfg.<attr>`, or `_settings.knob(cfg.settings, "KEY")` for a setting that has
no row. Both follow a `/set` from the next turn. A setting has a row when code
reads the attribute; one that is only ever read by key needs none.

Rows the loop itself reads:

| attr | KEY | default | used by |
|---|---|---|---|
| `max_tool_results_per_turn_bytes` | `PARALLEL_RESULTS_MAX` | 200000 | `cap_batch_results` |
| `max_tool_result_bytes` (ctx) | `TOOL_RESULT_MAX` | 262144 | `_run_call` cap |
| `max_parallel_tools` (ctx) | `PARALLEL_TOOLS_MAX` | 8 | read groups |
| `silent_overflow_recovery`, `signed_reasoning_recovery` | `SILENT_OVERFLOW_RECOVERY`, `SIGNED_REASONING_RECOVERY` | on | `CallLimits` |
| `max_output_tokens` | `OUTPUT_TOKENS_MAX` | unset | `ModelRequest.max_out` |
| `task_max_depth`, `subagent_max_workers` (ctx) | `SUBAGENT_DEPTH_MAX`, `SUBAGENT_WORKERS_MAX` | 2, 8 | subagents |

Read as knobs without a row: `TOOL_ERRORS_MAX` 4, `COMPACTION_OVERFLOW_ROUNDS_MAX` 3,
the `RETRY_BACKOFF_*` and `ANTHROPIC_*` settings, `OUTPUT_RESUMES_MAX` 3, `OUTPUT_TOKENS_RETRY_MAX`
64000, `RETRY_COUNT_MAX` 3, `RETRY_WAIT_MAX` 120, `CONNECT_TIMEOUT` 15,
`FIRST_BYTE_TIMEOUT` 0, `STREAM_IDLE_TIMEOUT` 300, `STEER_MODE` now,
`ACP_STEER_TIMEOUT` 2, `COMPACTION_AUTO` on,
`LOOP_ATTEMPTS_MULTIPLIER` 3, `LOOP_FAILURES_MAX` 5,
`LOOP_BACKOFF_MAX` 8.

## Adding a TurnSetting

Say a tool needs `SHELL_FOO_MAX` and subagents should get it too.

1. **Register it** in `js/settings.py` `REGISTRY`:
   `SettingSpec("SHELL_FOO_MAX", "int")`. The name rules from
   AGENTS.md apply: UPPER_SNAKE, words spelled out, a cap ends `_MAX`, a killing
   timeout ends `_TIMEOUT`, a handle-returning wait ends `_WAIT`, a file
   `_FILE`, a directory `_DIR`. The env var `JS_SHELL_FOO_MAX` comes for free.
2. **Give it its stock value, place and help** in `defaults/settings.json`:
   in the section of the tab a person would look for it in (`shell.shell`
   here), `"_SHELL_FOO_MAX": "what it does"` then `"SHELL_FOO_MAX": 100`
   (`null` means unset). The tab decides how a `/set` reaches running agents
   (`look` is drawn live, `repl` is the REPL's alone) and the section is what
   `/set shell.shell` lists. `test_every_js_jsrc_value_reads_as_valid`
   requires every row's stock value to pass its reader, and startup stops
   on a registered setting the file does not hold.
3. **Document it** in that `_SHELL_FOO_MAX` comment: it is `/help set` and
   the help line of the settings screen.
4. **Add the row** in `js/turn_settings.py` `TURN_SETTINGS`:
   `TurnSetting("shell_foo_max", "SHELL_FOO_MAX", integer, on_context=True)`.
   Leave `on_context` False when only the loop or the model call reads it.
   The caps and timeouts a turn's tools work under must have a row
   (`test_every_limits_setting_has_a_row`).
5. **Read it** as `context.shell_foo_max` in the tool, or `cfg.shell_foo_max`
   in the loop. Never read the env var or the store directly in a turn.
6. **Test** that a configured value is honoured (for example a store with
   `SHELL_FOO_MAX` set → `project(...)["shell_foo_max"]`, or a turn through
   `tests/turn_driver.run` whose tool sees it). Run
   `just test-file tests/test_turn_settings.py` and `just lint`.

That is all it takes: `install` and `inherit` pick it up because they loop
over the table. Do not add the field to Config or ToolContext by hand.

## What a subagent turn inherits

From `toolkit/subagents.py` (`_child_context` and the code that builds the
child's `turn_kwargs`):

| Inherited | How |
|---|---|
| every on_context TurnSetting | `ToolContext(cwd=parent.cwd, model=parent.model, **turn_settings.inherit(parent))` |
| a Config built from the parent's | `parent_context.config` (the parent turn's effective Config, set in `_prepare_turn_context`) is the base. The child routes it to its own agent/model and login layers and sets the result as `child_context.config` |
| tool ceiling | `tool_ceiling = parent.tool_ceiling`; the child's registry is cut to it and gets no MCP host |
| depth | `task_depth = parent.task_depth + 1`, refused past `SUBAGENT_DEPTH_MAX` |
| `tool_call` guards | `event_hooks=RefusableOnly(parent_context.tool_call_hooks)` |
| approval | `approve=parent_context.tool_approval`, decided on the parent's loop |
| usage roll-up | `usage_chain = (parent session key, *parent.usage_chain)` |
| **not** inherited | the parent's `event_sink`; hooks other than `tool_call` |

Where the child's model and effort come from (inherit vs agent.yaml vs the
call's `model`/`reasoning`) is in `SUBAGENT_INHERIT_MODEL`,
`SUBAGENT_MODEL_LOCK` and subagents.py. That belongs to the subagent topic,
not the loop.

## run_assembly: from Config to a settled run

`run_assembly.settle(cfg, *, model=None, reasoning=None, resumed=None,
config_pins=False, agent_reasoning=True, layered=True, expand_recorded=False,
tools=None, expand_prompt=True) -> SettledRun`, step by step:

1. `load_spec(cfg)` loads the agent prompt spec, unexpanded.
2. For a fresh session, `persona.agent_ask` is agent.yaml's `model:`. A resumed
   session stays on its stamped model unless the run names one, also when another
   agent takes it over (`Resume.left`); one with no messages counts as fresh then.
3. `start_route(cfg, spec, resumed)` adds the agent's, the stamp's and the run's
   own ask to `cfg.asks`; `routing.resolve` → `config.apply_route`.
4. `for_model(spec, cfg)` reloads the spec when the routed model matches
   another profile.
5. Registry: `registry_for(cfg).select(spec.tool_selectors, tool_aliases=...)`.
   With `tools=`, `exact_surface` is used instead, and there is no MCP.
6. With `layered`, `login_defaults.for_turn(login_defaults.with_agent(...))`
   runs, plus the resume layer (the stamp's effort).
7. The system prompt is the agent's prompt, expanded last. A resumed session
   sends its recorded prompt instead, unless the prompt is replaced, the run is a
   chat, or another agent takes it over.

`SettledRun(config, system, prompt_spec, registry, resume, recorded_system,
effort)`. `turn_kwargs(**more)` gives the run_turn_async kwargs.
`resume(cfg, model, reasoning)` reads the session's last stamp.
`RunNotSettled` means the config did not read, the agent did not load or the
model did not route: `cause` is the exception, `shown` what the owner is told.
`run_assembly.from_env(session=None, save_session=True, ...)` builds the Config
from the home, project chain and env.

`run_opening.open_run(session, sources, mode, save=...)` is how `-p`, the REPL,
`--compact` and `js --bench` do all of this for a session: config, `resume`,
`settle_for(mode, ...)`, holding the chat, its history, the recorded system
prompt. It returns `notices` for the owner and `reminders` for the next user
message, and prints nothing.

Neither `resume` nor `settle` writes anything.

## Conversation

`js/conversation.py` `Conversation(cfg, system, *, registry=None, cwd=None,
context=None, telemetry=None, on_notice=print, run_turn=None, messages=None)`:

- `messages` replays `cfg.session_file`, or starts empty for `os.devnull`.
- `await ask(text, **kw)` does `turn` → `maybe_compact` → `answer()`.
- `await turn(message, started=None, **kw)` appends the message (timestamped),
  calls `run_turn_async(cfg, system, messages, telemetry, tool_registry=,
  tool_context=, checkpoint=self.checkpoint, **kw)`, and saves in `finally`.
- `checkpoint()` saves without refreshing `session.txt`. `save()` appends what
  the file lacks. `compact(focus)` forces a summary. `answer()` is the last
  assistant text.
- One Conversation keeps one `ToolContext`, which holds token state and read
  coverage across turns.

`note_mode_switch` and `switch_notes` give the reminder notes when a session
moves between REPL and `-p`, or changes model or agent. `maybe_auto_compact_async`
and `idle_compact_async` are the REPL's between-turn and idle compaction.

## Driving a turn from Python

**Real model, real agent** (verified):

```python
from js import owning_loop, run_assembly
from js.conversation import Conversation

async def main():
    cfg = run_assembly.from_env(save_session=False)        # home + project + env; no chat saved
    run = run_assembly.settle(cfg)                         # agent, model, registry, system prompt
    chat = Conversation(run.config, run.system, registry=run.registry)
    print(await chat.ask("what is in this directory?",
                         **run.turn_kwargs(suppress_output=True, trace=False)))

owning_loop.run_owning_loop(main())
```

`suppress_output` hides the streamed answer. `trace=False` also hides
its tool calls and what `DEBUG` shows. Add `event_sink=`, `approve=` or
`steer=` the same way.

**Offline, fake provider** (the real streaming path, no network):

```python
import ai
from js import model_client

class Echo(ai.models.Provider):
    provider_class_id: str = "echo"; name: str = "echo"; default_base_url: str = "http://echo.invalid"
    async def stream(self, model, messages, **kwargs):
        async with ai.models.Stream.replay_message(ai.assistant_message("pong")) as stream:
            async for event in stream:
                yield event

with model_client.using_model_factory(lambda model_id, **_: ai.Model(id=model_id, provider=Echo())):
    answer = await chat.ask("ping")
```

`using_model_factory` is a ContextVar scope: turns and summary compaction in
the scope use it, and nested scopes restore it (`tests/test_conversation.py`).

**Offline, scripted results** (skips the stream; tool calls are easy): patch
`model_client.stream_model_async` with `async def model(**kwargs) ->
ModelStreamResult`. `scripts/offline_turn.py` does this and has a `reply()`
helper. In tests use `tests/turn_driver.py`: `run(tmp_path, monkeypatch,
registry(tool), [[("c1", "tool", "{}")]])` returns a `Turn` with
`messages`, `received` (what each model call got), `offered` (tool names),
`calls()`, `results()`, `events(kind)` (telemetry records). `config(tmp_path,
settings, **fields)` builds an offline Config, and `recording(name)` returns
`(tool, received)`: a tool, and the list of kwargs each call got.

From sync code, use `owning_loop.run_owning_loop(coro)` (as
`turn_driver.one_turn` does), not `asyncio.run`.

## %%PASS%% / %%LOOP%% / %%HALT%%

`js/agent_messages.py`:

- An agent's startup exchanges (`N-user.md` / `N-assistant.md`) run once, on a
  fresh conversation (`initialize` returns at once if `messages` is non-empty).
- Each user file is expanded when reached (`persona.expand_agent_text`, with
  `%%PROMPT%%` = the `-p` text). If the **last line of the expanded text** is
  exactly `%%PASS%%`, `%%LOOP%%` or `%%HALT%%` (`control_word`), nothing of
  that file is sent and its agent file is not recorded. The warning
  `user file N: WORD` is shown.
  - `PASS`: go on to the next exchange.
  - `LOOP` / `HALT`: stop the exchanges and return the word.
- A user file with no agent file runs a real model turn (`run_turn_async`).
  A user file with an agent file is a synthetic pair.
- Inline code can decide: `!{sh test -f DONE && echo '%%HALT%%' || echo '%%PASS%%'}`.
- **Only `-p` acts on the word.** `prompt_run` stores it as `prepared.control`,
  skips the prompt's own turn, and `_finish` exits `LOOP_EXIT` 75 or
  `HALT_EXIT` 76. A protocol client (ACP's `PromptClient`) gets exit 0. For a
  run started by hand, `--json` / `--json-stream` report `ok`, because
  `after_run` has already mapped HALT to 0. A run a loop controller started
  reports `ok: false` with `exit_code` 75/76 (`headless.json_run`). The REPL,
  subagents, swarm and `js --bench` call `initialize` too and simply continue
  after it returns.
- Then `cli._main` → `loop_controller.after_run(code, argv, ...)`. For a run
  started by hand, 76 → exit 0, and 75 → re-run the same command line as fresh
  processes (no `--session`/`--session-key`, no `JS_SESSION`, the same stdin,
  `-C` with the root of the jail the run was in) for as long as each ends on 75.
  A run that a controller started (`JS_LOOP_CHILD` in its env, taken out by
  `claim_child`) hands the code up instead, and on 75 writes its jail's root to
  the file that variable names.

## --loop and the loop controller

`js --loop [N|Nm|Nh] ...`: right after parsing the command line, `cli._main`
calls `loop_controller.run(argv, limit, ...)` instead of running.

- `parse_limit`: `""` (bare `--loop`) means unlimited. `5` means 5 completed
  runs, and `30m` / `2h` set a deadline.
- Each run is `python -m js <argv without --loop>` in a new session group, with
  `JS_LOOP_CHILD` set. With no `-p` or stdin, and no command word, it adds
  `-p "Carry out your assigned task for this fresh session."`
  (`snippets/fresh-session.md`). Piped stdin is read once and replayed to each run.
- Exit handling:
  - 76 (HALT) → stop, exit 0
  - 0 or 75 → completed += 1
  - 130 → stop, 130
  - other codes → failure. A counted loop stops at once. An unlimited loop
    retries with backoff `min(2**(failures-1), LOOP_BACKOFF_MAX)` up to
    `LOOP_FAILURES_MAX` in a row.
  - attempts are capped at `N × LOOP_ATTEMPTS_MULTIPLIER`
- ^C, SIGTERM or SIGHUP in the controller stops the child's process group and
  the groups it detached (SIGINT, SIGTERM, then SIGKILL) and exits 130.

Tests: `tests/test_loop_controller.py`, `tests/test_loop_events.py`,
`tests/test_loop_signal_status.py`.
