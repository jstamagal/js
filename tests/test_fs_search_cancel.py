"""Search subprocesses stop at the runtime's turn-cancellation boundary."""
from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from js import runtime, tool_calls, tool_errors, turn_dispatch
from js.toolkit import file_search
from js.toolkit.core import Tool, ToolContext
from js.toolkit.registry import _registry_from_tools


def _saying(ready: Path, pid: str) -> str:
    """Python that writes ``pid`` to ``ready``, which is there only once it
    holds the whole number: a kill can land between creating and writing it."""
    return (f"pathlib.Path({f'{ready}.part'!r}).write_text(str({pid})); "
            f"os.replace({f'{ready}.part'!r}, {str(ready)!r})")


@pytest.mark.parametrize("cancel_first", [False, True], ids=["running", "about to start"])
def test_dispatch_cancellation_stops_fs_search(monkeypatch, tmp_path, cancel_first):
    ready = tmp_path / "ready"
    looking = threading.Event()
    binary = tmp_path / "fake-rg"
    binary.write_text(
        f"#!{sys.executable}\n"
        "import os, pathlib, time\n"
        f"{_saying(ready, 'os.getpid()')}\n"
        "time.sleep(60)\n"
    )
    binary.chmod(0o755)

    def resolve(_name):
        looking.set()
        if cancel_first:
            # The cancel arrives here, before there is a process to stop.
            time.sleep(0.2)
        return str(binary)

    monkeypatch.setattr(file_search, "resolve_binary", resolve)
    monkeypatch.setattr(file_search, "_RG_TIMEOUT_S", 5)
    context = ToolContext(cwd=tmp_path)
    registry = _registry_from_tools((Tool(
        "fs_search", "search", file_search.fs_search, {"pattern": {"type": "string"}},
    ),))

    async def drive():
        task = asyncio.create_task(turn_dispatch.dispatch_batch(
            [tool_calls.PendingToolCall("1", "fs_search", ['{"pattern":"needle"}'])],
            runtime.Telemetry(), 0, False, tool_errors.ToolErrorTracker(),
            registry, context, asyncio.get_running_loop(),
        ))
        deadline = time.monotonic() + 5
        while not (looking.is_set() if cancel_first else ready.exists()):
            assert time.monotonic() < deadline
            await asyncio.sleep(0.01)
        started = time.monotonic()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert time.monotonic() - started < 2

    asyncio.run(drive())
    if ready.exists():
        with pytest.raises(ProcessLookupError):
            os.kill(int(ready.read_text()), 0)
    assert file_search.interrupt_inflight(context) == 0


def test_search_interrupt_is_scoped_and_reaps_descendants(tmp_path):
    context = ToolContext(cwd=tmp_path)
    other = ToolContext(cwd=tmp_path)
    ready = tmp_path / "ready"
    script = (
        "import os, pathlib, subprocess, sys, time; "
        "child=subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
        f"{_saying(ready, 'child.pid')}; "
        "time.sleep(60)"
    )
    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(
            file_search._rg_stream, [sys.executable, "-c", script], 100, 3, context=context,
        )
        deadline = time.monotonic() + 2
        while not ready.exists():
            assert time.monotonic() < deadline
            time.sleep(0.01)
        assert file_search.interrupt_inflight(other) == 0
        assert not future.done()
        assert file_search.interrupt_inflight(context) == 1
        _lines, code, _stderr, timed_out = future.result(timeout=1)
    assert code == -9
    assert not timed_out
    assert file_search.interrupt_inflight(context) == 0
    # SIGKILL lands asynchronously: the killed descendant is briefly still
    # exiting, then an init-owned zombie until init reaps it, then gone.
    # Either end state means it can no longer compute or hold a pipe open.
    assert _dies(int(ready.read_text()))


def _dies(pid: int, timeout: float = 5.0) -> bool:
    """Whether ``pid`` is gone or a zombie within ``timeout`` seconds."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            stat = Path(f"/proc/{pid}/stat").read_text()
        except (FileNotFoundError, ProcessLookupError):  # ESRCH: it went between open and read
            return True
        if stat.rsplit(")", 1)[1].split()[0] in ("Z", "X"):
            return True
        time.sleep(0.01)
    return False


def test_search_keyboard_interrupt_reaps_child(monkeypatch, tmp_path):
    popen = subprocess.Popen
    spawned = []
    context = ToolContext(cwd=tmp_path)

    class InterruptedOutput:
        def __init__(self, stream):
            self.stream = stream

        def __iter__(self):
            raise KeyboardInterrupt

        def close(self):
            self.stream.close()

    def start(*args, **kwargs):
        proc = popen(*args, **kwargs)
        spawned.append(proc)
        proc.stdout = InterruptedOutput(proc.stdout)
        return proc

    monkeypatch.setattr(file_search.subprocess, "Popen", start)
    try:
        with pytest.raises(KeyboardInterrupt):
            file_search._rg_stream(
                [sys.executable, "-c", "import time; time.sleep(60)"],
                want=100, timeout=3, context=context,
            )
        assert spawned[0].poll() is not None
        assert file_search.interrupt_inflight(context) == 0
    finally:
        if spawned and spawned[0].poll() is None:
            os.killpg(spawned[0].pid, signal.SIGKILL)
            spawned[0].wait()


def test_search_deadline_survives_closed_stdout():
    lines, code, _stderr, timed_out = file_search._rg_stream(
        [sys.executable, "-c", "import os, time; os.close(1); time.sleep(60)"],
        want=100, timeout=0.2,
    )
    assert lines == []
    assert code == -9
    assert timed_out
