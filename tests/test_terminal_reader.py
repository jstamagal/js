"""Terminal sessions drain output between tool calls, and their program goes
when the session does, however it goes."""

import os
import re
import shlex
import subprocess
import sys
import time

import pytest

from js.toolkit import terminal
from js.toolkit.core import ToolContext


def _command(script):
    return f"{shlex.quote(sys.executable)} -c {shlex.quote(script)}"


def _alive(pid):
    try:
        os.kill(pid, 0)
        # A process going away between the kill and the read: /proc answers
        # ESRCH or has no entry, and either way it is not alive.
        with open(f"/proc/{pid}/stat") as stat:
            return stat.read().rsplit(")", 1)[1].split()[0] != "Z"
    except (ProcessLookupError, FileNotFoundError):
        return False


def _gone(pid, within=5.0):
    deadline = time.monotonic() + within
    while _alive(pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    return not _alive(pid)


# A program with a child in a process group of its own, one in a session of its
# own, and a daemon: their pids are in the file "pids".
_FAMILY = ("(timeout 60 sleep 60 & echo $! >> pids); setsid sleep 60 & echo $! >> pids; "
           "setsid -f sh -c 'echo $$ >> pids; exec sleep 60'; echo $$ >> pids; echo READY; sleep 60")


def _family(tmp_path):
    pids = [int(pid) for pid in (tmp_path / "pids").read_text().split()]
    assert len(pids) == 4
    return pids


def test_exit_keeps_the_final_screen_and_says_how_it_ended(tmp_path):
    context = ToolContext(cwd=tmp_path)
    command = _command("import os,time; os.write(1,b'OK \\xe2\\x82'); time.sleep(.05); os.write(1,b'\\xac DONE')")
    try:
        result = terminal.ptyd("start", command=command, until={"exit": True}, context=context)
        assert "OK € DONE" in result
        assert re.search(r"\bexit\w*\W+0\b", result)
    finally:
        terminal.close_terminal_sessions(context)


def test_flood_finishes_between_tool_calls(tmp_path):
    context = ToolContext(cwd=tmp_path)
    marker = tmp_path / "finished"
    command = _command(
        "import os,pathlib,time; time.sleep(.1); "
        "os.write(1,b'line of terminal output\\n'*20000); "
        f"pathlib.Path({str(marker)!r}).write_text('done'); time.sleep(30)"
    )
    try:
        terminal.ptyd("start", command=command, timeout_ms=0, context=context)
        # No call is in flight while it runs: only the engine drains the
        # pty, and without it the flood blocks and never finishes.
        deadline = time.monotonic() + 15
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(.05)
        assert marker.read_text() == "done"
        assert "line of terminal output" in terminal.ptyd("view", context=context)
    finally:
        terminal.close_terminal_sessions(context)


@pytest.mark.parametrize("action", ["stop", "replace", "close", "jail_refusal"])
def test_the_program_and_engine_stop_with_the_session(tmp_path, action):
    context = ToolContext(cwd=tmp_path)
    try:
        terminal.ptyd("start", command=_FAMILY, until={"regex": "^READY"}, context=context)
        state = context.terminal_sessions["main"]
        engine, programs = state.process, _family(tmp_path)
        assert all(map(_alive, programs))
        if action == "stop":
            assert not terminal.ptyd("stop", context=context).startswith("ERROR")
        elif action == "replace":
            terminal.ptyd("start", command="echo replacement; sleep 5", timeout_ms=0, context=context)
        elif action == "close":
            terminal.close_terminal_sessions(context)
        else:
            state.jail = ("different",)
            assert terminal.ptyd("view", context=context).startswith("ERROR:")
        assert engine.poll() is not None
        assert not [pid for pid in programs if _alive(pid)]
    finally:
        terminal.close_terminal_sessions(context)


def test_the_program_stops_when_js_dies(tmp_path):
    """js killed outright, a call waiting on the program, closes the engine's
    stdin; the engine takes all that runs below it along."""
    script = f"""
import os, threading
from pathlib import Path
from js.toolkit.core import ToolContext
from js.toolkit import terminal
context = ToolContext(cwd=Path({str(tmp_path)!r}))
terminal.ptyd("start", command={_FAMILY!r}, until={{"regex": "^READY"}}, context=context)
threading.Timer(0.5, os.kill, (os.getpid(), 9)).start()
terminal.ptyd("do", until={{"text": "never shown"}}, timeout_ms=60000, context=context)
"""
    done = subprocess.run([sys.executable, "-c", script], timeout=60)
    assert done.returncode == -9
    assert not [pid for pid in _family(tmp_path) if not _gone(pid)]


def test_a_dead_engine_ends_the_session_with_an_error(tmp_path):
    context = ToolContext(cwd=tmp_path)
    try:
        terminal.ptyd("start", command="sleep 60", timeout_ms=0, context=context)
        state = context.terminal_sessions["main"]
        state.process.kill()
        state.process.wait()
        result = terminal.ptyd("view", context=context)
        assert result.startswith("ERROR") and "main" in result
        assert "main" not in context.terminal_sessions
        assert _gone(state.pid)
    finally:
        terminal.close_terminal_sessions(context)
