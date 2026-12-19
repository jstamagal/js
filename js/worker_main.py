"""A subagent's worker process: started by the REPL's hub (`js.worker_hub`)
as ``python -I -m js.worker_main``, its payload on stdin.

It takes the payload up (`js.child_run.rebuild`: home, --isolate, the
invocation, live settings, endpoint variables), decodes the Config it runs on
(`js.config_wire`), enters its parent's jail, connects to the hub's socket
and says hello with its token, then runs its mode (`MODES`, by the payload's
``mode``) as a task: a ``cancel`` from the hub cancels it, and a hub that goes
away cancels it too. What the mode returns goes back as one ``result``
request, held until the hub acks it with its reply.

Exit codes: 0 when the result was taken or the run was cancelled; 2 when the
payload could not be taken up and no hub heard why; 3 when the hub refused it
or went away."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import sys
import traceback
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import child_run, cli_options, config, config_wire, fset, jail, worker_wire as wire
from .toolkit import task_jobs

# How long the hub has to welcome a hello.
WELCOME_TIMEOUT_S = 30.0


@dataclass
class WorkerRun:
    """What a mode runs on: the payload, its bootstrap, the Config, and the
    channel to the hub with what its welcome said (its window's columns and
    whether it is shown)."""

    data: dict[str, Any]
    child: child_run.Child
    cfg: config.Config
    channel: wire.Channel
    welcome: dict[str, Any] = field(default_factory=dict)


# A mode runs the worker's job and returns its result text or failure.
Mode = Callable[[WorkerRun], Awaitable["str | task_jobs.WorkerFailure"]]
# The modes a payload may name: `task`, `turn` and `compact` are added by
# the steps that run them in a worker.
MODES: dict[str, Mode] = {}


def main(data: dict[str, Any] | None = None) -> int:
    """Run the worker of ``data``, by default the payload read from stdin;
    its exit code."""
    if data is None:
        data = json.load(sys.stdin)
    return asyncio.run(run(data))


def _say(text: str) -> None:
    # Its stdout and stderr are its worker.log.
    print(f"worker {os.getpid()}: {text}", file=sys.stderr, flush=True)


async def run(data: dict[str, Any]) -> int:
    """Take ``data`` up, attach to its hub and run its mode."""
    try:
        child = child_run.rebuild(data, mode="worker")
        cfg = config_wire.decode(data["cfg"])
        fset.bind_settings(cfg.settings)
        child.enter_jail(Path.cwd(), cfg)
    except (KeyError, TypeError, ValueError, OSError, jail.JailError) as exc:
        traceback.print_exc()
        return await _tell_failure(data, f"ERROR the worker process could not start: {type(exc).__name__}: {exc}")
    attached = await _attach(data)
    if attached is None:
        return 3
    channel, welcome = attached
    with cli_options.invocation(child.options):
        return await _run_mode(WorkerRun(data, child, cfg, channel, welcome))


async def _attach(data: dict[str, Any]) -> tuple[wire.Channel, dict[str, Any]] | None:
    """A channel to the hub that has welcomed this worker, and the welcome;
    None, said in the log, when it cannot connect or is refused."""
    hub = data.get("hub") or {}
    try:
        reader, writer = await asyncio.open_unix_connection(hub["socket"])
    except (KeyError, OSError) as exc:
        _say(f"cannot reach the hub: {type(exc).__name__}: {exc}")
        return None
    framer = wire.Framer()
    try:
        writer.write(wire.encode({"t": "hello", "token": hub.get("token"), "pid": os.getpid(),
                                  "proto": wire.PROTO, "last_acked_seq": 0}))
        await writer.drain()
        welcome = await asyncio.wait_for(wire.receive(reader, framer), WELCOME_TIMEOUT_S)
    except (TimeoutError, OSError) as exc:
        welcome = {"t": "refused", "why": f"{type(exc).__name__}: {exc}"}
    if welcome is None or welcome["t"] != "welcome":
        _say(f"the hub refused this worker: {(welcome or {}).get('why', 'it closed the connection')}")
        writer.close()
        return None
    channel = wire.Channel(reader, writer, framer=framer,
                           on_refused=lambda line: _say(f"dropped a line from the hub: {line.why} ({line.size} bytes)"))
    return channel, {key: value for key, value in welcome.items() if key != "t"}


async def _tell_failure(data: dict[str, Any], failure: str) -> int:
    """Send the hub a failure in place of a result, when the worker could
    not start its mode; 2 when no hub took it."""
    attached = await _attach(data)
    if attached is None:
        return 2
    channel, _ = attached
    serving = asyncio.create_task(channel.serve())
    try:
        await channel.request("result", failure=failure)
    except wire.WireError as exc:
        _say(f"the hub did not take the result: {exc}")
        return 2
    finally:
        await channel.close()
        serving.cancel()
    return 0


async def _run_mode(worker: WorkerRun) -> int:
    channel = worker.channel
    mode = MODES.get(str(worker.data.get("mode")))
    job = asyncio.create_task(_job(worker, mode))

    async def cancel(_message: dict[str, Any]) -> None:
        _say("cancelled by the hub")
        job.cancel()

    channel.handlers["cancel"] = cancel
    serving = asyncio.create_task(channel.serve())
    try:
        await asyncio.wait({job, serving}, return_when=asyncio.FIRST_COMPLETED)
        if not job.done():
            _say("the hub went away: cancelling")
            job.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await job
            return 3
        if job.cancelled():
            return 0
        try:
            await channel.request("result", **job.result())
        except wire.WireError as exc:
            _say(f"the hub did not take the result: {exc}")
            return 3
        return 0
    finally:
        await channel.close()
        serving.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await serving


async def _job(worker: WorkerRun, mode: Mode | None) -> dict[str, Any]:
    """The fields of the result of ``mode`` on ``worker``: its text, or the
    failure it returned or raised."""
    if mode is None:
        known = ", ".join(sorted(MODES)) or "none yet"
        return {"failure": f"ERROR the worker process has no mode {worker.data.get('mode')!r} (it has: {known})"}
    try:
        result = await mode(worker)
    except Exception as exc:  # noqa: BLE001 - the parent gets the error as its result
        traceback.print_exc()
        return {"failure": f"ERROR {type(exc).__name__}: {exc}"}
    if isinstance(result, task_jobs.WorkerFailure):
        return {"failure": result.text}
    return {"text": result}


if __name__ == "__main__":
    sys.exit(main())
