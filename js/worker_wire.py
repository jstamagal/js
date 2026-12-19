"""The wire between the REPL's hub (`js.worker_hub`) and a subagent's worker
process (`js.worker_main`): newline-delimited JSON over one Unix socket.

Every message is one JSON object on one line, ``{"t": type, ...}``. A message
with an ``"id"`` is a request: its peer answers with ``{"t": "reply", "id":
<the same>, ...}``, or ``{"t": "reply", "id": ..., "error": why}`` when the
request failed or its type is one the peer does not know. Each side numbers
its own requests, so a reply always answers a request of the side that gets
it. A message without an id that the peer has no handler for is ignored, so
the protocol grows by adding types and fields (`PROTO`, sent in ``hello``).

A line longer than `LINE_MAX` bytes is refused: `Channel.send` raises
WireError rather than write it, and a reader drops it whole, never buffering
more than the cap, and goes on at the next line."""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

# The protocol this js speaks, and the oldest one it still takes.
PROTO = 1
PROTO_MIN = 1
# The longest line either side writes or reads, newline excluded.
LINE_MAX = 16 * 1024 * 1024
REPLY = "reply"
_CHUNK = 65536


class WireError(Exception):
    """A message that cannot be sent, a request whose reply is an error, or a
    request whose channel closed before its reply."""


@dataclass(frozen=True)
class Refused:
    """A line a reader dropped: ``why``, and its length in bytes."""

    why: str
    size: int


def encode(message: dict[str, Any], line_max: int = LINE_MAX) -> bytes:
    """``message`` as one line of the wire, newline included. Raises
    WireError when it has no type or is longer than ``line_max``."""
    if not isinstance(message.get("t"), str):
        raise WireError(f"a message needs a type: {message!r:.80}")
    line = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode()
    if len(line) > line_max:
        raise WireError(f"a {message['t']} message of {len(line)} bytes is over the wire's {line_max}")
    return line + b"\n"


class Framer:
    """Lines out of the bytes a socket gives, in whatever pieces it gives them."""

    def __init__(self, line_max: int = LINE_MAX) -> None:
        self.line_max = line_max
        self._buffer = bytearray()
        # Messages read but not handed out yet (`receive` hands out one).
        self.backlog: list[dict[str, Any] | Refused] = []
        # The size of an oversized line being dropped, None when none is.
        self._dropping: int | None = None

    def feed(self, data: bytes) -> list[dict[str, Any] | Refused]:
        """The messages ``data`` completes, in order, and a `Refused` for
        each line dropped: over the cap, not JSON, or no object with a type."""
        out: list[dict[str, Any] | Refused] = []
        while data:
            end = data.find(b"\n")
            piece, data = (data, b"") if end < 0 else (data[:end], data[end + 1:])
            if self._dropping is not None:
                self._dropping += len(piece)
                if end >= 0:
                    out.append(Refused(f"over the wire's {self.line_max} bytes", self._dropping))
                    self._dropping = None
                continue
            if len(self._buffer) + len(piece) > self.line_max:
                self._dropping = len(self._buffer) + len(piece)
                self._buffer.clear()
                if end >= 0:
                    out.append(Refused(f"over the wire's {self.line_max} bytes", self._dropping))
                    self._dropping = None
                continue
            self._buffer += piece
            if end < 0:
                break
            line = bytes(self._buffer)
            self._buffer.clear()
            if line.strip():
                out.append(_parse(line))
        return out


def _parse(line: bytes) -> dict[str, Any] | Refused:
    try:
        message = json.loads(line)
    except ValueError as exc:
        return Refused(f"not JSON: {exc}", len(line))
    if not isinstance(message, dict) or not isinstance(message.get("t"), str):
        return Refused("not a message with a type", len(line))
    return message


# A handler gets the message and returns the fields of its reply (a request's) or None.
Handler = Callable[[dict[str, Any]], Awaitable[dict[str, Any] | None]]


