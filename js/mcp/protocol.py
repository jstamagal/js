"""Bidirectional, transport-independent JSON-RPC 2.0 peer for MCP."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import itertools
import logging
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, Protocol

from .types import JSONRPCId

INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
REQUEST_CANCELLED = -32800
_CANCEL_SEND_TIMEOUT_S = 0.1

logger = logging.getLogger(__name__)


class Transport(Protocol):
    """One message-oriented MCP connection.  ``receive`` returns None at EOF."""

    async def send(self, message: dict[str, Any]) -> None: ...

    async def receive(self) -> dict[str, Any] | None: ...

    async def close(self) -> None: ...


type TransportFactory = Callable[[], Transport | Awaitable[Transport]]
type RequestHandler = Callable[[dict[str, Any]], Any | Awaitable[Any]]
type NotificationHandler = Callable[[dict[str, Any]], Any | Awaitable[Any]]


class JSONRPCError(Exception):
    """A remote JSON-RPC error, preserving its numeric code and optional data."""

    def __init__(self, code: int, message: str, data: Any = None, *, has_data: bool = False):
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data
        self.has_data = has_data

    def to_wire(self) -> dict[str, Any]:
        value = {"code": self.code, "message": self.message}
        if self.has_data or self.data is not None:
            value["data"] = self.data
        return value


class PeerClosedError(ConnectionError):
    pass


def _valid_id(value: object) -> bool:
    return isinstance(value, (int, str)) and not isinstance(value, bool)


async def _resolve(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


class JSONRPCPeer:
    def __init__(self, transport: Transport) -> None:
        self.transport = transport
        self._ids = itertools.count(1)
        self._pending: dict[JSONRPCId, asyncio.Future[Any]] = {}
        self._progress_deadlines: dict[Any, Callable[[], None]] = {}
        self._incoming: dict[JSONRPCId, asyncio.Task[Any]] = {}
        self._request_handlers: dict[str, RequestHandler] = {"ping": lambda _params: {}}
        self._notification_handlers: dict[str, list[NotificationHandler]] = {}
        self._notification_queue: asyncio.Queue[tuple[str, dict[str, Any]]] = asyncio.Queue()
        self._notification_task: asyncio.Task[None] | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._closed = False
        self._close_lock = asyncio.Lock()

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def requests_in_flight(self) -> int:
        """Requests sent and not yet answered, timed out or cancelled."""
        return len(self._pending)

    @classmethod
    async def connect(cls, factory: TransportFactory) -> JSONRPCPeer:
        transport = await _resolve(factory())
        peer = cls(transport)
        peer.start()
        return peer

    def start(self) -> None:
        if self._closed:
            raise PeerClosedError("JSON-RPC peer is closed")
        if self._reader_task is None:
            self._reader_task = asyncio.create_task(self._read_loop(), name="mcp-jsonrpc-reader")

    def add_request_handler(self, method: str, handler: RequestHandler) -> None:
        self._request_handlers[method] = handler

    def on_request(self, method: str, handler: RequestHandler) -> None:
        self.add_request_handler(method, handler)

    def add_notification_handler(self, method: str, handler: NotificationHandler) -> None:
        self._notification_handlers.setdefault(method, []).append(handler)

    def on_notification(self, method: str, handler: NotificationHandler) -> None:
        self.add_notification_handler(method, handler)

    async def request(
        self, method: str, params: Mapping[str, Any] | None = None, *, timeout: float | None = None
    ) -> Any:
        self._ensure_running()
        request_id = next(self._ids)
        future = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        message: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            message["params"] = dict(params)
        meta = message.get("params", {}).get("_meta")
        token = meta.get("progressToken") if isinstance(meta, dict) else None
        try:
            async with asyncio.timeout(timeout) as deadline:
                if token is not None and timeout is not None:
                    # A server that reports progress is working: each report
                    # restarts the clock, so a long render is not cut off.
                    loop = asyncio.get_running_loop()
                    self._progress_deadlines[token] = (
                        lambda: deadline.reschedule(loop.time() + timeout)
                    )
                await self._send(message)
                return await asyncio.shield(future)
        except (TimeoutError, asyncio.CancelledError) as exc:
            if not future.done() and not self._closed:
                with contextlib.suppress(Exception):
                    async with asyncio.timeout(_CANCEL_SEND_TIMEOUT_S):
                        await self._send_cancelled(request_id)
            if isinstance(exc, TimeoutError) and timeout is not None:
                quiet = "without a response or progress report" if token is not None else "without a response"
                detail = (
                    f"{method} timed out: the server went {timeout:g} s {quiet} "
                    "(MCP_TIMEOUT), so js cancelled the request"
                )
                tail = getattr(self.transport, "output_tail", None)
                text = tail() if callable(tail) else ""
                raise TimeoutError(f"{detail}\n{text}" if text else detail) from None
            raise
        finally:
            self._pending.pop(request_id, None)
            if token is not None:
                self._progress_deadlines.pop(token, None)
            if not future.done():
                future.cancel()

    async def notify(self, method: str, params: Mapping[str, Any] | None = None) -> None:
        self._ensure_running()
        message: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = dict(params)
        await self._send(message)

    async def close(self) -> None:
        async with self._close_lock:
            if self._closed:
                return
            self._closed = True
            self._fail_pending(PeerClosedError("JSON-RPC peer closed"))
            current = asyncio.current_task()
            background = [task for task in self._incoming.values() if task is not current]
            notification = self._notification_task
            if notification is not None and notification is not current:
                background.append(notification)
            for task in background:
                task.cancel()
            if background:
                await asyncio.gather(*background, return_exceptions=True)
            self._incoming.clear()
            reader = self._reader_task
            if reader is not None and reader is not asyncio.current_task():
                reader.cancel()
            try:
                await self.transport.close()
            finally:
                if reader is not None and reader is not asyncio.current_task():
                    with contextlib.suppress(asyncio.CancelledError):
                        await reader

    async def __aenter__(self) -> JSONRPCPeer:
        self.start()
        return self

    async def __aexit__(self, exc_type: object, exc: object, traceback: object) -> None:
        await self.close()

    def _ensure_running(self) -> None:
        if self._closed:
            raise PeerClosedError("JSON-RPC peer is closed")
        self.start()

    async def _send(self, message: dict[str, Any]) -> None:
        if self._closed:
            raise PeerClosedError("JSON-RPC peer is closed")
        await self.transport.send(message)

    async def _send_cancelled(self, request_id: JSONRPCId) -> None:
        await self.notify(
            "notifications/cancelled",
            {"requestId": request_id, "reason": "Request cancelled by client"},
        )

    async def _read_loop(self) -> None:
        failure: BaseException = PeerClosedError("transport reached EOF")
        try:
            while True:
                message = await self.transport.receive()
                if message is None:
                    break
                await self._dispatch(message)
        except asyncio.CancelledError:
            return
        except BaseException as exc:
            failure = PeerClosedError(f"transport failed: {exc}")
            failure.__cause__ = exc
        if not self._closed:
            self._closed = True
            self._fail_pending(failure)
            background = list(self._incoming.values())
            if self._notification_task is not None:
                background.append(self._notification_task)
            for task in background:
                task.cancel()
            if background:
                await asyncio.gather(*background, return_exceptions=True)
            self._incoming.clear()
            with contextlib.suppress(Exception):
                await self.transport.close()

    async def _dispatch(self, message: object) -> None:
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return
        if "method" in message:
            if "id" in message and not _valid_id(message["id"]):
                await self._send_error(None, INVALID_REQUEST, "Invalid request ID")
                return
            method = message.get("method")
            if not isinstance(method, str):
                return
            params = message.get("params", {})
            if not isinstance(params, dict):
                if "id" in message:
                    await self._send_error(message["id"], INVALID_PARAMS, "Invalid params")
                return
            if "id" in message:
                request_id = message["id"]
                if request_id in self._incoming:
                    await self._send_error(request_id, INVALID_REQUEST, "Duplicate active request ID")
                    return
                self._start_incoming_request(request_id, method, params)
            else:
                if method == "notifications/progress":
                    with contextlib.suppress(TypeError):
                        restart = self._progress_deadlines.get(params.get("progressToken"))
                        if restart is not None:
                            restart()
                self._dispatch_notification(method, params)
            return
        if "id" in message:
            self._dispatch_response(message)

    def _dispatch_response(self, message: dict[str, Any]) -> None:
        request_id = message.get("id")
        if not _valid_id(request_id):
            return
        future = self._pending.get(request_id)
        if future is None or future.done():
            return
        error = message.get("error")
        if isinstance(error, dict):
            code = error.get("code")
            text = error.get("message")
            if isinstance(code, int) and isinstance(text, str):
                future.set_exception(
                    JSONRPCError(
                        code,
                        text,
                        error.get("data"),
                        has_data="data" in error,
                    )
                )
                return
            future.set_exception(JSONRPCError(INVALID_REQUEST, "Invalid error response"))
            return
        if "result" in message:
            future.set_result(message["result"])
        else:
            future.set_exception(JSONRPCError(INVALID_REQUEST, "Response has no result or error"))

    def _start_incoming_request(
        self, request_id: JSONRPCId, method: str, params: dict[str, Any]
    ) -> None:
        task = asyncio.create_task(
            self._handle_request(request_id, method, params),
            name=f"mcp-jsonrpc-request-{request_id}",
        )
        self._incoming[request_id] = task
        task.add_done_callback(lambda done, key=request_id: self._finish_incoming(key, done))

    def _finish_incoming(self, key: JSONRPCId, task: asyncio.Task[Any]) -> None:
        self._incoming.pop(key, None)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            # Retrieve so asyncio never emits the raw exception via its
            # unretrieved-task diagnostic; transport failures below the
            # client redaction layer can carry credential-bearing text,
            # so log only the exception type.
            logger.warning("MCP incoming request task failed: %s", type(exc).__name__)

    async def _handle_request(
        self, request_id: JSONRPCId, method: str, params: dict[str, Any]
    ) -> None:
        handler = self._request_handlers.get(method)
        if handler is None:
            await self._send_error(request_id, METHOD_NOT_FOUND, f"Method not found: {method}")
            return
        try:
            result = await _resolve(handler(params))
        except asyncio.CancelledError:
            if not self._closed:
                await self._send_error(request_id, REQUEST_CANCELLED, "Request cancelled")
            return
        except JSONRPCError as exc:
            if not self._closed:
                await self._send({"jsonrpc": "2.0", "id": request_id, "error": exc.to_wire()})
            return
        except Exception as exc:  # noqa: BLE001 - handler failures become JSON-RPC errors
            if not self._closed:
                await self._send_error(request_id, INTERNAL_ERROR, str(exc) or "Internal error")
            return
        if not self._closed:
            await self._send({"jsonrpc": "2.0", "id": request_id, "result": result})

    def _dispatch_notification(self, method: str, params: dict[str, Any]) -> None:
        if method == "notifications/cancelled":
            request_id = params.get("requestId")
            if not _valid_id(request_id):
                return
            task = self._incoming.get(request_id)
            if task is not None:
                task.cancel()
        self._notification_queue.put_nowait((method, params))
        if self._notification_task is None:
            self._notification_task = asyncio.create_task(
                self._notification_loop(), name="mcp-jsonrpc-notifications"
            )

    async def _notification_loop(self) -> None:
        current = asyncio.current_task()
        try:
            while not self._closed:
                method, params = await self._notification_queue.get()
                try:
                    for handler in self._notification_handlers.get(method, ()):
                        try:
                            await _resolve(handler(params))
                        except asyncio.CancelledError:
                            raise
                        except Exception:  # noqa: BLE001 - callbacks cannot kill the peer
                            logger.exception("MCP notification handler failed for %s", method)
                finally:
                    self._notification_queue.task_done()
        finally:
            while not self._notification_queue.empty():
                self._notification_queue.get_nowait()
                self._notification_queue.task_done()
            if self._notification_task is current:
                self._notification_task = None

    async def _send_error(self, request_id: Any, code: int, message: str) -> None:
        await self._send(
            {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}
        )

    def _fail_pending(self, error: BaseException) -> None:
        for future in self._pending.values():
            if not future.done():
                future.set_exception(error)
