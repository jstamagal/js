"""ircII-style windows on the async REPL screen: a subagent launched from the
REPL gets window 2, its output lands there and marks it active, a line typed
there reaches the subagent, and window 1 keeps the main conversation."""

from __future__ import annotations

import asyncio
import gc
import re
import subprocess
import sys
import weakref

import pytest
from prompt_toolkit.application import create_app_session
from prompt_toolkit.history import InMemoryHistory
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from repl_driver import run_async
from task_results import without_digest

from js import board, cli, demo, screen, screen_scrollback
from js.config import from_env
from js.memory import load_replay_messages, user_wrote
from js.toolkit import ToolContext, subagents, task_jobs

SGR = re.compile(r"\x1b\[[0-9;]*m")


def _text(scrollback: screen_scrollback.Scrollback) -> str:
    scrollback.flush()
    return SGR.sub("", scrollback.text)


async def _until(check, timeout: float = 5.0) -> None:
    for _ in range(int(timeout / 0.01)):
        if check():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("timed out")


async def _settle() -> None:
    for _ in range(10):
        await asyncio.sleep(0)


def _worker(tmp_path) -> None:
    agent = tmp_path / ".js" / "etc" / "agents" / "subagents" / "worker"
    agent.mkdir(parents=True)
    (agent / "agent.yaml").write_text("tools: []\n", encoding="utf-8")
    (agent / "01-prompt.md").write_text("WORKER\n", encoding="utf-8")


