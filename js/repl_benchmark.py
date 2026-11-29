"""Run the ordinary benchmark CLI with its output in a REPL window.

The benchmark CLI changes cwd and stock context during a suite. A child
process gives a suite those globals without sharing them with the REPL.
"""
from __future__ import annotations

import asyncio
import codecs
import contextlib
import os
import signal
import sys
from pathlib import Path

from . import cli_options, command_line, jail, settings
from .capped_process import descendants
from .config import InvocationSources
from .screen_scrollback import Scrollback


def _argv(agent: str, sources: InvocationSources, options: cli_options.RunOptions, live: dict) -> list[str]:
    active_jail = jail.active()
    fresh = settings.knob(live, "BENCH_FRESH_DIR")
    return command_line.argv(
        ("--bench", agent),
        ("-C", active_jail.root if active_jail is not None else None),
        ("--extra", (*sources.extras, f"BENCH_FRESH_DIR={fresh}")),
        ("--preset", sources.presets),
        ("--no-local-config", sources.ignore_local_config),
        ("--no-global-config", sources.ignore_global_config),
        *command_line.isolate_argv(),
    ) + command_line.options_argv(options)


async def run(agent: str, sources: InvocationSources, options: cli_options.RunOptions,
              live: dict, cwd: Path, scrollback: Scrollback) -> int:
    argv = _argv(agent, sources, options, live)
    launch = asyncio.create_task(asyncio.create_subprocess_exec(
        sys.executable, "-u", "-m", "js", *argv, cwd=cwd, start_new_session=True,
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
    ))
    try:
        process = await asyncio.shield(launch)
    except asyncio.CancelledError:
        process = await launch
        await _stop(process, asyncio.create_task(_output(process, scrollback)))
        raise

    output = asyncio.create_task(_output(process, scrollback))
    try:
        await asyncio.shield(output)
        return await process.wait()
    except asyncio.CancelledError:
        await _stop(process, output)
        raise


async def _output(process: asyncio.subprocess.Process, scrollback: Scrollback) -> None:
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    while chunk := await process.stdout.read(16384):
        scrollback.append(decoder.decode(chunk))
    scrollback.append(decoder.decode(b"", final=True))
    scrollback.flush()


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
        await process.wait()
