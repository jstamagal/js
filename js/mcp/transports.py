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

from .client import LATEST_PROTOCOL_VERSION, TransportError

# Takes a server's command line and its configured environment values and
# returns the command line to run, the whole environment it gets and its
# working directory (None is the caller's).
Launch = Callable[[list[str], dict[str, str]], tuple[list[str], dict[str, str], str | None]]


def _encoded(message: dict[str, Any]) -> bytes:
    return json.dumps(message, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


class StdioTransportError(TransportError):
    """A safe-to-display stdio transport failure."""


_TAIL_BYTES = 4096


def _keep_tail(buffer: bytearray, data: bytes) -> None:
    """Append ``data`` to ``buffer`` and keep only its last _TAIL_BYTES."""
    buffer.extend(data)
    if len(buffer) > _TAIL_BYTES:
        del buffer[: len(buffer) - _TAIL_BYTES]


class StdioTransport:
    """Newline-delimited JSON-RPC over a directly spawned child process.

    The child inherits the current environment, with configured values overlaid;
    ``launch`` (`Launch`) decides instead what runs and with which environment,
    which is how the host puts a server in the `js -C` jail. Its stderr is
    drained; the last few KiB are kept and put in the error the agent sees
    when the server fails (the client redacts it), so a crash says why. Lines on
    stdout that are not JSON-RPC (banners, log lines) are skipped and kept the
    same way instead of killing the connection.
    """

    def __init__(
        self,
        command: str,
        args: Iterable[str] = (),
        *,
        env: Mapping[str, str] | None = None,
        name: str | None = None,
        close_timeout: float = 1.0,
        terminate_timeout: float = 1.0,
        launch: Launch | None = None,
    ) -> None:
        if not isinstance(command, str) or not command:
            raise ValueError("MCP stdio command must be a non-empty string")
        self._launch = launch
        self._command = command
        self._args = tuple(str(arg) for arg in args)
        self._configured_env = {str(key): str(value) for key, value in (env or {}).items()}
        self.name = name or "stdio server"
        self._close_timeout = max(0.0, close_timeout)
        self._terminate_timeout = max(0.0, terminate_timeout)
        self._process: asyncio.subprocess.Process | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._stdout_buffer = bytearray()
        self._stderr_tail = bytearray()
        self._stdout_noise = bytearray()
        self._start_lock = asyncio.Lock()
        self._read_lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()
        self._close_lock = asyncio.Lock()
        self._closed = False

    @property
    def process(self) -> asyncio.subprocess.Process | None:
        """The spawned process, exposed for lifecycle diagnostics and tests."""
        return self._process

    async def start(self) -> StdioTransport:
        async with self._start_lock:
            if self._closed:
                raise StdioTransportError(self._diagnostic("is closed"))
            if self._process is not None:
                return self
            argv, cwd = [self._command, *self._args], None
            if self._launch is None:
                child_env = os.environ.copy()
                child_env.update(self._configured_env)
            else:
                argv, child_env, cwd = self._launch(argv, dict(self._configured_env))
            try:
                process = await asyncio.create_subprocess_exec(
                    *argv,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env=child_env,
                    cwd=cwd,
                    start_new_session=True,
                )
            except asyncio.CancelledError:
                raise
            except (OSError, ValueError) as exc:
                reason = getattr(exc, "strerror", None) or str(exc) or type(exc).__name__
                raise StdioTransportError(self._diagnostic(f"could not be started: {reason}")) from None
            self._process = process
            self._stderr_task = asyncio.create_task(
                self._drain_stderr(process), name="mcp-stdio-stderr"
            )
            return self

    async def send(self, message: dict[str, Any]) -> None:
        await self.start()
        process = self._process
        if process is None or process.stdin is None:
            raise StdioTransportError(self._diagnostic("has no stdin"))
        if process.returncode is not None:
            raise await self._death(process)
        try:
            payload = _encoded(message) + b"\n"
        except (TypeError, ValueError):
            raise StdioTransportError(self._diagnostic("was given an invalid JSON message")) from None
        async with self._write_lock:
            try:
                process.stdin.write(payload)
                await process.stdin.drain()
            except asyncio.CancelledError:
                raise
            except (BrokenPipeError, ConnectionError, OSError):
                await self._refresh_returncode(process)
                raise await self._death(process) from None

    async def receive(self) -> dict[str, Any] | None:
        await self.start()
        process = self._process
        if process is None or process.stdout is None:
            raise StdioTransportError(self._diagnostic("has no stdout"))
        while True:
            try:
                async with self._read_lock:
                    line = await self._readline(process.stdout)
            except asyncio.CancelledError:
                raise
            except (ConnectionError, OSError):
                error = StdioTransportError(self._diagnostic("stdout failed"))
                await self._shut_down(0)
                raise error from None
            if not line:
                if self._closed:
                    return None
                await self._refresh_returncode(process)
                error = await self._death(process)
                await self._shut_down(0)
                raise error
            try:
                message = json.loads(line)
            except (UnicodeDecodeError, json.JSONDecodeError):
                message = None
            if isinstance(message, dict) and message.get("jsonrpc") == "2.0":
                return message
            if line.strip():
                # A banner or log line on stdout: skip it, keep it for errors.
                _keep_tail(self._stdout_noise, line)

    async def close(self) -> None:
        await self._shut_down(self._close_timeout)

    async def _shut_down(self, grace: float) -> None:
        """Reap the child, giving it ``grace`` seconds to exit by itself once
        its stdin closes."""
        # Wait for an in-flight spawn before deciding that there is no child to reap.
        async with self._start_lock, self._close_lock:
            self._closed = True
            process = self._process
            if process is None:
                return
            if process.stdin is not None:
                # Do not await wait_closed() before reaping the process. It waits for
                # buffered writes to drain and can hang forever when the child does
                # not read stdin. Process exit closes the pipe for us.
                process.stdin.close()
            if process.returncode is None and not await self._wait(process, grace):
                with contextlib.suppress(ProcessLookupError):
                    process.terminate()
                if not await self._wait(process, self._terminate_timeout):
                    with contextlib.suppress(ProcessLookupError):
                        process.kill()
            await self._finish_process(process)

    async def _finish_process(self, process: asyncio.subprocess.Process) -> None:
        # Helpers can retain the pipes after the immediate child exits.
        process._transport.close()
        await process.wait()
        stderr_task, self._stderr_task = self._stderr_task, None
        if stderr_task is not None:
            stderr_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await stderr_task

    async def _readline(self, stream: asyncio.StreamReader) -> bytes:
        """Read one line without StreamReader's default 64 KiB readline limit."""
        while True:
            newline = self._stdout_buffer.find(b"\n")
            if newline >= 0:
                line = bytes(self._stdout_buffer[: newline + 1])
                del self._stdout_buffer[: newline + 1]
                return line
            chunk = await stream.read(65536)
            if chunk:
                self._stdout_buffer.extend(chunk)
                continue
            line = bytes(self._stdout_buffer)
            self._stdout_buffer.clear()
            return line

    async def _drain_stderr(self, process: asyncio.subprocess.Process) -> None:
        stream = process.stderr
        if stream is None:
            return
        try:
            while chunk := await stream.read(65536):
                _keep_tail(self._stderr_tail, chunk)
        except (ConnectionError, OSError):
            pass

    async def _refresh_returncode(self, process: asyncio.subprocess.Process) -> None:
        if process.returncode is None:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(process.wait(), 0.05)

    async def _wait(self, process: asyncio.subprocess.Process, timeout: float) -> bool:
        try:
            await asyncio.wait_for(asyncio.shield(process.wait()), timeout)
        except TimeoutError:
            return False
        return True

    async def _death(self, process: asyncio.subprocess.Process) -> StdioTransportError:
        if process.returncode is None:
            detail = "connection closed unexpectedly"
        else:
            detail = f"exited with status {process.returncode}"
            # The child is gone: let the drain read what it wrote last.
            task = self._stderr_task
            if task is not None and not task.done():
                with contextlib.suppress(TimeoutError, asyncio.CancelledError):
                    await asyncio.wait_for(asyncio.shield(task), 0.5)
        return StdioTransportError(self._diagnostic(detail))

    def output_tail(self) -> str:
        """What the server last wrote to stderr and, outside the protocol, to
        stdout: a few KiB at most, empty when it wrote nothing."""
        parts = []
        for label, tail in (("stderr", self._stderr_tail), ("stdout (not JSON-RPC)", self._stdout_noise)):
            text = bytes(tail).decode("utf-8", errors="replace").strip()
            if text:
                parts.append(f"--- server {label}, last lines ---\n{text}")
        return "\n".join(parts)

    def _diagnostic(self, detail: str) -> str:
        message = f"MCP stdio server {self.name!r} (executable {self._command!r}) {detail}"
        tail = self.output_tail()
        return f"{message}\n{tail}" if tail else message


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