class Channel:
    """One side of a connection: `send` a message, `request` and await its
    reply, and `serve` the messages that come in on ``handlers``, by type.

    Messages without an id are handled one at a time in the order they came,
    so screen ops land in order; each request runs as a task of its own, so
    a long one (a nested `task`) does not hold up the rest."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, *,
                 handlers: dict[str, Handler] | None = None,
                 on_refused: Callable[[Refused], None] | None = None,
                 line_max: int = LINE_MAX, framer: Framer | None = None) -> None:
        self.reader, self.writer = reader, writer
        self.handlers: dict[str, Handler] = dict(handlers or {})
        self.on_refused = on_refused
        self.line_max = line_max
        # A framer that has already read past the first message (`receive`) is handed on.
        self._framer = framer or Framer(line_max)
        self._pending: dict[int, asyncio.Future] = {}
        self._next_id = 0
        self._write_lock = asyncio.Lock()
        self._tasks: set[asyncio.Task] = set()
        self.closed = False

    async def send(self, kind: str, **fields: Any) -> None:
        """Write one message of type ``kind``. Raises WireError when it is
        over the cap or the channel is closed."""
        line = encode({"t": kind, **fields}, self.line_max)
        if self.closed:
            raise WireError(f"the channel is closed; {kind} not sent")
        async with self._write_lock:
            try:
                self.writer.write(line)
                await self.writer.drain()
            except (ConnectionError, RuntimeError) as exc:
                raise WireError(f"{kind} not sent: {exc}") from exc

    async def request(self, kind: str, **fields: Any) -> dict[str, Any]:
        """Send a request of type ``kind`` and return its reply. Raises
        WireError when the reply is an error or the channel closes first."""
        self._next_id += 1
        number = self._next_id
        future = asyncio.get_running_loop().create_future()
        self._pending[number] = future
        try:
            await self.send(kind, id=number, **fields)
            reply = await future
        finally:
            self._pending.pop(number, None)
        if "error" in reply:
            raise WireError(f"{kind}: {reply['error']}")
        return reply

    async def serve(self) -> None:
        """Read and handle messages until the peer closes; then every request
        still waiting for its reply fails with WireError."""
        try:
            backlog, self._framer.backlog = self._framer.backlog, []
            for message in backlog:
                await self._handle(message)
            while chunk := await self.reader.read(_CHUNK):
                for message in self._framer.feed(chunk):
                    await self._handle(message)
        except (ConnectionError, OSError):
            pass
        finally:
            self.closed = True
            for future in self._pending.values():
                if not future.done():
                    future.set_exception(WireError("the channel closed before the reply"))
            for task in list(self._tasks):
                task.cancel()

    async def _handle(self, message: dict[str, Any] | Refused) -> None:
        if isinstance(message, Refused):
            if self.on_refused is not None:
                self.on_refused(message)
            return
        kind, number = message["t"], message.get("id")
        if kind == REPLY:
            future = self._pending.get(number)
            if future is not None and not future.done():
                future.set_result(message)
            return
        handler = self.handlers.get(kind)
        if number is None:
            if handler is not None:
                await handler(message)
            return
        task = asyncio.create_task(self._answer(handler, message))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _answer(self, handler: Handler | None, message: dict[str, Any]) -> None:
        number = message["id"]
        if handler is None:
            fields: dict[str, Any] = {"error": f"unknown request type {message['t']!r}"}
        else:
            try:
                fields = await handler(message) or {}
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - the requester gets the error, the channel goes on
                fields = {"error": f"{type(exc).__name__}: {exc}"}
        with contextlib.suppress(WireError):
            await self.send(REPLY, id=number, **fields)

    async def close(self) -> None:
        """Close the connection; `serve` ends when it sees the close."""
        self.closed = True
        self.writer.close()
        with contextlib.suppress(ConnectionError, OSError):
            await self.writer.wait_closed()


async def receive(reader: asyncio.StreamReader, framer: Framer) -> dict[str, Any] | None:
    """The first message off ``reader``, before a `Channel` serves it: None
    when the peer closes first or its first line is refused. What was read
    past it stays in the framer's backlog, for the Channel."""
    while not framer.backlog:
        chunk = await reader.read(_CHUNK)
        if not chunk:
            return None
        framer.backlog.extend(framer.feed(chunk))
    first = framer.backlog.pop(0)
    return None if isinstance(first, Refused) else first
