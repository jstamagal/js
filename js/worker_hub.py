"""The REPL's end of its subagents' worker processes: one `Hub` per REPL,
a Unix socket every worker it starts connects back to (`js.worker_wire`).

`Hub.spawn` starts a worker (`js.worker_main`, or the ``argv`` a test
gives) in a session of its own, in its context's cwd, its stdout and
stderr appended to its log file (``<worker chat>/worker.log``), and writes
it its payload on stdin, then EOF: the bootstrap (`js.child_run.payload`),
its mode and plan, and the socket's path and a token made for it alone.
The token is never in env or argv, where the worker's tools and `ps` would
see it. A connection whose ``hello`` has no live worker's token, an old or
new protocol, or the token of a worker already attached is refused and
closed.

`HubWorker.stop` ends a worker: ``cancel``, a grace of `KILL_GRACE_S` for
it to end its turn and save its chat, then SIGTERM to its process group,
then SIGKILL to the group and to every process below it, those in sessions
of their own included (`capped_process.descendants`)."""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import itertools
import json
import os
import secrets
import shlex
import signal
import sys
import tempfile
import time
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any

from . import worker_wire as wire
from .capped_process import descendants
from .toolkit import task_jobs

# The longest path a Unix socket can bind on Linux (sun_path less its NUL).
SUN_PATH_MAX = 107
SOCKET_NAME = "hub.sock"
# How long a worker has to end itself after `cancel`, as a task kill gives one.
KILL_GRACE_S = task_jobs.KILL_GRACE_S
# How long after SIGTERM before SIGKILL.
TERM_WAIT_S = 1.0
# How long a connection has to say hello.
HELLO_TIMEOUT_S = 10.0
# The command a worker runs; its payload comes on stdin.
WORKER_ARGV = (sys.executable, "-I", "-m", "js.worker_main")

_fallbacks = itertools.count()


def _fits(path: Path) -> bool:
    return len(os.fsencode(path)) <= SUN_PATH_MAX


def socket_path(directory: Path) -> tuple[Path, bool]:
    """Where a hub for ``directory`` (its room, ``var/boards/<room>``)
    binds, and whether that is in a private directory it makes for it:
    ``hub.sock`` in ``directory``, or, when that path is longer than a
    socket may be, ``js-hub-<pid>.sock`` in $XDG_RUNTIME_DIR, else in a
    directory of its own (`tempfile.mkdtemp`) in the system's temp dir."""
    path = Path(directory) / SOCKET_NAME
    if _fits(path):
        return path, False
    n = next(_fallbacks)
    name = f"js-hub-{os.getpid()}.sock" if n == 0 else f"js-hub-{os.getpid()}-{n}.sock"
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if runtime and Path(runtime).is_dir() and _fits(Path(runtime) / name):
        return Path(runtime) / name, False
    return Path(tempfile.mkdtemp(prefix="js-hub-")) / name, True


class HubWorker:
    """One worker process a `Hub` started: its pid, log and token, its
    channel once it has said hello, and the result it sends."""

    def __init__(self, hub: Hub, process: asyncio.subprocess.Process, token: str, log: Path,
                 welcome: dict[str, Any]) -> None:
        self.hub = hub
        self.process = process
        self.pid = process.pid
        self.token = token
        self.log = log
        self.welcome = welcome
        self.channel: wire.Channel | None = None
        self.attached = asyncio.Event()
        # What its `result` said: {"text": ...} or {"failure": ...}.
        self.result: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        # Its exit code, once it has exited.
        self.exited: asyncio.Task[int] = asyncio.create_task(process.wait())

    def note(self, text: str) -> None:
        """Add a line from the hub to the worker's log."""
        with contextlib.suppress(OSError), self.log.open("a", encoding="utf-8") as out:
            out.write(f"hub: {text}\n")

    def refused(self, line: wire.Refused) -> None:
        self.note(f"dropped a line from the worker: {line.why} ({line.size} bytes)")

    async def send(self, kind: str, **fields: Any) -> bool:
        """Send it a message; False when it is not attached or the send fails."""
        if self.channel is None or self.channel.closed:
            return False
        try:
            await self.channel.send(kind, **fields)
        except wire.WireError:
            return False
        return True

    async def _exits_within(self, seconds: float) -> bool:
        await asyncio.wait({self.exited}, timeout=seconds)
        return self.exited.done()

    async def stop(self) -> int:
        """End it, and return its exit code: told to cancel, it has the hub's
        grace to end; then its process group gets SIGTERM, and after
        `TERM_WAIT_S` the group and every process below it SIGKILL. One
        that has not said hello yet has no turn to end: it is not told, it
        gets SIGTERM at once."""
        if self.exited.done():
            return self.exited.result()
        if await self.send("cancel") and await self._exits_within(self.hub.grace):
            return self.exited.result()
        below = {pid for pid, _ in descendants(self.pid)}
        self.note(f"did not end within {self.hub.grace:g}s of cancel: SIGTERM" if self.attached.is_set()
                  else "stopped before it said hello: SIGTERM")
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(self.pid, signal.SIGTERM)
        if not await self._exits_within(self.hub.term_wait):
            self.note(f"did not end within {self.hub.term_wait:g}s of SIGTERM: SIGKILL")
        below.update(pid for pid, _ in descendants(self.pid))
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(self.pid, signal.SIGKILL)
        for pid in below:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.kill(pid, signal.SIGKILL)
        return await self.exited


