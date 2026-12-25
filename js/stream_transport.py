"""The model request's HTTP layer: response ownership and the network channel.

httpx2 2.12's default response stream closes the pool entry but not its active
byte iterator (pydantic/httpx2#1195). This response-local wrapper closes both.
Recheck the adapter when that upstream iterator ownership is repaired.

The same wrapper sees every response byte: the first one ends the wait
`FirstByteWait` shows, and the network channel reports the handshake. The
channel prints while a sink is installed (the REPL's screen) or, in a turn of
`js -p`, what DEBUG asks for; everywhere else each hook is a no-op.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import time
from collections.abc import (
    AsyncGenerator,
    AsyncIterable,
    AsyncIterator,
    Callable,
    Iterator,
    Mapping,
)
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import httpx2
from httpx2._client import BoundAsyncStream
from httpx2._transports.default import AsyncResponseStream

from . import messages as msgs, network_display, output
from .network_display import Failure, LabelledLine, describe_failure  # noqa: F401 — public failure formatter


@dataclass(frozen=True)
class NetRole:
    """Who is calling: the main turn (label ""), "Subagent N", or "Compacting".
    `status` is the TurnStatus that shows the wait for a first byte. One that
    `retries` says itself what failed."""

    label: str = ""
    agent: str = ""
    status: Any = None
    retries: bool = False


_role: contextvars.ContextVar[NetRole] = contextvars.ContextVar("js_net_role", default=NetRole())
_output: contextvars.ContextVar[Callable | None] = contextvars.ContextVar("js_net_output", default=None)


def set_output(emit: Callable[[int, Any, bool], None]) -> contextvars.Token:
    """Route this turn's network notices to its output sink."""
    return _output.set(emit)


def reset_output(token: contextvars.Token) -> None:
    _output.reset(token)


def set_role(label: str = "", *, agent: str = "", status: Any = None,
             retries: bool = False) -> contextvars.Token:
    """Name the caller of the model requests this task makes from here on.
    `retries` means the caller retries failed requests and says itself what failed."""
    return _role.set(NetRole(label=label, agent=agent, status=status, retries=retries))


def say_or_print(line: str) -> None:
    """A network line that predates the channel: the channel decides while a
    sink is installed; otherwise it prints to stderr."""
    say(line, fallback=True)


def say_for_caller(line: str) -> None:
    """`say`, prefixed with the calling role's label ("Subagent 2: ...")."""
    say(_labelled(_role.get(), line))


def say_or_print_for_caller(line: str) -> None:
    """`say_or_print`, prefixed with the calling role's label: a line about
    something that changed the session, which `js -p` prints too."""
    say_or_print(_labelled(_role.get(), line))


def _labelled(role: NetRole, line: str) -> str:
    if not role.label:
        return line
    return LabelledLine(role.label, line)


def reset_role(token: contextvars.Token) -> None:
    _role.reset(token)


@contextlib.contextmanager
def net_role(label: str = "", *, agent: str = "", status: Any = None) -> Iterator[None]:
    token = set_role(label, agent=agent, status=status)
    try:
        yield
    finally:
        reset_role(token)


def say(line: str, *, debug: bool = False, fallback: bool = False) -> None:
    """Print one network line; one marked `debug` only while DEBUG is on. A
    `said()` entry draws through its own format, which decides whether
    `$BANNER` leads it; plain text through NET_LINE's."""
    emit = _output.get()
    if emit is not None:
        emit(line, debug, fallback)
    else:
        output.emit(output.event("network", line=line, debug=debug, fallback=fallback))


class NetCall:
    """One model request on the network channel. Every hook is safe to call;
    each decides for itself whether it prints."""

    def __init__(self, role: NetRole, url: str, model: str) -> None:
        self._role = role
        self._url = url
        self._model = model
        self._started = time.perf_counter()
        self._connected = False
        self._sent = False
        # A compaction request changes the session; every other request's
        # line is chatter.
        compacting = role.label == msgs.COMPACTING_ROLE.words()
        say(self._connecting_line(), debug=not compacting)

    def _connecting_line(self) -> str:
        label, agent = self._role.label, self._role.agent
        if label == msgs.COMPACTING_ROLE.words():
            return msgs.NET_COMPACTING.said(model=self._model, url=self._url)
        if label:
            entry = msgs.NET_ROLE_CONNECTING_AGENT if agent else msgs.NET_ROLE_CONNECTING
            return entry.said(role=label, url=self._url, agent=agent)
        return msgs.NET_CONNECTING.said(url=self._url)

    def request_sent(self) -> None:
        """The transport is sending the request: the handshake clock starts here,
        after the SDK's own setup."""
        if not self._sent:
            self._sent = True
            self._started = time.perf_counter()

    def connected(self) -> None:
        if self._connected:
            return
        self._connected = True
        ms = int((time.perf_counter() - self._started) * 1000)
        host = urlsplit(self._url).hostname or self._url
        if self._role.label:
            say(msgs.NET_ROLE_CONNECTED.said(role=self._role.label, host=host, ms=ms), debug=True)
        else:
            say(msgs.NET_CONNECTED.said(host=host, ms=ms), debug=True)

    def failed(self, exc: BaseException) -> None:
        if not self._role.retries:
            say(_labelled(self._role, Failure(exc)))

    async def trace(self, event: str, _info: dict[str, Any]) -> None:
        """httpcore2's `trace` request extension: the handshake is the connect."""
        if event in ("connection.start_tls.complete", "connection.connect_tcp.complete"):
            if event.endswith("connect_tcp.complete") and self._url.startswith("https:"):
                return
            self.connected()