def test_operator_window_result_outlives_its_launch_context(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    _worker(tmp_path)

    async def turn(cfg, system, messages, telemetry, **kwargs):
        messages.append({"role": "assistant", "content": "window answered"})

    async def script(on_line):
        windows = subagents.window_opener.get().__self__
        parent_context = windows.parent_context
        launch_contexts = []

        def capture_parent():
            context = parent_context()
            launch_contexts.append(weakref.ref(context))
            return context

        windows.parent_context = capture_parent
        assert windows.new("subagents/worker") is None
        await on_line("first prompt")
        main = cli.runtime.T.STOCK_CONTEXT
        await _until(lambda: any(not job.running() for job in task_jobs.jobs(main.task_owner)))
        await _settle()
        [job] = task_jobs.jobs(main.task_owner)
        gc.collect()
        assert launch_contexts and all(ref() is None for ref in launch_contexts)
        task_jobs.completion_notes(main.task_owner)
        result = await subagents.task_async(action="poll", handle=job.id, context=main)
        assert "window answered" in result
        # The task was typed: /rewind goes back over it.
        assert user_wrote(load_replay_messages(job.workers[0].session_file)[0]) == "first prompt"

    monkeypatch.setattr(cli.runtime, "run_turn_async", turn)
    run_async(monkeypatch, from_env(), script)


def test_a_subagent_gets_a_window_that_shows_its_output_and_takes_typed_lines(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("JS_DEFAULT_AGENT", raising=False)
    monkeypatch.delenv("JS_SESSION", raising=False)
    monkeypatch.chdir(tmp_path)
    _worker(tmp_path)
    (tmp_path / ".js" / "etc" / "commands").mkdir()
    (tmp_path / ".js" / "etc" / "commands" / "greet.md").write_text("hello $1", encoding="utf-8")
    child_turns: list[list[str]] = []
    child_sessions = []
    seen: dict = {}

    async def turn(cfg, system, messages, telemetry, **kwargs):
        if cfg.agent_id == "subagents/worker":
            child_sessions.append(cfg.session_file)
            print("child streamed this")
            steer = kwargs.get("steer")
            if not child_turns:
                # The first run stays open until a line typed in its window
                # arrives at a tool boundary.
                steered = None
                while steered is None:
                    await asyncio.sleep(0.01)
                    steered = await steer()
                messages.append(steered)
            child_turns.append([str(m.get("content")) for m in messages if m.get("role") == "user"])
            messages.append({"role": "assistant", "content": f"child reply {len(child_turns)}"})
            return
        print("main says hello")
        context = ToolContext(cwd=tmp_path)
        context.config = cfg
        seen["result"] = await subagents.task_async(tasks=["work"], agent_id="worker", context=context)
        messages.append({"role": "assistant", "content": "main done"})

    async def script(on_line):
        windows = subagents.window_opener.get().__self__
        await on_line("launch a worker")
        await _until(lambda: windows.windows.view(2) is not None and windows.windows.activity() == [2])
        main = windows.windows.view(1).scrollback
        child = windows.windows.view(2)
        await _settle()
        before = _text(main)
        assert "main says hello" in before
        assert "child streamed this" not in before

        windows.windows.switch(2)
        assert windows.windows.activity() == []
        assert windows.windows.scrollback() is child.scrollback
        await _settle()
        assert "child streamed this" in _text(child.scrollback)

        await on_line("/greet child")
        await _until(lambda: "result" in seen)
        assert without_digest(seen["result"]) == "child reply 1"

        await on_line("and again")
        await _until(lambda: len(child_turns) == 2 and not child.owner.busy())

        windows.windows.switch(1)
        assert windows.windows.scrollback() is main
        await _settle()
        assert "child streamed this" not in _text(main)
        assert "hello child" not in _text(main)

    monkeypatch.setattr(cli.runtime, "run_turn_async", turn)
    run_async(monkeypatch, from_env(), script)

    assert child_turns[0] == ["work", "hello child"]
    assert child_turns[1] == ["work", "hello child", "and again"]
    # Both of the window's turns ran on the subagent's own session.
    assert len(set(child_sessions)) == 1
    records = load_replay_messages(child_sessions[0])
    # The line taken in a running turn is marked so; the one that started a turn is not.
    assert [m["content"] for m in records if m.get("steered")] == ["hello child"]
    saved = [m.get("content") for m in records]
    assert "hello child" in saved and "and again" in saved and "child reply 2" in saved


@pytest.mark.parametrize("writer", ["the main agent's message", "another js"])
def test_a_line_typed_after_the_chat_went_on_elsewhere_continues_all_of_it(monkeypatch, tmp_path, writer):
    monkeypatch.chdir(tmp_path)
    _worker(tmp_path)
    turns: list[list[str]] = []
    sessions = []
    looked_at = asyncio.Event()     # a window nobody looks at closes when its subagent ends

    async def turn(cfg, system, messages, telemetry, **kwargs):
        if cfg.agent_id != "subagents/worker":     # the main agent, handed the results
            messages.append({"role": "assistant", "content": "noted"})
            return
        sessions.append(cfg.session_file)
        turns.append([str(m["content"]) for m in messages])
        if len(turns) == 1:
            await looked_at.wait()
        messages.append({"role": "assistant", "content": f"reply {len(turns)}"})

    async def script(on_line):
        windows = subagents.window_opener.get().__self__
        main = windows.parent_context()
        await subagents.task_async(tasks=["work"], agent_id="worker", background=True, context=main)
        [job] = task_jobs.jobs(main.task_owner)
        await _until(lambda: turns)
        windows.windows.switch(2)
        looked_at.set()
        await _until(lambda: not job.running())
        if writer == "another js":
            # It writes to the chat while no turn of ours holds it.
            subprocess.run([sys.executable, "-c",
                            "import sys; from pathlib import Path; from js.memory import append_message as add\n"
                            "add(Path(sys.argv[1]), {'role': 'user', 'content': 'meanwhile'})\n"
                            "add(Path(sys.argv[1]), {'role': 'assistant', 'content': 'reply 2'})", str(sessions[0])],
                           check=True, timeout=60)
            turns.append([])
        else:
            await subagents.task_async(action="send", handle=job.workers[0].handle, message="meanwhile", context=main,
                                       sender=board.MAIN)
            await _until(lambda: len(turns) == 2 and not any(j.running() for j in task_jobs.jobs(main.task_owner)))
        await _settle()
        assert windows.windows.current == 2
        await on_line("and again")
        await _until(lambda: len(turns) == 3 and not windows.windows.view(2).owner.busy())
        # Between its turns it is read from its file, not held.
        assert windows.windows.view(2).owner.chat.resting

    monkeypatch.setattr(cli.runtime, "run_turn_async", turn)
    run_async(monkeypatch, from_env(), script)

    chat = ["work", "reply 1", "meanwhile", "reply 2", "and again"]
    assert turns[2] == chat
    saved = load_replay_messages(sessions[0])
    assert [m["content"] for m in saved] == [*chat, "reply 3"]
    # /rewind goes back over the user's lines, not over what the main agent gave it.
    assert [text for m in saved if (text := user_wrote(m))] == (
        ["and again"] if writer == "the main agent's message" else ["meanwhile", "and again"])


def _drive(keys: list[str], windows: screen.Windows) -> list[str]:
    lines: list[str] = []

    def on_line(line: str) -> None:
        lines.append(line)

    async def main() -> None:
        with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
            app, _scrollback = screen.build_app(
                prompt="> ", history=InMemoryHistory(), completer=None,
                on_line=on_line, on_interrupt=lambda: None, on_eof=lambda: None, windows=windows,
            )
            windows.open()
            task = asyncio.ensure_future(app.run_async())
            for chunk in keys:
                await asyncio.sleep(0.05)
                pipe.send_text(chunk)
            await asyncio.sleep(0.2)
            app.exit()
            await task

    asyncio.run(main())
    return lines


def test_ctrl_w_then_a_digit_shows_that_window():
    windows = screen.Windows()

    _drive(["\x17", "2"], windows)

    assert windows.current == 2


def test_ctrl_w_then_another_key_still_deletes_the_word_before_the_cursor():
    windows = screen.Windows()

    lines = _drive(["hello world", "\x17", "x\r"], windows)

    assert lines == ["hello x"]
    assert windows.current == 1


def test_output_to_a_hidden_window_marks_it_until_it_is_shown():
    windows = screen.Windows()
    windows.set_main(screen_scrollback.Scrollback())
    two, three = windows.open(), windows.open()

    three.scrollback.append("hi\n")
    three.scrollback.flush()
    two.scrollback.append("there\n")
    two.scrollback.flush()

    assert (two.number, three.number) == (2, 3)
    assert windows.activity() == [2, 3]
    windows.switch(3)
    assert windows.activity() == [2]
    windows.switch(1)
    assert windows.activity() == [2]


def test_windows_open_up_to_the_cap_and_a_closed_number_is_reused():
    windows = screen.Windows()
    windows.set_main(screen_scrollback.Scrollback())
    opened = [windows.open() for _ in range(screen.Windows.limit())]

    assert [view.number for view in opened[:-1]] == list(range(2, screen.Windows.limit() + 1))
    assert opened[-1] is None
    assert windows.close(1) is None
    windows.switch(4)
    assert windows.close(4) is opened[2]
    assert windows.current == 1
    assert windows.open().number == 4


def test_prints_in_a_writing_context_land_in_that_window(monkeypatch):
    async def main():
        loop = asyncio.get_running_loop()
        main_sb, other = screen_scrollback.Scrollback(), screen_scrollback.Scrollback()
        app = demo.Unseen(80)
        out = screen._ScreenStdout(screen.Pane(loop, main_sb, app), None)
        out.write("one\n")
        with screen.writing(screen.Pane(loop, other, app)):
            out.write("two\n")
        out.write("three\n")
        await _settle()
        return _text(main_sb), _text(other)

    main_text, other_text = asyncio.run(main())

    assert main_text == "one\nthree\n"
    assert other_text == "two\n"


def test_a_subagent_launched_with_every_window_open_says_so(monkeypatch):
    from js import console, output

    err = []
    monkeypatch.setattr(console.msgs, "say", lambda message, **fields: err.append((message, fields)))
    launch = {"agent": "w", "kind": "task", "index": 1, "total": 1, "model": "m", "provider": "p",
              "route": "p/m", "effort": "", "tools": 0, "session": "", "session_file": ""}

    for window in (None, 0, 4):
        console.ConsoleSink(None).emit(output.event("subagent_start", **launch, window=window))

    holes = [fields["window"] for _message, fields in err]
    assert holes[0] == ""
    assert str(screen.Windows.limit()) in holes[1]
    assert "4" in holes[2]
