"""Concrete transports for Model Context Protocol connections."""

from __future__ import annotations

import asyncio
import codecs
import contextlib
import json
import os
import ssl
from collections.abc import AsyncIterator, Callable, Coroutine, Iterable, Mapping
from typing import Any

import httpx2

from ..capped_process import _signal_tree, put_mark, with_mark
from .client import LATEST_PROTOCOL_VERSION, TransportError

# Takes a server's command line and its configured environment values and
# returns the command line to run, the whole environment it gets and its
# working directory (None is the caller's).
Launch = Callable[[list[str], dict[str, str]], tuple[list[str], dict[str, str], str | None]]


_TAIL_BYTES = 4096
# The longest line js reads from a stdio server; asyncio's own limit is 64 KiB.
_LINE_MAX = 256 * 1024 * 1024


def _encoded(message: dict[str, Any]) -> bytes:
    return json.dumps(message, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _keep_tail(buffer: bytearray, data: bytes) -> None:
    """Append ``data`` to ``buffer`` and keep only its last _TAIL_BYTES."""
    buffer.extend(data)
    del buffer[:-_TAIL_BYTES]


def _as_configured(argv: list[str], configured: dict[str, str]) -> tuple[list[str], dict[str, str], str | None]:
    return argv, {**os.environ, **configured}, None


class StdioTransport:
    """Newline-delimited JSON-RPC over a directly spawned child process.

    The child inherits the current environment, with configured values overlaid;
    ``launch`` (`Launch`) decides instead what runs and with which environment,
    which is how the host puts a server in the `js -C` jail. Its stderr is
    drained; the last few KiB are kept and put in the error the agent sees
    when the server fails (the host redacts it), so a crash says why. Lines on
    stdout that are not JSON-RPC (banners, log lines) are skipped and kept the
    same way instead of killing the connection.
    """

    def __init__(self, command: str, args: Iterable[str] = (), *, env: Mapping[str, str] | None = None,
                 name: str = "stdio server", close_timeout: float = 1.0, terminate_timeout: float = 1.0,
                 launch: Launch | None = None) -> None:
        self.name = name
        self.protocol_version = LATEST_PROTOCOL_VERSION
        # The server's process, once it is started.
        self.process: asyncio.subprocess.Process | None = None
        self._mark = ""
        self._command = command
        self._args = tuple(args)
        self._env = dict(env or {})
        self._launch = launch or _as_configured
        self._close_timeout = close_timeout
        self._terminate_timeout = terminate_timeout
        self._stderr_task: asyncio.Task[None] | None = None
        self._stderr_tail = bytearray()
        self._stdout_noise = bytearray()
        # Held while the process starts and while it is stopped.
        self._process_lock = asyncio.Lock()
        self._closed = False

    async def start(self) -> asyncio.subprocess.Process:
        """The server's process, started by the first call."""
        async with self._process_lock:
            if self._closed:
                raise self._error("is closed")
            if self.process is None:
                argv, env, cwd = self._launch([self._command, *self._args], dict(self._env))
                env, self._mark = with_mark(env)
                try:
                    self.process = await asyncio.create_subprocess_exec(
                        *argv, env=env, cwd=cwd, start_new_session=True, limit=_LINE_MAX,
                        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
                except (OSError, ValueError) as exc:
                    reason = getattr(exc, "strerror", None) or str(exc) or type(exc).__name__
                    raise self._error(f"could not be started: {reason}") from None
                put_mark(self.process.pid, self._mark)
                self._stderr_task = asyncio.create_task(self._drain(self.process.stderr), name="mcp-stdio-stderr")
            return self.process

    async def send(self, message: dict[str, Any]) -> None:
        process = await self.start()
        if process.returncode is not None:
            raise await self._death(process)
        try:
            line = _encoded(message) + b"\n"
        except (TypeError, ValueError):
            raise self._error("was given an invalid JSON message") from None
        try:
            process.stdin.write(line)
            await process.stdin.drain()
        except OSError:
            raise await self._death(process) from None

    async def receive(self) -> dict[str, Any] | None:
        process = await self.start()
        while line := await process.stdout.readline():
            try:
                message = json.loads(line)
            except ValueError:
                message = None
            if isinstance(message, dict) and message.get("jsonrpc") == "2.0":
                return message
            if line.strip():
                # A banner or log line on stdout: skip it, keep it for errors.
                _keep_tail(self._stdout_noise, line)
        if self._closed:
            return None
        raise await self._death(process)

    async def close(self) -> None:
        """Stop the server: its stdin closes and it has ``close_timeout``
        seconds to exit, then SIGTERM and ``terminate_timeout`` more. Then, or
        at once when this is cancelled, what is left of it, helpers it started
        included, is killed."""
        async with self._process_lock:
            self._closed = True
            process = self.process
            if process is None:
                return
            # Not wait_closed(): it waits for buffered writes to drain, and can
            # hang forever when the child does not read stdin.
            process.stdin.close()
            try:
                # A server that closed its stdout is not waited for: it cannot answer.
                if not await self._exits(process, 0 if process.stdout.at_eof() else self._close_timeout):
                    with contextlib.suppress(ProcessLookupError):
                        process.terminate()
                    await self._exits(process, self._terminate_timeout)
            finally:
                _signal_tree(process._transport.get_extra_info("subprocess"), self._mark)
                # close() polls a process still running, and asyncio complains when that takes its exit status.
                await self._exits(process, 1)
                # A helper that left the session can still hold the pipes.
                process._transport.close()
                await process.wait()
                self._stderr_task.cancel()

    async def _drain(self, stderr: asyncio.StreamReader) -> None:
        with contextlib.suppress(OSError):
            while chunk := await stderr.read(65536):
                _keep_tail(self._stderr_tail, chunk)

    @staticmethod
    async def _exits(process: asyncio.subprocess.Process, timeout: float) -> bool:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(process.wait(), timeout)
        return process.returncode is not None

    async def _death(self, process: asyncio.subprocess.Process) -> TransportError:
        # The pipes close a moment before the exit status is there.
        if not await self._exits(process, 0.05):
            return self._error("connection closed unexpectedly")
        # The child is gone: let the drain read what it wrote last.
        await asyncio.wait([self._stderr_task], timeout=0.5)
        return self._error(f"exited with status {process.returncode}")

    def output_tail(self) -> str:
        """What the server last wrote to stderr and, outside the protocol, to
        stdout: a few KiB at most, empty when it wrote nothing."""
        parts = []
        for label, tail in (("stderr", self._stderr_tail), ("stdout (not JSON-RPC)", self._stdout_noise)):
            text = tail.decode("utf-8", errors="replace").strip()
            if text:
                parts.append(f"--- server {label}, last lines ---\n{text}")
        return "\n".join(parts)

    def _error(self, detail: str) -> TransportError:
        message = f"MCP stdio server {self.name!r} (executable {self._command!r}) {detail}"
        tail = self.output_tail()
        return TransportError(f"{message}\n{tail}" if tail else message)


async def _sse_events(response: httpx2.Response, max_bytes: int) -> AsyncIterator[dict[str, str]]:
    """The events of a server-sent event stream as their fields, each once its
    blank line arrived: an event cut off by the stream's end is dropped.
    ValueError for one past ``max_bytes``."""
    decode = codecs.getincrementaldecoder("utf-8-sig")("replace").decode
    parts: list[str] = []  # of the line still coming in
    fields: dict[str, str] = {}
    data: list[str] = []
    size = 0
    after_cr = False
    async for chunk in response.aiter_bytes():
        size += len(chunk)
        text = decode(chunk)
        if not text:
            continue
        # CR, LF and CRLF all end a line, and a CRLF can come in two chunks.
        if after_cr:
            text = text.removeprefix("\n")
        after_cr = text.endswith("\r")
        end, *starts = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        parts.append(end)
        for start in starts:
            line, parts = "".join(parts), [start]
            field, _, value = line.partition(":")
            value = value.removeprefix(" ")
            if not line:
                yield {**fields, "data": "\n".join(data)}
                fields, data, size = {}, [], 0
            elif field == "data":
                data.append(value)
            elif (field == "id" and "\0" not in value) or (field == "retry" and value.isascii() and value.isdigit()):
                fields[field] = value
        if size > max_bytes:
            raise ValueError("SSE event was too large")


def _decoded(payload: bytes | str) -> dict[str, Any]:
    with contextlib.suppress(ValueError):
        message = json.loads(payload)
        if isinstance(message, dict) and message.get("jsonrpc") == "2.0":
            return message
    raise ValueError("returned invalid protocol JSON")


def _content_type(response: httpx2.Response) -> str:
    return response.headers.get("Content-Type", "").partition(";")[0].strip().lower()


class StreamableHTTPTransport:
    """MCP's streamable HTTP transport: each message is a POST, answered with
    JSON or an event stream, and a GET holds the server's own messages."""

    def __init__(self, url: str, *, headers: Mapping[str, str] | None = None, name: str = "HTTP server",
                 timeout: float = 10.0, max_response_bytes: int = 8 * 1024 * 1024,
                 reconnect_attempts: int = 3, reconnect_backoff: float = 0.05) -> None:
        self.name = name
        self.protocol_version = LATEST_PROTOCOL_VERSION
        self._url = url
        self._headers = httpx2.Headers(headers, encoding="latin-1")
        self._headers.update({"Accept": "application/json, text/event-stream", "Accept-Encoding": "identity"})
        self._http = httpx2.AsyncClient(
            verify=ssl.create_default_context(), timeout=timeout, follow_redirects=True, max_redirects=10,
            event_hooks={"response": [self._stay_on_origin]},
            # A kept connection can be closed by the server just as a request
            # goes out on it, and js never repeats a tools/call.
            limits=httpx2.Limits(max_keepalive_connections=0),
        )
        self._max_response_bytes = max_response_bytes
        self._reconnect_attempts = reconnect_attempts
        self._received: asyncio.Queue[dict[str, Any] | TransportError | None] = asyncio.Queue()
        self._tasks: set[asyncio.Task[None]] = set()
        self._closed = False
        self._has_session = False
        # The notification stream: not opened before the handshake is over,
        # nor on a server that has none.
        self._initializing = False
        self._can_listen = True
        self._listener: asyncio.Task[None] | None = None
        self._last_event_id = ""
        self._retry_seconds = reconnect_backoff

    async def send(self, message: dict[str, Any]) -> None:
        if self._closed:
            raise self._error("is closed")
        method = message.get("method")
        if method == "initialize":
            self._initializing = True
        try:
            # A task of its own, so that close() can end it wherever it waits.
            await self._start(self._post(message))
        except asyncio.CancelledError:
            if self._closed and not asyncio.current_task().cancelling():
                raise self._error("is closed") from None
            raise
        if method == "notifications/initialized":
            self._initializing = False
        listening = self._listener is not None and not self._listener.done()
        if self._can_listen and not (listening or self._initializing or self._closed):
            self._listener = self._start(self._listen())

    async def receive(self) -> dict[str, Any] | None:
        item = await self._received.get()
        if isinstance(item, TransportError):
            raise item
        return item

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        if self._has_session:
            with contextlib.suppress(TransportError):
                await (await self._open("DELETE")).aclose()
        await self._http.aclose()
        self._received.put_nowait(None)

    def output_tail(self) -> str:
        return ""

    def _start(self, work: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
        task = asyncio.create_task(work, name="mcp-http")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def _open(self, method: str, content: bytes | None = None, *, header: tuple[str, str] | None = None,
                    allowed: int | None = None) -> httpx2.Response:
        """The answer to a request, its body not read yet. A status past 299
        other than ``allowed`` is an error."""
        headers = self._headers.copy()
        headers["MCP-Protocol-Version"] = self.protocol_version
        if header is not None:
            headers[header[0]] = header[1]
        try:
            request = self._http.build_request(method, self._url, content=content, headers=headers)
            response = await self._http.send(request, stream=True)
        except (httpx2.HTTPError, httpx2.InvalidURL):
            raise self._error("request failed") from None
        if response.status_code > 299 and response.status_code != allowed:
            await response.aclose()
            raise self._error(f"request failed with HTTP {response.status_code}")
        if session := response.headers.get("Mcp-Session-Id"):
            self._headers["Mcp-Session-Id"] = session
            self._has_session = True
        return response

    async def _stay_on_origin(self, response: httpx2.Response) -> None:
        """Refuse a redirect that would take the message and the credentials
        to another server."""
        if response.has_redirect_location:
            here = response.url
            there = here.join(response.headers["Location"])
            if (here.scheme, here.host, here.port) != (there.scheme, there.host, there.port):
                raise self._error(f"request failed with HTTP {response.status_code}")

    async def _post(self, message: dict[str, Any]) -> None:
        try:
            content = _encoded(message)
        except (TypeError, ValueError):
            raise self._error("was given an invalid JSON message") from None
        response = await self._open("POST", content, header=("Content-Type", "application/json"))
        is_request = "method" in message and "id" in message
        kind = _content_type(response)
        if is_request and response.status_code == 200 and kind == "text/event-stream":
            # The stream may stay open past the reply: it is read on the side.
            self._start(self._read_reply(response))
            return
        try:
            if not is_request:
                if response.status_code != 202 or await self._body(response):
                    raise ValueError("returned an invalid response to a JSON-RPC message")
            elif response.status_code != 200:
                raise ValueError("returned an invalid response to a JSON-RPC request")
            elif kind != "application/json":
                raise ValueError("returned an unsupported Content-Type")
            else:
                self._received.put_nowait(_decoded(await self._body(response)))
        except httpx2.HTTPError:
            raise self._error("POST request failed") from None
        except ValueError as exc:
            raise self._error(str(exc)) from None
        finally:
            await response.aclose()

    async def _body(self, response: httpx2.Response) -> bytes:
        body = bytearray()
        async for chunk in response.aiter_bytes():
            body += chunk
            if len(body) > self._max_response_bytes:
                raise ValueError("response was too large")
        return bytes(body)

    async def _read_reply(self, response: httpx2.Response) -> None:
        try:
            async for event in _sse_events(response, self._max_response_bytes):
                self._deliver(event)
        except httpx2.HTTPError:
            self._received.put_nowait(self._error("POST response stream failed"))
        except ValueError as exc:
            self._received.put_nowait(self._error(str(exc)))
        finally:
            await response.aclose()

    async def _listen(self) -> None:
        """Hold the notification stream open. It is optional: a server without
        one, or a connection that fails, ends this and not the session, and
        the next send() tries again. A malformed event is a protocol error,
        and too many in a row fail the connection."""
        malformed = 0
        while True:
            resume = ("Last-Event-ID", self._last_event_id) if self._last_event_id else None
            try:
                response = await self._open("GET", header=resume, allowed=405)
            except TransportError:
                return
            try:
                self._can_listen = response.status_code != 405
                if _content_type(response) != "text/event-stream":
                    return
                async for event in _sse_events(response, self._max_response_bytes):
                    # Only a whole event moves the place to resume from.
                    self._last_event_id = event.get("id", self._last_event_id)
                    if "retry" in event:
                        self._retry_seconds = int(event["retry"]) / 1000
                    self._deliver(event)
                malformed = 0
            except httpx2.ReadTimeout:
                malformed = 0  # an idle stream: open it again
            except httpx2.HTTPError:
                return
            except ValueError as exc:
                malformed += 1
                if malformed > self._reconnect_attempts:
                    self._received.put_nowait(self._error(str(exc)))
                    return
            finally:
                await response.aclose()
            await asyncio.sleep(self._retry_seconds)

    def _deliver(self, event: dict[str, str]) -> None:
        if event["data"]:
            self._received.put_nowait(_decoded(event["data"]))

    def _error(self, detail: str) -> TransportError:
        return TransportError(f"MCP streamable HTTP server {self.name!r} {detail}")
