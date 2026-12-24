"""The js that a command typed in the REPL, or a window's suite, runs in
(`repl_child`): how it is started, read and stopped."""
from __future__ import annotations

import asyncio
import codecs
import contextlib
import os
import signal
import sys
from collections.abc import Callable
from pathlib import Path

from . import jail, text_layout
from .capped_process import descendants


def environment() -> dict[str, str]:
    """This process's environment for such a js: without the chat it is in and
    its mode, and with the width of the window."""
    env = {**os.environ, "COLUMNS": str(text_layout.terminal_width())}
    env.pop("JS_SESSION", None)
    env.pop("JS_MODE", None)
    return env


async def run(module: str, *argv: str, cwd: Path, env: dict[str, str], write: Callable[[str], object],
              stdin: bytes) -> int:
    """Run ``python -m module argv`` on ``stdin``, each piece of its output
    handed to ``write``; its exit status. Its stdin stays open as long as this
    process runs. Cancelled, it and all it started are stopped first."""
    launch = asyncio.create_task(asyncio.create_subprocess_exec(
        sys.executable, "-I", "-u", "-m", module, *argv, cwd=cwd, env=env, start_new_session=True,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
    ))
    try:
        process = await asyncio.shield(launch)
    except asyncio.CancelledError:
        process = await launch
        await _stop(process, asyncio.create_task(_output(process, write)))
        raise

    output = asyncio.create_task(_output(process, write))
    try:
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            process.stdin.write(stdin)
            await process.stdin.drain()
        await asyncio.shield(output)
        process.stdin.close()
        return await process.wait()
    except asyncio.CancelledError:
        await _stop(process, output)
        raise


async def _output(process: asyncio.subprocess.Process, write: Callable[[str], object]) -> None:
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    while chunk := await process.stdout.read(16384):
        write(decoder.decode(chunk))
    write(decoder.decode(b"", final=True))


async def _stop(process: asyncio.subprocess.Process, output: asyncio.Task) -> None:
    children = {pid for pid, _ in descendants(process.pid)}
    with contextlib.suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGINT)
    try:
        await asyncio.wait_for(asyncio.shield(output), timeout=1)
        await asyncio.wait_for(process.wait(), timeout=1)
    except TimeoutError:
        pass
    finally:
        children.update(pid for pid, _ in descendants(process.pid))
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        for pid in children:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
        await output
        process.stdin.close()
        if await process.wait() == -signal.SIGKILL:
            with contextlib.suppress(OSError):
                await asyncio.to_thread(jail.clear_stale_private_dirs, owner_pid=process.pid)
