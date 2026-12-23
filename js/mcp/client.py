"""One MCP server's client: JSON-RPC over a transport, the session's
handshake, and a new connection when the old one drops."""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import logging
import uuid
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, Protocol

LATEST_PROTOCOL_VERSION = "2025-06-18"
SUPPORTED_PROTOCOL_VERSIONS = frozenset({"2024-11-05", "2025-03-26", LATEST_PROTOCOL_VERSION})

INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
_CANCEL_SEND_TIMEOUT_S = 0.1

logger = logging.getLogger(__name__)

# Called with each notification's method and params, in order.
type NotificationSink = Callable[[str, dict[str, Any]], None]


class MCPClientError(RuntimeError):
    """A request the server refused, answered wrongly or did not answer."""


class CapabilityError(MCPClientError):
    """The server does not offer what the request needs."""


class TransportError(MCPClientError):
    """The connection failed. A request that is safe to repeat is made again
    on a new one."""


class Transport(Protocol):
    """One message-oriented MCP connection."""

    protocol_version: str  # what the handshake agreed on

    async def send(self, message: dict[str, Any]) -> None: ...

    async def receive(self) -> dict[str, Any] | None:
        """The next message; None when the connection was closed."""

    async def close(self) -> None: ...

    def output_tail(self) -> str:
        """What the server last wrote outside the protocol, for errors."""


