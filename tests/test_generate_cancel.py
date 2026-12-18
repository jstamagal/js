"""^C while a turn waits on a generate call: the call's HTTP request is
aborted so the turn ends at once, and presses that find a turn still
cancelling count toward exit as at an idle prompt. Quitting while the turn
waits on a call nothing can interrupt stops the turn waiting."""
from __future__ import annotations

import asyncio
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from prompt_toolkit.application import create_app_session
from prompt_toolkit.history import InMemoryHistory
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from js import repl, runtime, screen, supervisor, tool_calls, tool_errors, turn_dispatch
from js.toolkit import generate as generate_tool
from js.toolkit.core import Tool, ToolContext
from js.toolkit.registry import _registry_from_tools


@pytest.fixture
def video_endpoint():
    """A video endpoint that takes job `job-7` and never answers its poll.
    Yields its port and the event set once the poll is waiting."""
    polled, release = threading.Event(), threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            body = json.dumps({"request_id": "job-7"}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            polled.set()
            release.wait(30)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield server.server_address[1], polled
    finally:
        release.set()
        server.shutdown()
        server.server_close()


def test_cancelling_the_turn_aborts_the_generate_request_and_keeps_the_job_id(video_endpoint, tmp_path):
    port, polled = video_endpoint
    context = ToolContext(cwd=tmp_path)
    registry = _registry_from_tools(generate_tool.tools())
    progress = turn_dispatch.DispatchProgress()
    args = {"operation": "t2v", "prompt": "owl", "url": f"http://grok-imagine-video@127.0.0.1:{port}/v1"}

    async def drive():
        task = asyncio.create_task(turn_dispatch.dispatch_batch(
            [tool_calls.PendingToolCall("1", "generate", [json.dumps(args)])],
            runtime.Telemetry(debug_log=None), 0, False, tool_errors.ToolErrorTracker(),
            registry, context, asyncio.get_running_loop(), progress,
        ))
        assert await asyncio.to_thread(polled.wait, 10), "the call never polled its job"
        started = time.monotonic()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return time.monotonic() - started

    assert asyncio.run(drive()) < 2
    [(_call, _args, result)] = progress.records.values()
    assert "job-7" in str(result)
    assert generate_tool.interrupt_inflight(context) == 0


def _presses_to_exit(*, stuck_turn: bool, presses: int = 6) -> int | None:
    """Press ^C on the real screen, its interrupt key wired to the REPL's
    handler over a supervisor. With ``stuck_turn`` a turn runs whose cancel
    waits on a tool that does not return; the first press cancels it, and
    the count starts after that press. Returns the presses after which the
    screen quit, None when it did not."""
    exits: list[int] = []

    async def main():
        sup = supervisor.Supervisor(asyncio.get_running_loop())
        release = asyncio.Event()

        async def turn():
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                await release.wait()
                raise

        job = sup.spawn(turn(), kind="turn") if stuck_turn else None
        await asyncio.sleep(0)
        count = {"presses": 0}
        with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
            app, _ = screen.build_app(
                prompt="> ", history=InMemoryHistory(), completer=None, on_line=lambda line: None,
                on_interrupt=lambda: repl._interrupt_turn_and_queue(sup, lambda: 0),
                on_eof=lambda: exits.append(count["presses"]), turn_active=sup.turn_active,
            )
            task = asyncio.create_task(app.run_async())
            try:
                if stuck_turn:
                    await asyncio.sleep(0.1)
                    pipe.send_text("\x03")
                    await asyncio.sleep(0.1)
                    assert job.task.cancelling() and not job.task.done()
                for _ in range(presses):
                    if exits:
                        break
                    await asyncio.sleep(0.1)
                    count["presses"] += 1
                    pipe.send_text("\x03")
                await asyncio.sleep(0.1)
            finally:
                app.exit()
                await task
                release.set()
                if job is not None:
                    await asyncio.gather(job.task, return_exceptions=True)

    asyncio.run(main())
    return exits[0] if exits else None


def test_repeated_interrupts_while_a_turn_is_still_cancelling_reach_exit_as_when_idle(monkeypatch):
    said: list = []
    monkeypatch.setattr(repl.msgs, "say", lambda message, **fields: said.append((message, fields)))
    monkeypatch.setattr(runtime.T.STOCK_CONTEXT.turn_status, "tool", "generate")

    idle = _presses_to_exit(stuck_turn=False)
    assert idle is not None and said == []

    pending = _presses_to_exit(stuck_turn=True)
    assert pending == idle
    messages = [message for message, _fields in said]
    assert messages.count(repl.msgs.CANCELLING) == 1
    assert said[0] == (repl.msgs.CANCELLING, {"jobs": repl.msgs.plural(1, "turn")})
    assert messages.count(repl.msgs.CANCEL_WAITING_ON_TOOL) == 1
    assert dict(said)[repl.msgs.CANCEL_WAITING_ON_TOOL] == {"tool": "generate"}


def test_quitting_stops_a_cancelled_turn_waiting_on_a_call_nothing_interrupts(tmp_path, monkeypatch):
    monkeypatch.setattr(turn_dispatch, "_ABANDON", threading.Event())
    monkeypatch.setattr(turn_dispatch, "_STRANDED", [])
    started, release = threading.Event(), threading.Event()

    def stuck(context=None) -> str:
        started.set()
        release.wait(30)
        return "late"

    registry = _registry_from_tools((Tool("stuck", "Blocks.", stuck, {}),))

    async def drive():
        task = asyncio.create_task(turn_dispatch.dispatch_batch(
            [tool_calls.PendingToolCall("1", "stuck", ["{}"])],
            runtime.Telemetry(debug_log=None), 0, False, tool_errors.ToolErrorTracker(),
            registry, ToolContext(cwd=tmp_path), asyncio.get_running_loop(),
        ))
        assert await asyncio.to_thread(started.wait, 10)
        task.cancel()
        await asyncio.sleep(0.3)
        assert not task.done(), "a cancelled turn waits for its call to return"
        assert turn_dispatch.abandon_stuck_calls() and not turn_dispatch.abandon_stuck_calls()
        begun = time.monotonic()
        with pytest.raises(asyncio.CancelledError):
            await task
        return time.monotonic() - begun

    assert asyncio.run(drive()) < 1
    assert turn_dispatch.stranded_calls() == 1
    release.set()
    deadline = time.monotonic() + 5
    while turn_dispatch.stranded_calls() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert turn_dispatch.stranded_calls() == 0
