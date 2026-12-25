"""Windows under a large nested fan-out: every subagent gets a window that
knows which agent started it, a window whose agent has ended closes by
itself as WINDOW_CLOSE says and stays reachable through /window reopen, a
full screen gives an ended window's place to a new one, and the window keys
and ops are listed from where they are defined."""

from __future__ import annotations

import asyncio
import contextvars
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from prompt_toolkit.application import create_app_session
from prompt_toolkit.history import InMemoryHistory
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from repl_driver import repl_state, run_async
from test_subagent_windows import _settle, _text, _until, _worker
from turn_driver import reply

from js import (
    agents_view,
    cli,
    fset,
    keys,
    messages as msgs,
    repl,
    repl_commands,
    repl_window_commands,
    runtime,
    screen,
    screen_scrollback,
    session_store,
    status_bar,
    subagent_windows,
    text_layout,
)
from js.config import from_env
from js.memory import load_replay_messages
from js.toolkit import ToolContext, subagents, task_jobs, task_tree

SGR = re.compile(r"\x1b\[[0-9;]*m")
LAUNCH = {"agent": "w", "kind": "task", "index": 1, "total": 1, "model": "m", "provider": "p",
          "route": "p/m", "effort": "", "tools": 0, "session": "", "session_file": ""}


def _subagent_windows() -> subagent_windows.SubagentWindows:
    windows = screen.Windows()
    windows.set_main(screen_scrollback.Scrollback())
    owner = subagent_windows.SubagentWindows(windows, SimpleNamespace(loop=None, turn_active=lambda: False))
    owner.attach(SimpleNamespace(invalidate=lambda: None))
    return owner


def _launch(owner, session: str, context: contextvars.Context | None = None):
    """Open a window for a subagent started from ``context`` (by default the
    caller's, the main conversation's) and start its run, which runs until
    `finished`; the window and the context its run has, from which it
    launches subagents of its own."""
    context = (context or contextvars.copy_context()).copy()
    window = context.run(owner.open, {**LAUNCH, "session": session, "path": session})
    if window is not None:
        window.running(SimpleNamespace(turn_status=None), f"task for {session}")
        window.task = asyncio.get_running_loop().create_future()
    return window, context


def _with(setting: dict, body) -> None:
    fset.bind_settings(setting)
    try:
        asyncio.run(body())
    finally:
        fset.bind_settings(None)


def test_an_ended_window_off_screen_closes_and_one_on_screen_closes_when_left():
    async def body():
        owner = _subagent_windows()
        windows = owner.windows
        hidden, _ = _launch(owner, "a-01")
        watched, _ = _launch(owner, "b-01")
        windows.switch(watched.number)

        hidden.finished()
        watched.finished()

        assert windows.numbers() == [1, watched.number]
        windows.switch(1)
        assert windows.numbers() == [1]
        assert owner.closed_windows == [watched, hidden]

    _with({"WINDOW_CLOSE": "ended"}, body)


def test_seen_mode_keeps_an_ended_window_until_its_output_has_been_on_screen():
    async def body():
        owner = _subagent_windows()
        windows = owner.windows
        window, _ = _launch(owner, "a-01")
        window.scrollback.append("unseen\n")
        window.scrollback.flush()

        window.finished()
        assert windows.numbers() == [1, window.number]
        windows.switch(window.number)
        windows.switch(1)
        assert windows.numbers() == [1]

    _with({"WINDOW_CLOSE": "seen"}, body)


def test_never_mode_keeps_ended_windows_until_kill_finished_clears_them_all():
    async def body():
        owner = _subagent_windows()
        windows = owner.windows
        ended = [_launch(owner, f"a-0{n}")[0] for n in range(1, 4)]
        running, _ = _launch(owner, "b-01")
        windows.show(ended[0].number)
        windows.view(ended[1].number).name = "keep"
        for window in ended:
            window.finished()
        windows.switch(1)
        assert windows.numbers() == [1, *(w.number for w in ended), running.number]

        assert owner.close_ended() == 3
        assert windows.numbers() == [1, running.number]

    _with({"WINDOW_CLOSE": "never"}, body)


