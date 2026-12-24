# Testing the REPL without a human

There are three levels:

1. **`tests/repl_driver.py`.** The real REPL loop runs over a stub screen; whole lines are typed. This is the fastest level, and most REPL tests use it.
2. **The real `screen.build_app`** fed raw bytes through `prompt_toolkit.input.create_pipe_input()`, for keys, paste and Ctrl-W. When rendering matters, add a `Vt100_Output` into a VT100 cell model.
3. **A real `js` process in a pty** (`examples/drive_repl_pty.py`), for "does it look right on a real terminal".

On every level, the chat's `session.txt` is the plain-text record of the conversation.
What was drawn is in `capsys` (level 1) or the terminal bytes (levels 2 and 3).

## `tests/repl_driver.py`

It fakes **only the screen**:
- `stub_screen` replaces `screen.build_app` with an `AppStub` (`run_async`, `exit`, `invalidate`). The stub feeds your lines to the REPL's real `on_line`, then sends EOF.
- It also substitutes a `VisibleScrollback` (a real `Scrollback` whose `append` and `Reply.commit` also write to `sys.stdout`), so `capsys` sees the screen.

The model is **not** faked. Stub it yourself:
- the whole turn: `runtime.run_turn_async` (`record_turns`, `turn_stub`);
- or just the network call: `runtime.model_client.stream_model_async`. Then the real runtime, display and store all run.

| Helper | What it does |
|---|---|
| `run_async(monkeypatch, cfg, lines, *, wait=False, screen_parts=None, **state_kwargs) -> state` | builds `repl.Repl(cfg, state, spec)` and runs it over the stub screen. This is the main entry point. It skips `start_repl`, so there is no jsrc replay and no banner |
| `type_into_js(monkeypatch, lines, *argv, wait=True, screen_parts=None) -> int` | the whole real startup path: `stub_screen`, stdin reported as a tty, `cli.main(argv)` |
| `stub_screen(monkeypatch, lines, *, wait=False, screen_parts=None)` | `lines` is a list or `async f(on_line[, on_ex])`. With `wait=True` it waits for idle between lines; otherwise lines go in back to back, so they queue or steer. `screen_parts` captures the kwargs `build_app` was called with |
| `record_turns(monkeypatch) -> list[TurnCall]` | patches `runtime.run_turn_async` to record each turn (`cfg`, messages, a settings copy, kwargs) and answer nothing |
| `turn_stub(turn)` | wraps a sync `turn(cfg, system, messages, telemetry, **kw)` as the coroutine the REPL awaits |
| `repl_state(cfg, **kw) -> (state, spec)` | the state `main` would start the REPL with |
| `handled_while_a_turn_runs(monkeypatch, cfg, lines, **kw) -> list[str]` | types `go`, holds that turn open, types `lines`, and returns the ones that reached `handle_command` |
| `within(awaitable, what, timeout=WAIT_TIMEOUT)`, `thread_event(event, what, timeout=…)` | waits that fail the test by name instead of hanging (`WAIT_TIMEOUT = 10`) |
| `settled()` | one `sleep(0)`, so loop-queued writes land |
| `output_of(enter, capsys, line) -> str` | what typing `line` printed |

`tests/turn_driver.py` has `reply(*calls, text="")`, a `ModelStreamResult` with
tool calls or text. Use it with a stubbed `stream_model_async`.

`tests/conftest.py` has an autouse fixture that sets HOME to `tmp_path`, strips
`JS_*` and XDG variables, and keeps the model catalog local. A test's js home
is therefore `tmp_path/.js`.

### A complete test

`examples/repl_turn_example.py` (it passes; about 0.6 s):

```python
from repl_driver import run_async
from turn_driver import reply

from js import runtime
from js.config import from_env
from js.memory import load_replay_messages

ANSWER = "Hello from the fake model"

def test_a_typed_line_gets_a_streamed_answer_on_screen(monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)
    calls = []
    async def fake_stream(**kwargs):
        calls.append(list(kwargs["messages"]))   # copy: the runtime appends to it later
        kwargs["on_text"](ANSWER)
        return reply(text=ANSWER)
    monkeypatch.setattr(runtime.model_client, "stream_model_async", fake_stream)

    run_async(monkeypatch, from_env(), ["say hi"], wait=True)

    assert len(calls) == 1 and "say hi" in str(calls[0][-1])
    assert ANSWER in capsys.readouterr().out
    [session] = (tmp_path / ".js" / "var" / "sessions").rglob("session.jsonl")
    assert [m["role"] for m in load_replay_messages(session)] == ["user", "assistant"]
    text = (session.parent / "session.txt").read_text(encoding="utf-8")
    assert "say hi" in text and ANSWER in text
```

