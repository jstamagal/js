"""^C while a turn's tool call is blocked: what the call waits on ends, so the
turn does too (`ToolContext.stoppable`)."""
from __future__ import annotations

import asyncio
import copy
import json
import os
import re
import socket
import threading
import time

import pytest
from test_fetch import FakeResponse

from js import runtime, tool_calls, tool_errors, turn_dispatch
from js.toolkit import fetch, outcome, shell
from js.toolkit.core import ToolContext
from js.toolkit.registry import _registry_from_tools


def cancel_when(context: ToolContext, tools, name: str, args: dict, blocked) -> tuple[float, str]:
    """Run one call through a turn's dispatch and cancel it once ``blocked()``;
    the seconds the cancel took and the call's result."""
    progress = turn_dispatch.DispatchProgress()

    async def drive() -> float:
        task = asyncio.create_task(turn_dispatch.dispatch_batch(
            [tool_calls.PendingToolCall("1", name, [json.dumps(args)])], runtime.Telemetry(), 0, False,
            tool_errors.ToolErrorTracker(), _registry_from_tools(tools), context,
            asyncio.get_running_loop(), progress))
        deadline = time.monotonic() + 10
        while not blocked():
            assert not task.done() and time.monotonic() < deadline
            await asyncio.sleep(0.01)
        started = time.monotonic()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return time.monotonic() - started

    took = asyncio.run(drive())
    [(_call, _args, result)] = progress.records.values()
    return took, str(result)


@pytest.fixture
def silent_server():
    """The port of a server that accepts connections and never says a word,
    and the event set once one has come."""
    listener = socket.create_server(("127.0.0.1", 0))
    connected, held = threading.Event(), []

    def accept() -> None:
        try:
            while True:
                held.append(listener.accept()[0])
                held[-1].recv(1)
                connected.set()
        except OSError:
            pass

    threading.Thread(target=accept, daemon=True).start()
    yield listener.getsockname()[1], connected
    listener.shutdown(socket.SHUT_RDWR)
    listener.close()
    for connection in held:
        connection.close()


@pytest.mark.parametrize("scheme", ["http", "https"])
@pytest.mark.parametrize("save", [None, "page.html"])
def test_cancelling_a_turn_ends_a_fetch_from_a_silent_server(tmp_path, monkeypatch, silent_server, scheme, save):
    """https blocks in the TLS handshake, http waits for the answer."""
    port, connected = silent_server
    monkeypatch.setattr(fetch, "resolve_binary", lambda _name: None)
    context = ToolContext(cwd=tmp_path, fetch_timeout_s=30, download_timeout_s=30)

    took, result = cancel_when(context, fetch.tools(), "fetch",
                               {"url": f"{scheme}://127.0.0.1:{port}/", **({"save": save} if save else {})},
                               connected.is_set)

    assert took < 2
    # The cancel, not a fault of the server, which every such error names.
    assert result.startswith("ERROR") and "127.0.0.1" not in result
    assert not [path.name for path in tmp_path.iterdir() if "page.html" in path.name]


def test_cancelling_a_turn_stops_an_aria2_download(tmp_path, monkeypatch):
    started = tmp_path / "started"
    aria2c = tmp_path / "aria2c"
    aria2c.write_text(f"#!/bin/sh\necho $$ > {started}\nexec sleep 30\n")
    aria2c.chmod(0o755)
    monkeypatch.setattr(fetch, "resolve_binary", lambda _name: str(aria2c))
    monkeypatch.setattr(fetch, "urlopen", lambda *_args: FakeResponse(b"", {"Content-Length": "4000000"}))

    took, result = cancel_when(ToolContext(cwd=tmp_path), fetch.tools(), "fetch",
                               {"url": "http://127.0.0.1:9/file", "save": "file"},
                               lambda: started.exists() and started.read_text().strip())

    assert took < 2
    # The cancel, not a fault of the server, which every such error names.
    assert result.startswith("ERROR") and "127.0.0.1" not in result
    with pytest.raises(ProcessLookupError):
        os.kill(int(started.read_text()), 0)


def test_cancelling_a_wait_leaves_the_background_command_running(tmp_path):
    context = ToolContext(cwd=tmp_path)
    started = shell.shell("sleep 1.5; echo finished", timeout=1, context=context)
    assert not started.startswith("ERROR") and outcome.shell_exit(started) is None
    job = list(shell._JOBS.values())[-1]

    took, result = cancel_when(context, shell.tools(), "shell", {"action": "wait", "timeout": 60},
                               lambda: context.stops.waiting_on())

    assert took < 0.4
    assert not result.startswith("ERROR") and outcome.shell_exit(result) is None
    # It names the handle that gets the rest.
    assert re.search(rf"\b{job.id}\b", result)
    finished = shell.shell(action="wait", timeout=30, context=context)
    assert outcome.shell_exit(finished) == (0, "finished\n")


def test_a_wait_begun_after_the_cancel_ends_at_once_until_the_calls_have_returned():
    context, stopped = ToolContext(), []
    context.stops.stop()
    with context.stoppable(lambda: stopped.append("late")):
        assert stopped == ["late"]
    context.stops.rearm()
    with context.stoppable(lambda: stopped.append("next turn")):
        assert stopped == ["late"]


def test_a_copied_context_is_not_stopped_with_the_one_it_was_copied_from():
    context, stopped = ToolContext(), []
    child = copy.copy(context)
    with child.stoppable(lambda: stopped.append("child")):
        context.stops.stop()
    assert stopped == []