def test_a_named_window_does_not_close_by_itself():
    async def body():
        owner = _subagent_windows()
        window, _ = _launch(owner, "a-01")
        owner.windows.view(window.number).name = "mine"

        window.finished(subagent_windows.ERROR)

        assert owner.windows.numbers() == [1, window.number]

    _with({"WINDOW_CLOSE": "ended"}, body)


def test_a_full_screen_closes_the_window_that_ended_longest_ago_and_never_a_running_one():
    async def body():
        owner = _subagent_windows()
        first, _ = _launch(owner, "a-01")
        second, _ = _launch(owner, "a-02")
        running, _ = _launch(owner, "a-03")
        first.finished()
        second.finished()

        newer, _ = _launch(owner, "a-04")
        assert newer is not None and newer.number == first.number
        assert first in owner.closed_windows
        newest, _ = _launch(owner, "a-05")
        assert newest is not None and newest.number == second.number
        assert _launch(owner, "a-06")[0] is None
        assert running.is_open()

    _with({"WINDOW_CLOSE": "never", "WINDOW_MAX": 4}, body)


def test_a_window_knows_who_started_its_agent_and_up_goes_there():
    async def body():
        owner = _subagent_windows()
        windows = owner.windows
        worker, worker_context = _launch(owner, "worker-01")
        helper, helper_context = _launch(owner, "helper-01", worker_context)
        nested, _ = _launch(owner, "helper-01", helper_context)
        other, _ = _launch(owner, "worker-02")

        rows = owner.rows()
        assert {row["number"]: row["parent"] for row in rows} == {
            1: None, worker.number: 1, helper.number: worker.number, nested.number: helper.number, other.number: 1}
        assert len(rows) == 5
        windows.switch(nested.number)
        assert windows.up() and windows.current == helper.number
        assert windows.up() and windows.current == worker.number
        assert windows.up() and windows.current == 1
        assert not windows.up()

        windows.kill(helper.number)
        row = next(row for row in owner.rows() if row["number"] == nested.number)
        assert row["parent"] == worker.number
        assert row["started_by"] == "helper-01"

    _with({"WINDOW_CLOSE": "never"}, body)


def test_a_subagent_with_no_window_still_names_its_children_s_launcher():
    async def body():
        owner = _subagent_windows()
        worker, worker_context = _launch(owner, "worker-01")
        _launch(owner, "filler-01")
        windowless, windowless_context = _launch(owner, "helper-01", worker_context)
        assert windowless is None
        owner.windows.close(owner.windows.numbers()[-1])

        child, _ = _launch(owner, "nested-01", windowless_context)

        row = next(row for row in owner.rows() if row["number"] == child.number)
        assert row["parent"] == worker.number
        assert row["started_by"] == "helper-01"

    _with({"WINDOW_CLOSE": "never", "WINDOW_MAX": 3}, body)


def test_reopen_brings_a_closed_window_back_with_its_output():
    async def body():
        owner = _subagent_windows()
        window, _ = _launch(owner, "a-01")
        window.scrollback.append("what it said\n")
        window.finished()
        assert not window.is_open()

        assert owner.reopen("1") is None
        assert window.is_open() and owner.windows.current == window.number
        assert "what it said" in _text(owner.windows.scrollback())
        assert owner.closed_windows == []
        assert owner.reopen("1") is not None

    _with({"WINDOW_CLOSE": "ended"}, body)