Ways to run it:
- Inside `tests/`: `just test-file tests/test_<topic>.py`.
- From anywhere else: `PYTHONPATH=tests uv run --extra test pytest -q -n0 -p conftest --rootdir . <file>`.
  - `-p conftest` loads the HOME isolation. Without it, a test outside `tests/` writes into the real `~/.js`.
  - `PYTHONPATH=tests` makes `repl_driver` importable.

`just test-all` runs bare `pytest` over the whole repository. Do not leave a
`test_*.py` file outside `tests/`.

### Patterns from the suite

- **What reached the turn.** `calls = record_turns(monkeypatch)`, then `run_async(..., ["/set EFFORT high", "go"], wait=True)`, then assert on `calls[-1].cfg` / `.settings` (`tests/test_repl_harness.py`).
- **Refused mid-turn.** `handled_while_a_turn_runs(monkeypatch, cfg, ["/new"])` (`tests/test_nonblocking_repl.py`).
- **Keys and paste.** Build the real app with `create_pipe_input()` and send raw bytes, e.g. `"\x1b[200~…\x1b[201~"` for a bracketed paste (`tests/test_paste_collapse.py`, `tests/test_subagent_windows.py`).
- **Redraw correctness.** The real `build_app`, a `Vt100_Output` and a hand-written cell model (`tests/test_screen_redraw.py`).
- **Lifecycle through `cli.main`.** A `_Screen` stub plus a recording fake terminal (`tests/test_screen_lifecycle.py`).
- **Pure renderers.** Call the function directly and compare plain text (`fset.plain`): `tool_display.render_exchange` (`tests/test_tool_display.py`), `status_bar.status_line` (`tests/test_status_bar.py`), `ReasoningBlock` (`tests/test_reasoning_display.py`).
- **A real pty.** `tests/test_answer_on_screen.py` opens a pty, but only for `-p`.

AGENTS.md says not to assert on wording or styling that could change without
anything being wrong. Assert on structure: which text reached the model, the
session file, whether a row folds, whether the bar fits its width.

### Focused suites

```bash
just test-file tests/test_repl_harness.py
uv run --extra test pytest -q tests/test_repl_harness.py tests/test_nonblocking_repl.py tests/test_screen_lifecycle.py
just test-cli                 # -p mode + REPL harness
```

## A real REPL in a pty

`examples/drive_repl_pty.py`:
- starts a local HTTP server that replays `tests/fixtures/cpa_sonnet_stream.sse`;
- runs `python -m js --home <tmp>/.js -m claude-sonnet-5-6` with `JS_PROVIDER=anthropic`, `JS_BASE_URL=<server>`, `JS_API_KEY=fixture`, `JS_MODEL_CATALOG_AUTO_REFRESH=off` on a pty of a given size;
- waits for the start line (`js · model · agent · /help`), types each argument line, waits for the recorded answer, types `exit`;
- prints the exit code and the chat's `session.txt`, and saves the raw terminal bytes as `screen.raw` in the temporary home.

```bash
uv run --extra test python defaults/lib/skills/js-repl-screen/examples/drive_repl_pty.py
uv run --extra test python defaults/lib/skills/js-repl-screen/examples/drive_repl_pty.py --rows 30 --cols 100 "/debug on" hello
```

It takes about 2-3 s and needs no network or credentials. To check cell
positions, feed `screen.raw` to a terminal emulator such as `pyte`.

## What a chat keeps

js saves the conversation, not the screen. In
`~/.js/var/sessions/<project>/<chat>/`:

- `session.txt` is the readable form: one `#NNNN HH:MM speaker text` entry per
  message, one line per tool call, no tool output.
- `session.jsonl` is the record: what the model saw, tool results included, and
  `event:` marks for failures and compaction attempts.

js's notices, the banner, slash-command output and folds are in neither. When
someone reports what they saw on screen, read `session.txt` first, then ask for
a screenshot or reproduce it with the pty driver.