class Connection:
    """A JSON-RPC 2.0 peer on one transport: it matches replies to requests,
    passes notifications on and answers the server's pings."""

    def __init__(self, transport: Transport, on_notification: NotificationSink) -> None:
        self.transport = transport
        self.closed = False
        self._on_notification = on_notification
        self._ids = itertools.count(1)
        self._pending: dict[int, asyncio.Future[Any]] = {}
        self._restart_clock: dict[str, Callable[[], None]] = {}
        self._replies: set[asyncio.Task[None]] = set()
        self._reader = asyncio.create_task(self._read(), name="mcp-reader")

    @property
    def requests_in_flight(self) -> int:
        """Requests sent and not yet answered, timed out or cancelled."""
        return len(self._pending)

    async def request(self, method: str, params: Mapping[str, Any], *, timeout: float | None = None,
                      progress_token: str | None = None) -> Any:
        """The server's result for ``method``. A server that reports progress
        on ``progress_token`` is working: each report restarts the
        ``timeout`` clock, so a long render is not cut off."""
        if self.closed:
            raise TransportError("JSON-RPC peer is closed")
        loop = asyncio.get_running_loop()
        request_id = next(self._ids)
        reply = self._pending[request_id] = loop.create_future()
        try:
            async with asyncio.timeout(timeout) as deadline:
                if progress_token is not None and timeout is not None:
                    def restart() -> None:
                        # A report can come in while a request that ran out is cancelled.
                        with contextlib.suppress(RuntimeError):
                            deadline.reschedule(loop.time() + timeout)

                    self._restart_clock[progress_token] = restart
                await self.transport.send(
                    {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
                return await reply
        except (TimeoutError, asyncio.CancelledError) as exc:
            if request_id in self._pending and not self.closed:
                with contextlib.suppress(Exception):
                    async with asyncio.timeout(_CANCEL_SEND_TIMEOUT_S):
                        await self.notify("notifications/cancelled",
                                          {"requestId": request_id, "reason": "Request cancelled by client"})
            if not isinstance(exc, TimeoutError):
                raise
            quiet = "without a response" + (" or progress report" if progress_token is not None else "")
            detail = (f"{method} timed out: the server went {timeout:g} s {quiet} "
                      "(MCP_TIMEOUT), so js cancelled the request")
            raise MCPClientError("\n".join(filter(None, (detail, self.transport.output_tail())))) from None
        finally:
            self._pending.pop(request_id, None)
            self._restart_clock.pop(progress_token, None)

    async def notify(self, method: str, params: Mapping[str, Any] | None = None) -> None:
        message = {"jsonrpc": "2.0", "method": method}
        await self.transport.send(message if params is None else {**message, "params": params})

    async def close(self) -> None:
        if not self.closed:
            self._end(TransportError("JSON-RPC peer closed"))
            self._reader.cancel()
            await self.transport.close()
        # After the server ended the connection, its reader closes the transport.
        await asyncio.wait([self._reader])

    def _end(self, reason: TransportError) -> None:
        self.closed = True
        for task in self._replies:
            task.cancel()
        for reply in self._pending.values():
            if not reply.done():
                reply.set_exception(reason)
                reply.exception()  # its request may have failed in send(), and never look

    async def _read(self) -> None:
        reason = TransportError("transport reached EOF")
        try:
            while (message := await self.transport.receive()) is not None:
                self._dispatch(message)
        except Exception as exc:  # noqa: BLE001 - whatever broke the connection fails its requests
            reason = TransportError(f"transport failed: {exc}")
        self._end(reason)
        with contextlib.suppress(Exception):
            await self.transport.close()

    def _dispatch(self, message: dict[str, Any]) -> None:
        method = message.get("method")
        if method is None:
            self._settle(message)
        elif "id" in message:
            task = asyncio.create_task(self._answer(message["id"], method), name="mcp-reply")
            self._replies.add(task)
            task.add_done_callback(self._replies.discard)
        else:
            params = message.get("params", {})
            if not isinstance(params, dict):
                return
            if method == "notifications/progress":
                restart = self._restart_clock.get(str(params.get("progressToken")))
                if restart is not None:
                    restart()
            try:
                self._on_notification(method, params)
            except Exception:  # noqa: BLE001 - what js does with a notification cannot end the connection
                logger.exception("MCP notification handler failed for %s", method)

    def _settle(self, message: dict[str, Any]) -> None:
        request_id = message.get("id")
        # js's ids are ints; True and 1.0 would find one too.
        reply = self._pending.pop(request_id, None) if type(request_id) is int else None
        if reply is None or reply.done():
            return
        error = message.get("error")
        if isinstance(error, dict):
            text = error.get("message")
            reply.set_exception(MCPClientError(text if isinstance(text, str) else "Invalid error response"))
        elif "result" in message:
            reply.set_result(message["result"])
        else:
            reply.set_exception(MCPClientError("Response has no result or error"))

    async def _answer(self, request_id: Any, method: Any) -> None:
        """Answer a request of the server's: js serves only `ping`."""
        reply: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id}
        if not isinstance(request_id, (int, str)) or isinstance(request_id, bool):
            reply.update(id=None, error={"code": INVALID_REQUEST, "message": "Invalid request ID"})
        elif method == "ping":
            reply["result"] = {}
        else:
            reply["error"] = {"code": METHOD_NOT_FOUND, "message": f"Method not found: {method}"}
        try:
            await self.transport.send(reply)
        except Exception as exc:  # noqa: BLE001 - the text of a transport failure can carry credentials
            logger.warning("MCP incoming request task failed: %s", type(exc).__name__)


class MCPClient:
    """A server's session. Every request connects first when there is no
    connection, and one that only reads is made again, up to
    ``reconnect_attempts`` times, when the connection drops under it."""

    def __init__(self, connect: Callable[[], Transport], *, on_notification: NotificationSink = lambda method, params: None,
                 reconnect_attempts: int = 3, reconnect_backoff: float = 0.05) -> None:
        self._connect = connect
        self._on_notification = on_notification
        self._reconnect_attempts = reconnect_attempts
        self._reconnect_backoff = reconnect_backoff
        self._initialize_lock = asyncio.Lock()
        self._ready = False
        self._closed = False
        self.connection: Connection | None = None
        # What the server said as it was initialized.
        self.capabilities: dict[str, Any] = {}
        self.instructions = ""

    @property
    def initialized(self) -> bool:
        return self._ready and self.connection is not None and not self.connection.closed

    async def initialize(self, *, timeout: float | None = None) -> None:
        """Connect and do the handshake, unless that is done."""
        async with self._initialize_lock:
            if self.initialized:
                return
            if self._closed:
                raise MCPClientError("MCP client is closed")
            self._ready = False
            connection = self.connection = Connection(self._connect(), self._on_notification)
            try:
                result = await connection.request("initialize", {
                    "protocolVersion": LATEST_PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "js", "version": "0.1.0"},
                }, timeout=timeout)
                self._agree(connection, result)
                await connection.notify("notifications/initialized")
                if connection.closed:
                    raise TransportError("JSON-RPC peer closed")
            except BaseException:
                await connection.close()
                raise
            self._ready = True

    def _agree(self, connection: Connection, result: Any) -> None:
        """Take the server's side of the handshake, or refuse it."""
        if not isinstance(result, dict):
            raise ValueError("initialize result must be an object")
        version = result.get("protocolVersion")
        if version not in SUPPORTED_PROTOCOL_VERSIONS:
            raise MCPClientError(f"server selected unsupported MCP protocol version {version!r}")
        capabilities = result.get("capabilities")
        if not isinstance(capabilities, dict):
            raise ValueError("server capabilities must be an object")
        for name in ("tools", "resources", "prompts"):
            if not isinstance(capabilities.get(name, {}), dict):
                raise ValueError(f"server capability {name!r} must be an object")
        connection.transport.protocol_version = version
        self.capabilities = capabilities
        instructions = result.get("instructions")
        self.instructions = instructions if isinstance(instructions, str) else ""

    async def close(self) -> None:
        self._closed = True
        if self.connection is not None:
            await self.connection.close()

    async def list_tools(self, *, timeout: float | None = None) -> list[dict[str, Any]]:
        return await self._list("tools/list", "tools", "tools", timeout)

    async def list_resources(self, *, timeout: float | None = None) -> list[dict[str, Any]]:
        return await self._list("resources/list", "resources", "resources", timeout)

    async def list_resource_templates(self, *, timeout: float | None = None) -> list[dict[str, Any]]:
        return await self._list("resources/templates/list", "resourceTemplates", "resources", timeout)

    async def list_prompts(self, *, timeout: float | None = None) -> list[dict[str, Any]]:
        return await self._list("prompts/list", "prompts", "prompts", timeout)

    async def call_tool(self, name: str, arguments: Mapping[str, Any], *, timeout: float | None = None) -> dict[str, Any]:
        """The server's result object, its `content` a list of objects."""
        token = f"js-{uuid.uuid4().hex}"
        result = await self._run(
            lambda connection: connection.request(
                "tools/call", {"name": name, "arguments": arguments, "_meta": {"progressToken": token}},
                timeout=timeout, progress_token=token),
            "tools", timeout, repeat=False)
        _objects("tools/call", result, "content")
        return result

    async def read_resource(self, uri: str, *, timeout: float | None = None) -> dict[str, Any]:
        """The server's result object, its `contents` a list of objects."""
        return await self._get("resources/read", {"uri": uri}, "contents", "resources", timeout)

    async def get_prompt(self, name: str, arguments: Mapping[str, str] | None = None, *,
                         timeout: float | None = None) -> dict[str, Any]:
        """The server's result object, its `messages` a list of objects."""
        params = {"name": name} if arguments is None else {"name": name, "arguments": arguments}
        return await self._get("prompts/get", params, "messages", "prompts", timeout)

    async def subscribe_resource(self, uri: str, *, timeout: float | None = None) -> None:
        await self._subscription("resources/subscribe", uri, timeout)

    async def unsubscribe_resource(self, uri: str, *, timeout: float | None = None) -> None:
        await self._subscription("resources/unsubscribe", uri, timeout)

    async def _subscription(self, method: str, uri: str, timeout: float | None) -> None:
        def ask(connection: Connection) -> Awaitable[Any]:
            if not self.capabilities["resources"].get("subscribe", False):
                raise CapabilityError("MCP server does not advertise resource subscriptions")
            return connection.request(method, {"uri": uri}, timeout=timeout)

        await self._run(ask, "resources", timeout, repeat=False)

    async def _get(self, method: str, params: Mapping[str, Any], key: str, capability: str,
                   timeout: float | None) -> dict[str, Any]:
        result = await self._run(lambda connection: connection.request(method, params, timeout=timeout),
                                 capability, timeout)
        _objects(method, result, key)
        return result

    async def _list(self, method: str, key: str, capability: str, timeout: float | None) -> list[dict[str, Any]]:
        async def every_page(connection: Connection) -> list[dict[str, Any]]:
            # A cursor belongs to its connection: a new one starts over.
            items: list[dict[str, Any]] = []
            seen: set[str] = set()
            params: dict[str, str] = {}
            while True:
                result = await connection.request(method, params, timeout=timeout)
                items += _objects(method, result, key)
                cursor = result.get("nextCursor")
                if cursor is None:
                    return items
                if not isinstance(cursor, str) or not cursor or cursor in seen:
                    raise ValueError(f"{method} returned an invalid nextCursor: {cursor!r}")
                seen.add(cursor)
                params = {"cursor": cursor}

        return await self._run(every_page, capability, timeout)

    async def _run[Result](self, ask: Callable[[Connection], Awaitable[Result]], capability: str,
                           timeout: float | None, *, repeat: bool = True) -> Result:
        """What ``ask`` gets from a server that offers ``capability``. A
        connection that drops is made again; ``ask`` runs again on the new
        one only when it is safe to ``repeat``."""
        for attempt in itertools.count():
            asked = False
            try:
                await self.initialize(timeout=timeout)
                if capability not in self.capabilities:
                    raise CapabilityError(f"MCP server does not advertise {capability!r} capability")
                asked = True
                return await ask(self.connection)
            except TransportError:
                if asked:
                    await self.connection.close()
                if attempt >= self._reconnect_attempts or (asked and not repeat):
                    raise
            await asyncio.sleep(self._reconnect_backoff * 2 ** attempt)


def _objects(method: str, result: Any, key: str) -> list[dict[str, Any]]:
    """The list of objects ``result`` holds as ``key``."""
    if not isinstance(result, dict):
        raise ValueError(f"{method} result must be an object")
    items = result.get(key)
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        raise ValueError(f"{method} {key} must be a list of objects")
    return items