# A hub handler gets the worker and its message and returns the fields of
# its reply (a request's) or None.
HubHandler = Callable[[HubWorker, dict[str, Any]], Awaitable[dict[str, Any] | None]]


async def _on_result(worker: HubWorker, message: dict[str, Any]) -> dict[str, Any]:
    # The reply is its ack: the worker holds its result until it has one.
    if not worker.result.done():
        worker.result.set_result({key: value for key, value in message.items() if key not in ("t", "id")})
    return {}


class Hub:
    """The REPL's server for its worker processes, bound at `path`
    (`socket_path(directory)`) once `start` has run."""

    def __init__(self, directory: Path, *, argv: Sequence[str] | None = None,
                 grace: float = KILL_GRACE_S, term_wait: float = TERM_WAIT_S) -> None:
        self.directory = Path(directory)
        self.argv = tuple(argv or WORKER_ARGV)
        self.grace = grace
        self.term_wait = term_wait
        self.path: Path | None = None
        # The directory of its own its socket is in, which it removes; None when it made none.
        self._private: Path | None = None
        # What a worker's messages run, by type: steps after this one add theirs.
        self.handlers: dict[str, HubHandler] = {"result": _on_result}
        self._server: asyncio.base_events.Server | None = None
        self._workers: dict[str, HubWorker] = {}
        self._readers: set[asyncio.Task] = set()

    async def start(self) -> None:
        """Bind the socket (`socket_path`, now `path`), its file readable and
        writable by this user alone."""
        self.path, private = socket_path(self.directory)
        self._private = self.path.parent if private else None
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with contextlib.suppress(FileNotFoundError):
            # A socket a dead hub of this name left behind.
            self.path.unlink()
        self._server = await asyncio.start_unix_server(self._connected, path=str(self.path))
        os.chmod(self.path, 0o600)

    @property
    def workers(self) -> list[HubWorker]:
        """The workers still running."""
        return list(self._workers.values())

    async def spawn(self, payload: dict[str, Any], *, cwd: Path, log: Path, env: dict[str, str] | None = None,
                    welcome: dict[str, Any] | None = None) -> HubWorker:
        """Start a worker in ``cwd`` on ``payload``, its output appended to
        ``log``. ``welcome`` is what its welcome tells it beside the
        protocol (its window's columns and whether it is shown)."""
        if self._server is None:
            raise RuntimeError("the hub has not started")
        token = secrets.token_urlsafe(32)
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("ab") as out:
            out.write(f"== {time.strftime('%Y-%m-%d %H:%M:%S')} {shlex.join(self.argv)} in {cwd}\n".encode())
            out.flush()
            process = await asyncio.create_subprocess_exec(
                *self.argv, cwd=cwd, env=dict(os.environ) if env is None else env, start_new_session=True,
                stdin=asyncio.subprocess.PIPE, stdout=out, stderr=asyncio.subprocess.STDOUT)
        worker = HubWorker(self, process, token, log, welcome or {})
        self._workers[token] = worker
        worker.exited.add_done_callback(lambda _: self._gone(worker))
        data = {**payload, "hub": {"socket": str(self.path), "token": token}}
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            process.stdin.write(json.dumps(data).encode())
            await process.stdin.drain()
        process.stdin.close()
        return worker

    def _gone(self, worker: HubWorker) -> None:
        self._workers.pop(worker.token, None)
        if worker.channel is not None:
            worker.channel.writer.close()

    async def run(self, payload: dict[str, Any], *, cwd: Path, log: Path, env: dict[str, str] | None = None,
                  welcome: dict[str, Any] | None = None) -> str | task_jobs.WorkerFailure:
        """Run a worker to its result: its text, or the WorkerFailure it
        sent or its exit without one. Cancelled, it stops the worker first."""
        spawning = asyncio.ensure_future(self.spawn(payload, cwd=cwd, log=log, env=env, welcome=welcome))
        try:
            worker = await asyncio.shield(spawning)
        except asyncio.CancelledError:
            # Cancelled while it started: it is started, then stopped.
            await (await spawning).stop()
            raise
        try:
            await asyncio.wait({worker.result, worker.exited}, return_when=asyncio.FIRST_COMPLETED)
        except asyncio.CancelledError:
            await asyncio.shield(worker.stop())
            raise
        if not worker.result.done():
            code = worker.exited.result()
            how = f"was killed by signal {-code}" if code < 0 else f"exited with code {code}"
            return task_jobs.WorkerFailure(f"ERROR worker process {worker.pid} {how} before its result; see {log}")
        result = worker.result.result()
        if "failure" in result:
            return task_jobs.WorkerFailure(str(result["failure"]))
        return str(result.get("text", ""))

    async def _connected(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        self._readers.add(task)
        try:
            await self._attach(reader, writer)
        finally:
            self._readers.discard(task)
            writer.close()

    async def _attach(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        framer = wire.Framer()
        try:
            hello = await asyncio.wait_for(wire.receive(reader, framer), HELLO_TIMEOUT_S)
        except (TimeoutError, ConnectionError, OSError):
            hello = None
        worker, why = self._check(hello)
        if worker is None:
            with contextlib.suppress(ConnectionError, OSError, wire.WireError):
                writer.write(wire.encode({"t": "refused", "why": why}))
                await writer.drain()
            return
        handlers = {kind: _bound(handler, worker) for kind, handler in self.handlers.items()}
        channel = wire.Channel(reader, writer, handlers=handlers, on_refused=worker.refused, framer=framer)
        worker.channel = channel
        await channel.send("welcome", proto=wire.PROTO, **worker.welcome)
        worker.attached.set()
        await channel.serve()

    def _check(self, hello: dict[str, Any] | None) -> tuple[HubWorker | None, str]:
        """The worker ``hello`` is from, or None and why it is refused."""
        if hello is None or hello.get("t") != "hello":
            return None, "the first message must be hello"
        proto = hello.get("proto")
        if not isinstance(proto, int) or not wire.PROTO_MIN <= proto <= wire.PROTO:
            return None, f"protocol {proto!r} is not one this hub speaks ({wire.PROTO_MIN}..{wire.PROTO})"
        token = hello.get("token")
        worker = next((worker for known, worker in self._workers.items()
                       if isinstance(token, str) and hmac.compare_digest(known, token)), None)
        if worker is None:
            return None, "unknown token"
        if worker.channel is not None:
            return None, "that worker is attached already"
        return worker, ""

    async def close(self) -> None:
        """Stop every worker, all at once, and take the socket away."""
        await asyncio.gather(*(worker.stop() for worker in self.workers))
        if self._server is not None:
            self._server.close()
            for task in list(self._readers):
                task.cancel()
            await self._server.wait_closed()
            self._server = None
        if self.path is not None:
            with contextlib.suppress(FileNotFoundError):
                self.path.unlink()
        if self._private is not None:
            with contextlib.suppress(OSError):
                self._private.rmdir()
            self._private = None


def _bound(handler: HubHandler, worker: HubWorker) -> wire.Handler:
    async def bound(message: dict[str, Any]) -> dict[str, Any] | None:
        return await handler(worker, message)
    return bound