class FirstByteWait:
    """The wait from a model request being sent to its first response byte:
    the prefill. The calling role's TurnStatus shows it on the status bar;
    the main turn's also emits a `first_byte_tick` with the seconds waited
    after each second of it and `first_byte_done` when it ends, which count
    it up on stderr under `js -p`."""

    def __init__(self) -> None:
        self._role = _role.get()
        self._started: float | None = None
        self._ticker: Any = None

    def start(self) -> None:
        if self._started is not None:
            return
        self._started = time.monotonic()
        if self._role.status is not None:
            self._role.status.first_byte_wait(self._started)
        if not self._role.label:
            self._ticker = asyncio.get_running_loop().create_task(self._tick())

    async def _tick(self) -> None:
        while True:
            await asyncio.sleep(1.0)
            output.emit(output.event("first_byte_tick", waited=time.monotonic() - (self._started or 0)))

    def end(self) -> None:
        if self._started is None:
            return
        self._started = None
        if self._role.status is not None:
            self._role.status.first_byte_done()
        if self._ticker is not None:
            self._ticker.cancel()
            self._ticker = None
            output.emit(output.event("first_byte_done"))


def begin_call(url: str, model: str) -> NetCall | None:
    """Open the network channel for one model request, or None outside a turn with no sink."""
    if network_display.installed_sink is None and _output.get() is None:
        return None
    return NetCall(_role.get(), url, model)


class _OwnedCoreStream:
    def __init__(self, stream: Any, call: NetCall | None = None,
                 on_bytes: Callable[[], None] | None = None) -> None:
        self._stream = stream
        self._iterator: AsyncIterator[bytes] = aiter(stream)
        self._closed = False
        self._call = call
        self._on_bytes = on_bytes

    def __aiter__(self) -> AsyncIterator[bytes]:
        return self

    async def __anext__(self) -> bytes:
        chunk = await anext(self._iterator)
        if self._on_bytes is not None:
            self._on_bytes()
        if self._call is not None:
            self._call.connected()
        return chunk

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            if isinstance(self._iterator, AsyncGenerator):
                await self._iterator.aclose()
        finally:
            await self._stream.aclose()


# The only headers that go along when a request is redirected to another origin.
_KEPT_AWAY = frozenset({"host", "accept", "accept-encoding", "connection", "content-type", "content-length",
                        "transfer-encoding", "user-agent"})


def stay_home(base_url: Any, headers: Mapping[str, str] | None = None) -> Callable[[Any], Any]:
    """A request hook for the client of ``base_url``: ``headers`` go on every
    request to that origin, over what is there. A request redirected to another
    one loses them, the key and all else of the login's. The same host's https
    in place of its http is the same origin, as httpx has it."""
    home, laid = httpx2.URL(str(base_url)), dict(headers or {})
    named = {name.lower() for name in laid}

    async def settle(request: Any) -> None:
        there = request.url
        if there.origin == home.origin or (
                (home.scheme, home.origin.port) == ("http", 80) and there.origin == home.copy_with(scheme="https", port=443).origin):
            request.headers.update(laid)
            return
        for name in {name for name in request.headers if name not in _KEPT_AWAY or name in named}:
            del request.headers[name]

    return settle


# The hooks of the model request running in this context. A client carries
# one dispatcher per hook kind (`_dispatch`), which runs only these, so model
# calls sharing one client never run each other's hooks.
_call_hooks: contextvars.ContextVar[tuple[tuple, tuple]] = contextvars.ContextVar(
    "js_call_hooks", default=((), ()))


async def _dispatch_request(request: Any) -> None:
    for hook in _call_hooks.get()[0]:
        await hook(request)


async def _dispatch_response(response: Any) -> None:
    for hook in _call_hooks.get()[1]:
        await hook(response)


def _dispatch(client: httpx2.AsyncClient) -> None:
    """Give ``client`` the dispatchers, once."""
    hooks = client.event_hooks
    if _dispatch_request not in hooks["request"]:
        hooks["request"].append(_dispatch_request)
    if _dispatch_response not in hooks["response"]:
        hooks["response"].append(_dispatch_response)


@asynccontextmanager
async def own_responses(client: httpx2.AsyncClient, call: NetCall | None = None,
                        on_request: Callable[[], None] | None = None,
                        on_bytes: Callable[[], None] | None = None,
                        timeout: dict[str, float | None] | None = None,
                        request_hooks: tuple[Callable[[Any], Any], ...] = ()):
    """Close this model request's byte iterators when its stream scope exits.
    With a `call`, its handshake and response bytes feed the network channel.
    `on_request` is called as each request is sent and `on_bytes` for every
    response chunk read. `timeout` replaces those parts of each request's own
    (`connect`, `read`, ...). `request_hooks` run on each request after those.
    Only requests sent from this context see any of it, so one client can
    serve many concurrent model calls."""
    async with AsyncExitStack() as cleanup:

        async def own(response: httpx2.Response) -> None:
            stream: AsyncIterable[bytes] = response.stream
            if isinstance(stream, BoundAsyncStream):
                stream = stream._stream
            if isinstance(stream, AsyncResponseStream):
                wrapper = _OwnedCoreStream(stream._httpcore_stream, call, on_bytes)
                stream._httpcore_stream = wrapper
                cleanup.push_async_callback(wrapper.aclose)

        async def trace(request: httpx2.Request) -> None:
            if timeout is not None:
                request.extensions = {**request.extensions,
                                      "timeout": {**request.extensions.get("timeout", {}), **timeout}}
            if on_request is not None:
                on_request()
            if call is not None:
                call.request_sent()
                request.extensions = {**request.extensions, "trace": call.trace}

        _dispatch(client)
        token = _call_hooks.set(((trace, *request_hooks), (own,)))
        try:
            yield
        finally:
            _call_hooks.reset(token)