def test_the_oldest_closed_window_reopens_when_that_closes_another():
    async def body():
        owner = _subagent_windows()
        for name in "abcde":
            window, _ = _launch(owner, name)
            window.finished()
        assert [closed.who() for closed in owner.closed_windows] == ["c", "b", "a"]
        assert owner.reopen("a") is None
        assert owner.windows.view().owner.who() == "a"
        assert "a" not in [closed.who() for closed in owner.closed_windows]

    _with({"WINDOW_CLOSE": "never", "WINDOW_MAX": 3}, body)


def _is_line(row: str, message: msgs.Message, name: str, label: str = "VARIES") -> bool:
    """Whether ``row`` is ``message``, the line of a subagent's start or of
    its good end, for the subagent ``name`` and its task ``label``."""
    line = message.words(name=name, label=label, outcome=msgs.SUBAGENT_OUTCOME_OK.words(), position="", effort="",
                         window="", tokens="", model="VARIES", elapsed="VARIES")
    return all(part.strip() in row for part in line.split("VARIES"))


def _repl(monkeypatch, tmp_path, script, child):
    """The REPL over ``script(on_line, windows)``: the main turn for a line
    "launch AGENT a,b" launches AGENT once per task; ``child(cfg, messages)``
    stands in for every subagent's turn."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("JS_DEFAULT_AGENT", raising=False)
    monkeypatch.delenv("JS_SESSION", raising=False)
    monkeypatch.chdir(tmp_path)
    for name in ("worker", "helper"):
        agent = tmp_path / ".js" / "etc" / "agents" / "subagents" / name
        agent.mkdir(parents=True)
        (agent / "agent.yaml").write_text("tools: []\n", encoding="utf-8")
        (agent / "01-prompt.md").write_text(f"{name.upper()}\n", encoding="utf-8")

    async def turn(cfg, system, messages, telemetry, **kwargs):
        if cfg.agent_id in ("subagents/worker", "subagents/helper"):
            await child(cfg, messages)
            return
        text = str(messages[-1]["content"])
        if text.startswith("launch "):
            _verb, agent, tasks = text.split(" ", 2)
            context = ToolContext(cwd=tmp_path)
            context.config = cfg
            # Every agent of the fan-out runs at once.
            context.subagent_max_workers = 64
            await subagents.task_async(tasks=tasks.split(","), agent_id=agent, context=context)
        messages.append({"role": "assistant", "content": "main done"})

    async def driver(on_line):
        await script(on_line, subagents.window_opener.get().__self__)

    monkeypatch.setattr(cli.runtime, "run_turn_async", turn)
    run_async(monkeypatch, from_env(), driver)


def test_a_nested_fan_out_gets_a_window_for_every_agent_and_they_close_once_ended(monkeypatch, tmp_path):
    release = asyncio.Event()
    workers, helpers = 8, 4

    async def child(cfg, messages):
        print(f"{cfg.agent_id} working")
        if cfg.agent_id == "subagents/worker":
            context = ToolContext(cwd=tmp_path)
            context.config = cfg
            context.subagent_max_workers = 64
            await subagents.task_async(tasks=[f"help {n}" for n in range(helpers)], agent_id="helper",
                                       context=context)
        else:
            await release.wait()
        messages.append({"role": "assistant", "content": "done"})

    async def script(on_line, windows):
        await on_line("launch worker " + ",".join(f"work {n}" for n in range(workers)))
        await _until(lambda: len(windows.windows.numbers()) == 1 + workers + workers * helpers, timeout=30)
        rows = windows.rows()
        path = {row["number"]: session_store.run_path(
                    Path(windows.windows.view(row["number"]).owner.launch["session_file"]))
                for row in rows if row["number"] != 1}
        assert all(path[row["number"]] in row["who"] for row in rows[1:])
        worker_rows = [row for row in rows[1:] if path[row["number"]].rsplit("/", 1)[-1].startswith("subagents__worker")]
        helper_rows = [row for row in rows[1:] if path[row["number"]].rsplit("/", 1)[-1].startswith("subagents__helper")]
        assert len(worker_rows) == workers and len(helper_rows) == workers * helpers
        assert all(row["parent"] == 1 for row in worker_rows)
        assert all(path[row["number"]].startswith(path[row["parent"]] + "/") for row in helper_rows)
        assert all(row["kind"] == "running" for row in rows[1:])
        listed = [int(fields["number"]) for message, fields
                  in repl_window_commands.list_lines(windows, keys.default_keymap()) if message is msgs.WINDOW_ROW]
        assert sorted(listed) == windows.windows.numbers()
        release.set()
        await _until(lambda: windows.windows.numbers() == [1], timeout=30)
        assert len(windows.closed_windows) == workers + workers * helpers

    _repl(monkeypatch, tmp_path, script, child)


def test_a_window_names_its_agent_as_its_subagent_lines_do(monkeypatch, tmp_path):
    """One name and one label for a subagent everywhere it shows: its start
    line, its window's overview row and split-screen line, its task-tree line
    and its agents-pane row give its handle and run's path
    (`task_jobs.agent_name`) and its caller's label."""
    release = asyncio.Event()
    sessions: dict[str, str] = {}
    contexts: dict[str, ToolContext] = {}

    async def child(cfg, messages):
        sessions[cfg.agent_id] = cfg.session_file
        if cfg.agent_id == "subagents/worker":
            context = contexts["worker"] = ToolContext(cwd=tmp_path)
            context.config = cfg
            await subagents.task_async(tasks=["check the lexer\nin detail"], labels=["lexer audit"],
                                       agent_id="helper", context=context)
        else:
            await release.wait()
        messages.append({"role": "assistant", "content": "done"})

    async def script(on_line, windows):
        await on_line("launch worker audit the screen")
        await _until(lambda: len(windows.windows.numbers()) == 3)
        rows = {row["number"]: row for row in windows.rows()}
        helper = next(row for row in rows.values() if row["parent"] not in (None, 1))
        handle = windows.windows.view(helper["number"]).owner.launch["handle"]
        assert helper["who"] == task_jobs.agent_name(handle, session_store.run_path(Path(sessions["subagents/helper"])))
        assert helper["task"] == "lexer audit"
        assert rows[helper["parent"]]["task"] == task_jobs.task_label("audit the screen")
        line = windows.windows.label(windows.windows.view(helper["number"]))
        assert helper["who"] in line and helper["task"] in line
        # Its start line, in the window of the worker that started it.
        await _until(lambda: any(_is_line(row, msgs.SUBAGENT_STARTED, helper["who"], helper["task"]) for row in
                                 _text(windows.windows.view(helper["parent"]).scrollback).splitlines()))
        owner = contexts["worker"].task_owner
        _job, worker = task_jobs.find_worker(handle, owner)
        assert (worker.name, worker.label) == (helper["who"], helper["task"])
        assert worker.name in task_tree.node_line(worker) and worker.label in task_tree.node_line(worker)
        pane = "".join(text for _style, text in agents_view.AgentsView(lambda: task_jobs.jobs(owner)).fragments(200))
        assert worker.name in pane and worker.label in pane
        release.set()
        await _until(lambda: windows.windows.numbers() == [1])

    _repl(monkeypatch, tmp_path, script, child)


