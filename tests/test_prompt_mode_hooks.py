"""`js -p` runs the `on` handlers of its jsrc files whose command stands alone,
on the events and in the order the REPL raises them; a handler whose command
needs the REPL is reported on stderr when it is registered and never runs."""

from __future__ import annotations

import json
import os
import signal
import threading
import time
from pathlib import Path

import pytest
from turn_driver import js, script

from js import messages as msgs, runtime, usage
from js.toolkit import ToolContext


@pytest.fixture
def project(tmp_path, monkeypatch) -> Path:
    """A project directory to run js in, its home elsewhere."""
    root = tmp_path / "project"
    (root / ".js").mkdir(parents=True)
    (root / ".git").mkdir()
    monkeypatch.chdir(root)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("SHELL", "/bin/sh")
    monkeypatch.setattr(runtime.T, "STOCK_CONTEXT", ToolContext(cwd=root))
    return root


def _jsrc(project: Path, *lines: str) -> None:
    (project / ".js" / "jsrc").write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")


def test_a_turn_end_handler_runs(project, tmp_path, monkeypatch, capsys):
    marker = tmp_path / "turn-ended"
    _jsrc(project, f"on turn_end exec touch {marker}")
    script(tmp_path, monkeypatch, [])

    assert js(monkeypatch, "-n", "-p", "hi") == 0

    assert marker.exists()
    assert capsys.readouterr().out == "done\n"


def test_a_tool_call_handler_reads_the_call(project, tmp_path, monkeypatch):
    seen = tmp_path / "call.json"
    _jsrc(project, f"on tool_call exec cat > {seen}")
    script(tmp_path, monkeypatch, [[("c1", "read", '{"path": "notes.txt"}')]])

    assert js(monkeypatch, "-n", "-p", "hi") == 0

    call = json.loads(seen.read_text(encoding="utf-8"))
    assert (call["event"], call["id"], call["name"]) == ("tool_call", "c1", "read")


def test_a_tool_result_handler_reads_the_diff_of_an_edit(project, tmp_path, monkeypatch):
    seen = tmp_path / "result.json"
    (project / "f").write_text("a\nb\n")
    _jsrc(project, f"on tool_result exec cat > {seen}")
    edit = {"path": "f", "edits": [{"oldText": "b", "newText": "B"}]}
    turn = script(tmp_path, monkeypatch, [[("c1", "edit", json.dumps(edit))]])

    assert js(monkeypatch, "-n", "--tools", "edit", "-p", "hi") == 0

    assert "-b\n+B\n" in json.loads(seen.read_text(encoding="utf-8"))["result"]
    assert "+B" not in turn.received_results()[0]["c1"]


def test_a_tool_call_handler_refuses_the_call(project, tmp_path, monkeypatch):
    _jsrc(project, "on tool_call exec sh -c 'echo not here >&2; exit 2'")
    # A tool the stock agent has: its tool policy refuses any other before a handler runs.
    turn = script(tmp_path, monkeypatch, [[("c1", "shell", '{"command": "cat notes.txt"}')]])

    assert js(monkeypatch, "-n", "-p", "hi") == 0

    [results] = turn.received_results()
    assert results["c1"].startswith("ERROR: not here")


def test_handlers_fire_on_the_events_the_repl_raises_in_its_order(project, tmp_path, monkeypatch):
    log = tmp_path / "events"
    names = ("session_end", "turn_end", "input", "turn_start", "session_start")
    _jsrc(project, *(f'on {name} exec echo "$JS_EVENT" >> {log}' for name in names))
    script(tmp_path, monkeypatch, [])

    assert js(monkeypatch, "-n", "-p", "hi") == 0

    assert log.read_text(encoding="utf-8").split() == [
        "session_start", "input", "turn_start", "turn_end", "session_end"]


def test_a_handler_that_needs_the_repl_is_reported_once_and_not_run(project, tmp_path, monkeypatch, capsys):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    # `prompt` fires before each model call: twice in this turn.
    _jsrc(project, f"on prompt cd {elsewhere}")
    script(tmp_path, monkeypatch, [[("c1", "read", '{"path": "notes.txt"}')]])

    assert js(monkeypatch, "-n", "-p", "hi") == 0

    captured = capsys.readouterr()
    assert Path.cwd() == project
    assert captured.out == "done\n"
    assert captured.err.count(msgs.ON_HANDLER_NEEDS_REPL.text(event="prompt", command="cd")) == 1


def test_stats_outside_the_repl_prints_the_chats_cost_alone(project, tmp_path, monkeypatch, capsys):
    _jsrc(project, "on session_end stats")
    script(tmp_path, monkeypatch, [])
    usage.forget(Path(os.devnull))  # a new process has charged nothing

    assert js(monkeypatch, "-n", "-p", "hi") == 0

    captured = capsys.readouterr()
    assert captured.out == "done\n"
    assert msgs.COST_TOTAL.text(calls=msgs.plural(1, "call"), cost=msgs.COST_UNPRICED.text()) in captured.err
    # The run's box and the messages in context are the REPL's.
    assert msgs.SUMMARY_NOT_SAVED.text() not in captured.err
    assert msgs.TURNS_COUNT.text(messages="").strip() not in captured.err


@pytest.mark.parametrize("flags", [(), ("--json",), ("--json-stream",)])
def test_a_broken_handler_says_so_on_stderr_and_the_run_goes_on(project, tmp_path, monkeypatch, capsys, flags):
    _jsrc(project, "on turn_end exec sh -c 'echo partial; echo broken >&2; exit 3'",
          "on session_end name")
    script(tmp_path, monkeypatch, [])

    assert js(monkeypatch, *flags, "-n", "-p", "hi") == 0

    captured = capsys.readouterr()
    # What a handler's command prints is not the answer.
    said = msgs.SESSION_NOT_SAVED_TITLE.text()
    assert "broken" in captured.err and said in captured.err
    assert said not in captured.out
    if not flags:
        assert captured.out == "done\n"
    else:
        records = [json.loads(line) for line in captured.out.splitlines()]
        assert records[-1]["answer"] == "done"


@pytest.mark.parametrize("event, code", [("session_start", 130), ("input", 130), ("turn_end", 130), ("session_end", 0)])
def test_one_interrupt_ends_a_handlers_command_and_the_run(project, tmp_path, monkeypatch, event, code):
    began = tmp_path / "began"
    _jsrc(project, f"on {event} exec touch {began}; sleep 60")
    script(tmp_path, monkeypatch, [])

    def interrupt() -> None:
        while not began.exists() and not over.is_set():
            time.sleep(0.01)
        if not over.is_set():
            os.kill(os.getpid(), signal.SIGINT)

    over = threading.Event()
    presses = threading.Thread(target=interrupt)
    presses.start()
    start = time.monotonic()
    try:
        assert js(monkeypatch, "-n", "-p", "hi") == code
    finally:
        over.set()
        presses.join()
    assert time.monotonic() - start < 30
