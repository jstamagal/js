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

pytestmark = pytest.mark.usefixtures("either_engine")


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


def test_exit_keeps_the_final_screen_and_says_how_it_ended(tmp_path):
    context = ToolContext(cwd=tmp_path)
    command = _command("import os,time; os.write(1,b'OK \\xe2\\x82'); time.sleep(.05); os.write(1,b'\\xac DONE')")
    try:
        result = terminal.terminal_session("start", command=command, until="exit", context=context)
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
        terminal.terminal_session("start", command=command, wait_ms=0, context=context)
        # No call is in flight while it runs: only the engine drains the
        # pty, and without it the flood blocks and never finishes.
        deadline = time.monotonic() + 15
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(.05)
        assert marker.read_text() == "done"
        assert "line of terminal output" in terminal.terminal_session("look", context=context)
    finally:
        terminal.close_terminal_sessions(context)


@pytest.mark.parametrize("action", ["stop", "replace", "close", "jail_refusal"])
def test_the_program_and_engine_stop_with_the_session(tmp_path, action):
    context = ToolContext(cwd=tmp_path)
    try:
        terminal.terminal_session("start", command="sleep 60", wait_ms=0, context=context)
        state = context.terminal_sessions["main"]
        engine, program = state.process, state.pid
        assert _alive(program)
        if action == "stop":
            assert not terminal.terminal_session("stop", context=context).startswith("ERROR")
        elif action == "replace":
            terminal.terminal_session("start", command="echo replacement; sleep 5", context=context)
        elif action == "close":
            terminal.close_terminal_sessions(context)
        else:
            state.jail = ("different",)
            assert terminal.terminal_session("look", context=context).startswith("ERROR:")
        assert engine.poll() is not None
        assert _gone(program)
    finally:
        terminal.close_terminal_sessions(context)


def test_the_program_stops_when_js_dies(tmp_path):
    """js killed outright closes the engine's stdin; the engine stops the
    program on its way out."""
    script = f"""
import os, sys
from pathlib import Path
from js.toolkit.core import ToolContext
from js.toolkit import terminal
context = ToolContext(cwd=Path({str(tmp_path)!r}))
terminal.terminal_session("start", command="sleep 60", wait_ms=0, context=context)
print(context.terminal_sessions["main"].pid, flush=True)
os.kill(os.getpid(), 9)
"""
    done = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=60)
    program = int(done.stdout.split()[0])
    assert _gone(program)


def test_a_dead_engine_ends_the_session_with_an_error(tmp_path):
    context = ToolContext(cwd=tmp_path)
    try:
        terminal.terminal_session("start", command="sleep 60", wait_ms=0, context=context)
        state = context.terminal_sessions["main"]
        state.process.kill()
        state.process.wait()
        result = terminal.terminal_session("look", context=context)
        assert result.startswith("ERROR") and "main" in result
        assert "main" not in context.terminal_sessions
        assert _gone(state.pid)
    finally:
        terminal.close_terminal_sessions(context)