def test_a_window_watched_as_its_agent_ends_closes_when_left_and_reopens(monkeypatch, tmp_path):
    release = asyncio.Event()

    async def child(cfg, messages):
        print("the helper's output")
        await release.wait()
        messages.append({"role": "assistant", "content": "done"})

    async def script(on_line, windows):
        await on_line("launch helper one")
        await _until(lambda: windows.windows.numbers() == [1, 2])
        await on_line("/window 2")
        release.set()
        await _until(lambda: not windows.windows.view(2).owner.busy())
        await _settle()
        assert windows.windows.numbers() == [1, 2]
        await on_line("/window 1")
        assert windows.windows.numbers() == [1]
        await on_line("/window reopen 1")
        assert windows.windows.current == 2
        assert "the helper's output" in _text(windows.windows.view(2).scrollback)

    _repl(monkeypatch, tmp_path, script, child)


def test_window_lifecycle_draws_once_per_destination_in_a_real_split(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("JS_MODEL", "offline")
    monkeypatch.setenv("JS_WINDOW_CLOSE", "never")
    _worker(tmp_path)
    parent = tmp_path / ".js" / "etc" / "agents" / "defaultagent"
    parent.mkdir(parents=True)
    (parent / "agent.yaml").write_text("tools: [task:eager]\n")
    (parent / "01-prompt.md").write_text("Fixture parent\n")
    cfg = from_env()
    state, spec = repl_state(cfg)
    session = repl.Repl(cfg, state)
    calls: list[str] = []

    async def model(**kwargs):
        message = kwargs["messages"][-1]
        if message.role == "tool":
            calls.append("tool result")
        else:
            calls.append("".join(part.text for part in message.parts if part.kind == "text"))
        if calls[-1] == "delegate":
            return reply(("worker-call", "task", '{"agent_id":"worker","tasks":["model work"]}'))
        kwargs["on_text"]("offline answer")
        return reply(text="offline answer")

    monkeypatch.setattr(runtime.model_client, "stream_model_async", model)

    def counts(text, owner):
        """How many start lines and how many end lines of ``owner``'s run ``text`` has."""
        return tuple(sum(_is_line(row, message, owner.who()) for row in text.splitlines())
                     for message in (msgs.SUBAGENT_STARTED, msgs.SUBAGENT_FINISHED))

    def frame(app):
        data = app.renderer.last_rendered_screen.data_buffer
        return "\n".join("".join(row[x].char for x in sorted(row)) for _, row in sorted(data.items()))

    async def drive():
        with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
            ready = asyncio.Event()

            def build_screen(**kwargs):
                nonlocal app, windows
                windows = kwargs["windows"]
                app, scrollback = screen.build_app(**kwargs)
                app.after_render += lambda _: ready.set()
                return app, scrollback

            app = windows = None
            task = asyncio.create_task(session.run(build_screen))
            try:
                await _until(ready.is_set)
                pipe.send_text("/window new agent subagents/worker\r")
                await _until(lambda: windows.visible == [1, 2])
                typed = windows.view(2).owner
                pipe.send_text("typed work\r")
                await _until(typed.ended_here)
                await _until(lambda: counts(frame(app), typed)[1])
                assert counts(frame(app), typed) == (1, 1)
                assert counts(_text(typed.scrollback), typed) == (1, 1)
                assert counts(_text(windows.main.scrollback), typed) == (0, 0)
                assert calls == ["typed work"]

                pipe.send_text("\x171delegate\r")
                await _until(lambda: windows.view(3) and windows.view(3).owner.ended_here())
                assert windows.visible == [1, 2]
                worker = windows.view(3).owner
                # In the chat that started it a subagent has one row, which now says how it ended.
                await _until(lambda: counts(frame(app), worker) == (0, 1))
                assert counts(_text(windows.main.scrollback), worker) == (0, 1)
                painted = app.render_counter
                pipe.send_text("\x173")
                await _until(lambda: windows.visible == [3, 2] and app.render_counter > painted)
                assert counts(frame(app), worker) == (1, 1)
                assert counts(_text(worker.scrollback), worker) == (1, 1)
                # The parent's tool round and background-result reminder can
                # also call the model; each submitted prompt must reach it once.
                assert [call for call in calls if call in {"typed work", "delegate", "model work"}] == [
                    "typed work", "delegate", "model work",
                ]

                for owner, prompt in ((typed, "typed work"), (worker, "model work")):
                    records = load_replay_messages(Path(owner.launch["session_file"]))
                    assert [row["content"] for row in records if row.get("role") == "user"] == [prompt]
                assert counts(_text(windows.main.scrollback), worker) == (0, 1)
                assert counts(_text(windows.main.scrollback), typed) == (0, 0)
            finally:
                if app is not None and app.is_running:
                    app.exit()
                await task

    asyncio.run(drive())


def test_window_keys_lists_every_window_key_as_bound_and_every_op():
    keymap, errors = keys.parse("bind c-w x window_next\nunbind c-w u\n", "/k")
    assert errors == []

    text = "\n".join(message.text(**fields) for message, fields in repl_window_commands.key_lines(keymap))
    # A text wider than the screen goes on, wrapped, under its column.
    words = " ".join(text.split())

    digits = {f"window_{n}" for n in range(1, screen.Windows.KEYED + 1)}
    for name in keys.WINDOW_KEYS:
        if name in digits:
            continue
        for sequence in keymap[name]:
            assert msgs.describe_keys(sequence) in text, name
        assert keys.ACTION_BY_NAME[name].doc() in words
    # Ctrl-W then each digit is one row, from the first digit's key to the last's.
    assert msgs.describe_keys(keymap["window_1"][0]) in text
    assert msgs.describe_keys(keymap[f"window_{screen.Windows.KEYED}"][0]) in text
    assert msgs.describe_keys(("c-w", "x")) in text
    assert msgs.KEY_UNBOUND in text
    for name, op in repl_window_commands.OPS.items():
        assert name in text and op.doc.words() in words


def test_help_window_and_window_keys_list_the_bindings_outside_a_screen(capsys):
    state = SimpleNamespace(windows=None, keymap=keys.default_keymap())

    repl_commands._cmd_help("window", state, None)
    helped = capsys.readouterr().out
    repl_window_commands._cmd_window("keys", state, None)
    listed = capsys.readouterr().out

    for shown in (helped, listed):
        assert msgs.describe_keys(("c-w", "?")) in SGR.sub("", shown)


def _drive(keys_typed: list[str], windows: screen.Windows):
    lines: list[str] = []
    buffers: list[str] = []

    def on_line(line: str) -> None:
        lines.append(line)

    async def main() -> None:
        with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
            app, _scrollback = screen.build_app(
                prompt="> ", history=InMemoryHistory(), completer=None,
                on_line=on_line, on_interrupt=lambda: None, on_eof=lambda: None, windows=windows,
            )
            task = asyncio.ensure_future(app.run_async())
            for chunk in keys_typed:
                await asyncio.sleep(0.05)
                pipe.send_text(chunk)
            await asyncio.sleep(0.2)
            buffers.append(app.current_buffer.text)
            app.exit()
            await task

    asyncio.run(main())
    return lines, buffers[0]


def test_the_list_and_keys_keys_run_their_commands_and_goto_starts_one():
    lines, _ = _drive(["\x17?", "\x17l"], screen.Windows())
    assert lines == ["/window keys", "/window"]

    lines, left = _drive(["half typed", "\x17g"], screen.Windows())
    assert left == "/window "
    lines, _ = _drive(["\x17g", "12\r"], screen.Windows())
    assert lines == ["/window 12"]


def test_the_active_and_up_keys_move_between_windows():
    windows = screen.Windows()
    windows.set_main(screen_scrollback.Scrollback())
    for _ in range(4):
        windows.open()
    for number in (3, 5):
        windows.view(number).scrollback.append("out\n")
        windows.view(number).scrollback.flush()
    windows.parent_of = lambda view: {3: 2, 2: 1}.get(view.number)

    _drive(["\x17+"], windows)
    assert windows.current == 3
    _drive(["\x17u"], windows)
    assert windows.current == 2


def test_split_focus_keys_follow_screen_order_and_respect_explicit_bindings():
    async def drive(keymap, steps):
        with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
            owner = _subagent_windows()
            windows = owner.windows
            hidden, _ = _launch(owner, "hidden-worker")
            windows.show(windows.open().number)
            windows.switch(1)
            windows.show(windows.open().number)
            assert windows.visible == [1, 4, 3]
            app, _ = screen.build_app(
                prompt="> ", history=InMemoryHistory(), completer=None,
                on_line=None, on_interrupt=lambda: None, on_eof=lambda: None, windows=windows, keymap=keymap,
            )
            ready = asyncio.Event()
            task = asyncio.create_task(app.run_async(pre_run=ready.set))
            try:
                await _until(ready.is_set)
                for chord, focus, visible in steps:
                    pipe.send_text(chord)
                    await _until(lambda: windows.current == focus)
                    assert windows.visible == visible
                assert hidden.is_open()
            finally:
                app.exit()
                await task

    split = [1, 4, 3]
    asyncio.run(drive(keys.default_keymap(), [
        ("\x17w", 3, split), ("\x17w", 1, split), ("\x17\x17", 4, split),
        ("\x17p", 3, split), ("\x17n", 4, split), ("\x17b", 3, split), ("\x172", 2, [1, 4, 2]),
        ("\x17n", 3, split), ("\x17p", 2, [1, 4, 2]),
    ]))
    keymap, errors = keys.parse("bind c-w w window_1\nbind c-w c-w window_3\n", "/k")
    assert not errors
    asyncio.run(drive(keymap, [("\x17w", 1, split), ("\x17\x17", 3, split)]))

    _, buffer = _drive(["one two\x17\x17x"], screen.Windows())
    assert buffer == "x"


def _numbers(text: str) -> set[int]:
    found: set[int] = set()
    for part in text.split(","):
        low, _, high = part.partition("-")
        found |= set(range(int(low), int(high or low) + 1))
    return found


def test_the_bar_names_the_active_windows_and_fits():
    active = [*range(2, 30), 33, *range(40, 60)]
    assert _numbers(status_bar.activity_numbers(active)) == set(active)

    for width in (200, 80, 50):
        line = status_bar.status_line(
            width, clock="12:00", provider="p", model="m", context_tokens=None, phase="", output_tokens=None,
            throbber="", agent_id="a", session_short="chat", cache_pct=40, window=41, activity=active)
        assert len(fset.plain(line)) == width


def test_agents_open_tracks_the_conversation_through_renumber_close_and_reuse(monkeypatch, tmp_path):
    async def child(cfg, messages):
        messages.append({"role": "assistant", "content": "done"})

    async def script(on_line, owner):
        windows = owner.windows
        await on_line("/window new")
        await on_line("/agent subagents/worker")
        await on_line("first")
        await _until(lambda: windows.view(2).owner.ended_here())
        worker = windows.view(2).owner
        handle = worker.launch["handle"]
        await on_line("/window number 7")
        await on_line("/window new")
        replacement = windows.view(2)
        assert windows.view() is replacement
        await on_line(f"/agents open {handle}")
        assert windows.view() is worker.view
        await on_line("/window kill")
        assert windows.view() is replacement
        await on_line(f"/agents open {handle}")
        assert windows.view() is replacement
        await on_line(f"/window reopen {handle}")
        assert windows.view() is worker.view
        await on_line("/agent subagents/helper")
        await _until(lambda: worker.agent == "subagents/helper" and not worker.busy())
        await on_line("/window 1")
        await on_line(f"/agents open {handle}")
        assert windows.view() is worker.view

    monkeypatch.setenv("JS_WINDOW_CLOSE", "never")
    _repl(monkeypatch, tmp_path, script, child)


@pytest.mark.parametrize("stop", ["/agents stop", "^C"])
def test_lines_whose_run_has_not_started_come_back_when_it_is_stopped(monkeypatch, tmp_path, stop):
    release, ran, back = asyncio.Event(), [], []

    async def child(cfg, messages):
        ran.append(messages[-1]["content"])
        if ran[-1] == "holds the only slot":
            await release.wait()
        messages.append({"role": "assistant", "content": "done"})

    async def script(on_line, owner):
        await on_line("/window new agent subagents/worker")
        window = owner.windows.view().owner
        await on_line("first")
        await _until(window.ended_here)
        await on_line("/window new agent subagents/helper")
        await on_line("holds the only slot")
        await _until(lambda: len(ran) == 2)
        await on_line(f"/window {window.number}")
        owner.give_back = back.append
        await on_line("one")
        await on_line("two")
        assert window.worker.state == "queued"
        if stop == "^C":
            window.cancel()
        else:
            # From another window, where they wait for this one: the input line is that one's.
            await on_line("/window 1")
            await on_line(f"/agents stop {window.worker.handle}")
            await _until(lambda: not window.busy())
            assert back == []
            await on_line(f"/window {window.number}")
        await _until(window.ended_here)
        release.set()
        await on_line("three")
        await _until(lambda: "three" in ran and window.ended_here())

    monkeypatch.setenv("JS_WINDOW_CLOSE", "never")
    monkeypatch.setenv("JS_SUBAGENT_WORKERS_MAX", "1")
    _repl(monkeypatch, tmp_path, script, child)
    assert "\n".join(back).splitlines() == ["one", "two"]
    assert ran == ["first", "holds the only slot", "three"]


def test_an_opened_finished_agent_names_its_window_only_while_o_can_show_it(monkeypatch, tmp_path):
    async def child(cfg, messages):
        messages.append({"role": "assistant", "content": "**Worktree:** ready.\n\n" + "a long line " * 10 * agents_view.LATEST_ROWS})

    async def script(on_line, owner):
        windows = owner.windows
        await on_line("launch worker one")
        # It ended and its window closed by itself: kept for /window reopen.
        await _until(lambda: windows.numbers() == [1] and owner.closed_windows)
        worker = owner.closed_windows[0].context.task_worker
        assert worker.window == 2
        view = agents_view.AgentsView(lambda: [worker.job], open_window=owner.show_worker,
                                      window_of=owner.window_of)
        view.toggle()

        def window_field() -> str | None:
            fields = {label: value for label, value, _md in view.current().detail}
            return fields.get(msgs.AGENTS_FIELD_WINDOW.words())

        # The number it started in is gone: the row does not offer it, and o says the same.
        assert window_field() == msgs.AGENTS_WINDOW_CLOSED.words(handle=worker.handle)
        assert view.window() == msgs.AGENTS_WINDOW_SHUT.words(handle=worker.handle)
        assert windows.current == 1
        # Nothing in the row says o shows a window o cannot show.
        drawn = "\n".join("".join(text for _style, text in line) for line in view._detail_lines(view.current(), 60))
        assert msgs.AGENTS_WINDOW_OPEN.words(number=worker.window) not in drawn

        # Open again (leaving it would close it again), the row names the
        # number it is open under now, and o shows it.
        await on_line(f"/window reopen {worker.handle}")
        number = windows.current
        assert number != 1 and owner.window_of(worker) == (agents_view.WINDOW_OPEN, number)
        assert window_field() == msgs.AGENTS_WINDOW_OPEN.words(number=number)
        assert view.window() == "" and windows.current == number

        # The latest text is drawn as an answer is: no Markdown marks, wrapped
        # in the pane's width rather than cut, a few rows at most.
        drawn = ["".join(text for _style, text in line) for line in view._detail_lines(view.current(), 60)]
        assert "**" not in "\n".join(drawn) and "Worktree:" in "\n".join(drawn)
        assert all(text_layout.cells(line) <= 60 for line in drawn)
        assert any(msgs.AGENTS_LATEST_MORE.words(lines="").split()[0] in line for line in drawn)
        session = next(value for label, value, _md in view.current().detail
                       if label == msgs.AGENTS_FIELD_SESSION.words())
        assert session.endswith(worker.session_file.name)

    _repl(monkeypatch, tmp_path, script, child)
