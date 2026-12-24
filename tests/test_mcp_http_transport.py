from __future__ import annotations

import asyncio
import json
import logging
import socket
import threading
import time
from contextlib import contextmanager
from email.message import Message
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from js.mcp.client import (
    LATEST_PROTOCOL_VERSION,
    Connection,
    MCPClient,
    MCPClientError,
    TransportError,
)
from js.mcp.host import MCPHost
from js.mcp.transports import StreamableHTTPTransport
from js.mcp_config import MCPConfiguration, MCPServer

SECRET = "HTTP_AUTH_SENTINEL"
HEADER_SECRET = "HTTP_HEADER_SENTINEL"
SESSION = "session-one"


def run(coro):
    return asyncio.run(coro)


class State:
    def __init__(self):
        self.requests: list[tuple[str, Message, object]] = []
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.notification: dict | None = None
        self.reconnect = False
        self.timeout_reconnect = False
        self.gets = 0
        self.deleted = threading.Event()
        self.delay_post_headers = False
        self.post_started = threading.Event()
        self.release_post = threading.Event()
        self.post_finished = threading.Event()
        self.long_post_followup = False
        self.get_frames: list = []
        self.get_resume: list[str | None] = []
        self.get_times: list[float] = []
        self.gets_done = threading.Event()
        self.get_refused = threading.Event()
        self.post_frame = b""

    def record(self, method, headers, body=None):
        with self.lock:
            self.requests.append((method, headers, body))


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    @property
    def state(self) -> State:
        return self.server.state

    def log_message(self, _format, *_args):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        self.answer(json.loads(self.rfile.read(length)))

    def answer(self, body):
        self.state.record("POST", self.headers, body)
        method = body.get("method")
        if self.state.delay_post_headers:
            self.state.post_started.set()
            self.state.release_post.wait(3)
        if method == "test/http-error":
            self.send_response(503)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if method == "test/protocol-error":
            self._body(200, "application/json", b'{"not":"jsonrpc"}')
            return
        if method == "test/request-202":
            self._body(202, "application/json", b"")
            return
        if method == "test/notification-200" or body.get("id") == "response-200":
            self._body(200, "application/json", b'{"jsonrpc":"2.0","id":null,"result":{}}')
            return
        reply = {"jsonrpc": "2.0", "id": body.get("id"), "result": {"ok": method}}
        encoded = json.dumps(reply).encode()
        if method in {"test/sse", "test/sse-long", "test/sse-invalid"}:
            payload = b"id: post-one\nretry: 5\ndata: " + encoded + b"\n\n"
            if method == "test/sse-invalid":
                payload = b"data: {not-json}\n\n"
            if method == "test/sse-long":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Mcp-Session-Id", SESSION)
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(payload)
                self.wfile.flush()
                if self.state.long_post_followup:
                    self.state.release_post.wait(3)
                    self.wfile.write(b'data: {"jsonrpc":"2.0","method":"still-streaming"}\n\n')
                    self.wfile.flush()
                self.state.stop.wait(3)
            else:
                self._body(200, "text/event-stream; charset=utf-8", payload, session=True)
        elif "id" in body:
            self._body(200, "application/json", encoded, session=True)
        else:
            self._body(202, "application/json", b"", session=True)
        if self.state.delay_post_headers:
            self.state.post_finished.set()

    def do_GET(self):
        self.state.gets += 1
        self.state.record("GET", self.headers)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        if self.state.reconnect and self.state.gets == 1:
            self.wfile.write(b"id: event-one\nretry: 1\ndata: {\"jsonrpc\":\"2.0\",\"method\":\"first\"}\n\n")
            self.wfile.flush()
            return
        if self.state.gets <= self.state.timeout_reconnect:
            self.state.stop.wait(0.2)
            return
        notification = self.state.notification
        if notification is not None:
            payload = json.dumps(notification).encode()
            event_id = b"event-two" if self.state.reconnect else b"notification-one"
            self.wfile.write(b"id: " + event_id + b"\ndata: " + payload + b"\n\n")
            self.wfile.flush()
            self.state.notification = None
        self.state.stop.wait(3)

    def do_DELETE(self):
        self.state.record("DELETE", self.headers)
        self.state.deleted.set()
        self.state.stop.set()
        self._body(204, "application/json", b"")

    def _body(self, status, content_type, body, *, session=False):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if session:
            self.send_header("Mcp-Session-Id", SESSION)
        self.end_headers()
        if body:
            self.wfile.write(body)


@contextmanager
def server(handler=Handler):
    state = State()
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    httpd.state = state
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield state, f"http://127.0.0.1:{httpd.server_port}/mcp"
    finally:
        state.stop.set()
        httpd.shutdown()
        httpd.server_close()
        thread.join(2)


def nothing_still_runs() -> bool:
    return asyncio.all_tasks() == {asyncio.current_task()}


def request(method="test/json", request_id=1):
    return {"jsonrpc": "2.0", "id": request_id, "method": method}


def test_sse_initialization_defers_get_until_protocol_version_is_negotiated():
    negotiated = "2025-03-26"
    early_get = threading.Event()
    get_observed = threading.Event()

    class NegotiatingHandler(Handler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            self.state.record("POST", self.headers, body)
            if body["method"] == "initialize":
                result = {
                    "protocolVersion": negotiated,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "older-server", "version": "1"},
                }
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Connection", "close")
                self.end_headers()
                early_get.wait(0.2)
                payload = {"jsonrpc": "2.0", "id": body["id"], "result": result}
                self.wfile.write(b"data: " + json.dumps(payload).encode() + b"\n\n")
                self.wfile.flush()
            elif self.headers.get("MCP-Protocol-Version") != negotiated:
                self._body(400, "application/json", b"")
            elif body["method"] == "notifications/initialized":
                self._body(202, "application/json", b"")
            else:
                payload = {"jsonrpc": "2.0", "id": body["id"], "result": {"tools": []}}
                self._body(200, "application/json", json.dumps(payload).encode())

        def do_GET(self):
            self.state.record("GET", self.headers)
            if self.headers.get("MCP-Protocol-Version") != negotiated:
                early_get.set()
                self._body(400, "application/json", b"")
            else:
                self._body(405, "application/json", b"")
            get_observed.set()

    async def scenario(url):
        client = MCPClient(lambda: StreamableHTTPTransport(url, reconnect_attempts=0))
        try:
            await client.initialize(timeout=1)
            assert await client.list_tools(timeout=1) == []
            assert await asyncio.to_thread(get_observed.wait, 1)
        finally:
            await client.close()

    with server(NegotiatingHandler) as (state, url):
        run(scenario(url))
        assert not early_get.is_set()
        gets = [headers for method, headers, _body in state.requests if method == "GET"]
        assert gets and all(headers["Mcp-Protocol-Version"] == negotiated for headers in gets)


def test_json_and_sse_post_replies_carry_the_session():
    async def scenario(url):
        transport = StreamableHTTPTransport(url)
        await transport.send(request())
        assert await transport.receive() == {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {"ok": "test/json"},
        }
        await transport.send(request("test/sse", 2))
        assert (await transport.receive())["id"] == 2
        await transport.close()

    with server() as (state, url):
        run(scenario(url))
        posts = [entry for entry in state.requests if entry[0] == "POST"]
        first_headers = posts[0][1]
        second_headers = posts[1][1]
        assert first_headers["Accept"] == "application/json, text/event-stream"
        assert first_headers["Content-Type"] == "application/json"
        assert first_headers["Mcp-Protocol-Version"] == LATEST_PROTOCOL_VERSION
        assert "Mcp-Session-Id" not in first_headers
        assert second_headers["Mcp-Session-Id"] == SESSION


def test_long_lived_sse_post_returns_without_waiting_for_stream_eof():
    async def scenario(url):
        transport = StreamableHTTPTransport(url)
        await asyncio.wait_for(transport.send(request("test/sse-long")), 0.5)
        assert (await asyncio.wait_for(transport.receive(), 0.5))["id"] == 1
        await asyncio.wait_for(transport.close(), 1)

    with server() as (_state, url):
        run(scenario(url))


def test_get_delivers_notification_and_delete_shuts_down_issued_session():
    async def scenario(url):
        transport = StreamableHTTPTransport(url)
        await transport.send(request())
        await transport.receive()
        notification = await asyncio.wait_for(transport.receive(), 1)
        assert notification["method"] == "notifications/tools/list_changed"
        await transport.close()

    with server() as (state, url):
        state.notification = {
            "jsonrpc": "2.0",
            "method": "notifications/tools/list_changed",
            "params": {},
        }
        run(scenario(url))
        assert state.deleted.wait(1)
        gets = [entry for entry in state.requests if entry[0] == "GET"]
        deletes = [entry for entry in state.requests if entry[0] == "DELETE"]
        assert gets[0][1]["Mcp-Session-Id"] == SESSION
        assert deletes[0][1]["Mcp-Session-Id"] == SESSION


def test_notification_stream_reconnects_with_last_event_id():
    async def scenario(url):
        transport = StreamableHTTPTransport(url, reconnect_backoff=0, reconnect_attempts=2)
        await transport.send(request())
        await transport.receive()
        assert (await asyncio.wait_for(transport.receive(), 1))["method"] == "first"
        assert (await asyncio.wait_for(transport.receive(), 1))["method"] == "after-reconnect"
        await transport.close()

    with server() as (state, url):
        state.reconnect = True
        state.notification = {"jsonrpc": "2.0", "method": "after-reconnect"}
        run(scenario(url))
        gets = [entry for entry in state.requests if entry[0] == "GET"]
        assert len(gets) >= 2
        assert gets[1][1]["Last-Event-Id"] == "event-one"


class RefusingGetHandler(Handler):
    def do_GET(self):
        self.state.gets += 1
        self.state.record("GET", self.headers)
        self.send_response(404)
        self.send_header("Content-Length", "0")
        self.end_headers()
        self.state.get_refused.set()


def test_notification_stream_failure_does_not_tear_down_the_connection():
    async def scenario(state, url):
        transport = StreamableHTTPTransport(url, reconnect_backoff=0, reconnect_attempts=2)
        await transport.send(request())
        assert (await asyncio.wait_for(transport.receive(), 1))["result"] == {"ok": "test/json"}
        assert await asyncio.to_thread(state.get_refused.wait, 1)
        await transport.send(request("test/json", 2))
        assert (await asyncio.wait_for(transport.receive(), 1))["result"] == {"ok": "test/json"}
        await transport.close()

    with server(handler=RefusingGetHandler) as (state, url):
        run(scenario(state, url))


def test_idle_notification_stream_timeout_reconnects():
    async def scenario(url):
        transport = StreamableHTTPTransport(
            url, timeout=0.05, reconnect_backoff=0, reconnect_attempts=2
        )
        await transport.send(request())
        await transport.receive()
        assert (await asyncio.wait_for(transport.receive(), 1))["method"] == "after-timeout"
        await transport.close()

    with server() as (state, url):
        state.timeout_reconnect = True
        state.notification = {"jsonrpc": "2.0", "method": "after-timeout"}
        run(scenario(url))
        assert state.gets >= 2


@pytest.mark.parametrize(
    "message",
    [
        request("test/request-202"),
        {"jsonrpc": "2.0", "method": "test/notification-200"},
        {"jsonrpc": "2.0", "id": "response-200", "result": {}},
    ],
)
def test_post_rejects_status_semantics_mismatches(message):
    async def scenario(url):
        transport = StreamableHTTPTransport(url)
        with pytest.raises(TransportError, match="invalid response"):
            await transport.send(message)
        await transport.close()

    with server() as (_state, url):
        run(scenario(url))


def test_invalid_sse_post_event_reports_safe_protocol_failure():
    async def scenario(url):
        transport = StreamableHTTPTransport(
            url,
            headers={"Authorization": f"Bearer {SECRET}", "X-Private": HEADER_SECRET},
        )
        await transport.send(request("test/sse-invalid"))
        with pytest.raises(TransportError, match="invalid protocol JSON") as caught:
            await asyncio.wait_for(transport.receive(), 1)
        assert SECRET not in str(caught.value)
        assert HEADER_SECRET not in str(caught.value)
        await transport.close()

    with server() as (_state, url):
        run(scenario(url))


@pytest.mark.parametrize(
    ("method", "match"),
    [("test/http-error", "HTTP 503"), ("test/protocol-error", "invalid protocol JSON")],
)
def test_http_and_protocol_failures_are_safe(method, match, caplog):
    async def scenario(url):
        transport = StreamableHTTPTransport(
            url,
            headers={"Authorization": f"Bearer {SECRET}", "X-Private": HEADER_SECRET},
        )
        with pytest.raises(TransportError, match=match) as caught:
            await transport.send(request(method))
        assert SECRET not in str(caught.value)
        assert HEADER_SECRET not in str(caught.value)
        await transport.close()

    with server() as (_state, url), caplog.at_level(logging.DEBUG):
        run(scenario(url))
    assert SECRET not in caplog.text
    assert HEADER_SECRET not in caplog.text


def test_cancelling_and_closing_a_post_that_waits_for_its_headers_leaves_nothing():
    async def scenario(state, url):
        transport = StreamableHTTPTransport(url, timeout=1)
        sending = asyncio.create_task(transport.send(request()))
        assert await asyncio.to_thread(state.post_started.wait, 1)
        sending.cancel()
        closing = asyncio.create_task(transport.close())
        with pytest.raises(asyncio.CancelledError):
            await sending
        # close() does not wait out the header-blocked POST, and leaves
        # nothing running.
        await asyncio.wait_for(closing, 0.5)
        assert nothing_still_runs()
        state.release_post.set()

    with server() as (state, url):
        state.delay_post_headers = True
        run(scenario(state, url))


def test_request_deadline_does_not_wait_for_http_dns_cleanup(monkeypatch):
    entered = threading.Event()
    release = threading.Event()

    def blocked_dns(*_args, **_kwargs):
        entered.set()
        release.wait(3)
        raise socket.gaierror("controlled DNS failure")

    monkeypatch.setattr(socket, "getaddrinfo", blocked_dns)

    async def drive():
        transport = StreamableHTTPTransport("http://named.invalid/mcp", timeout=1)
        peer = Connection(transport, lambda method, params: None)
        task = asyncio.create_task(peer.request("slow", {}, timeout=0.01))
        try:
            assert await asyncio.to_thread(entered.wait, 1)
            done, _pending = await asyncio.wait({task}, timeout=0.3)
            assert task in done
            with pytest.raises(MCPClientError, match="timed out"):
                await task
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)
            await peer.close()
        assert nothing_still_runs()

    run(drive())


def test_cancellation_and_close_unblock_long_lived_get():
    async def scenario(url):
        transport = StreamableHTTPTransport(url)
        await transport.send(request())
        await transport.receive()
        receive = asyncio.create_task(transport.receive())
        await asyncio.sleep(0.05)
        receive.cancel()
        with pytest.raises(asyncio.CancelledError):
            await receive
        await asyncio.wait_for(transport.close(), 1)

    with server() as (_state, url):
        run(scenario(url))


def test_close_unblocks_send_still_waiting_for_response_headers():
    async def drive():
        import contextlib
        import socket as socketlib
        import time

        listener = socketlib.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        accepted = []

        def serve():
            with contextlib.suppress(Exception):
                conn, _ = listener.accept()
                accepted.append(conn)
                conn.recv(65536)  # swallow the request, never send headers

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        transport = StreamableHTTPTransport(
            f"http://127.0.0.1:{port}/mcp", name="hung", timeout=30.0
        )
        send_task = asyncio.create_task(transport.send(request()))
        deadline = time.monotonic() + 5
        while not accepted and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        assert accepted, "server never accepted the connection"
        await asyncio.sleep(0.05)
        started = time.monotonic()
        await asyncio.wait_for(transport.close(), 5)
        assert time.monotonic() - started < 3, "close blocked on the header wait"
        with pytest.raises((TransportError, asyncio.CancelledError)):
            await asyncio.wait_for(send_task, 5)
        for conn in accepted:
            with contextlib.suppress(Exception):
                conn.close()
        listener.close()

    run(drive())


def test_close_unblocks_https_operation_stalled_in_tls_handshake():
    async def drive():
        import contextlib
        import socket as socketlib
        import time

        listener = socketlib.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        accepted = []

        def serve():
            with contextlib.suppress(Exception):
                conn, _ = listener.accept()
                accepted.append(conn)
                conn.recv(65536)  # swallow ClientHello, never answer

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        transport = StreamableHTTPTransport(
            f"https://127.0.0.1:{port}/mcp", name="tls-hang", timeout=30.0
        )
        send_task = asyncio.create_task(transport.send(request()))
        deadline = time.monotonic() + 5
        while not accepted and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        assert accepted, "server never accepted the TLS connection"
        await asyncio.sleep(0.05)
        started = time.monotonic()
        await asyncio.wait_for(transport.close(), 5)
        assert time.monotonic() - started < 3, "close blocked on the TLS handshake"
        with pytest.raises((TransportError, asyncio.CancelledError)):
            await asyncio.wait_for(send_task, 5)
        for conn in accepted:
            with contextlib.suppress(Exception):
                conn.close()
        listener.close()

    run(drive())


class ScriptedHandler(Handler):
    """Each GET serves the next of state.get_frames, then 405 ends the stream.

    A frame is bytes, or a list of bytes written and flushed one by one and
    what the handler waits for between them: a threading.Event, or seconds. A ``test/sse-script``
    POST answers with state.post_frame followed by its reply event.
    """

    def answer(self, body):
        if body.get("method") != "test/sse-script":
            return super().answer(body)
        self.state.record("POST", self.headers, body)
        reply = json.dumps({"jsonrpc": "2.0", "id": body["id"], "result": {"ok": "script"}}).encode()
        self._body(200, "text/event-stream", self.state.post_frame + b"data: " + reply + b"\n\n")

    def do_GET(self):
        state = self.state
        with state.lock:
            index = len(state.get_times)
            state.get_times.append(time.monotonic())
            state.get_resume.append(self.headers.get("Last-Event-ID"))
        if index >= len(state.get_frames):
            self._body(405, "application/json", b"")
            state.gets_done.set()
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        frame = state.get_frames[index]
        for part in frame if isinstance(frame, list) else [frame]:
            if isinstance(part, threading.Event):
                part.wait(3)
            elif isinstance(part, float):
                time.sleep(part)
            else:
                self.wfile.write(part)
                self.wfile.flush()


@contextmanager
def scripted(*get_frames, post_frame=b""):
    with server(ScriptedHandler) as (state, url):
        state.get_frames = list(get_frames)
        state.post_frame = post_frame
        yield state, url


async def open_get_stream(url, **options):
    """A transport past its first request, its notification stream started."""
    transport = StreamableHTTPTransport(url, **{"reconnect_backoff": 0, "reconnect_attempts": 0, **options})
    await transport.send(request())
    assert (await asyncio.wait_for(transport.receive(), 1))["id"] == 1
    return transport


async def finish_get_stream(transport, state):
    """Wait until every scripted GET was served, then show nothing else arrived."""
    assert await asyncio.to_thread(state.gets_done.wait, 5), "the GET stream never finished"
    await transport.send(request("test/json", "after"))
    assert (await asyncio.wait_for(transport.receive(), 1))["id"] == "after"
    await transport.close()


def test_sse_id_commits_only_at_event_boundary_and_eof_discards_partial():
    complete = b'id: one\ndata: {"jsonrpc":"2.0","method":"a"}\n\n'
    partial = b'id: lost\ndata: {"jsonrpc":"2.0","method":"b"}\n'  # no boundary

    async def scenario(state, url):
        transport = await open_get_stream(url)
        assert (await asyncio.wait_for(transport.receive(), 1))["method"] == "a"
        await finish_get_stream(transport, state)

    with scripted([complete, partial]) as (state, url):
        run(scenario(state, url))
        assert state.get_resume == [None, "one"]


def test_sse_grammar_cr_terminators_bom_and_empty_id_reset():
    # Lone-CR terminated stream with a leading BOM.
    cr_stream = b'\xef\xbb\xbfid: cr-one\rdata: {"jsonrpc":"2.0","method":"a"}\r\r'
    # A completed empty id resets resume state to the empty string.
    reset_stream = b"id\ndata: {\"jsonrpc\":\"2.0\",\"method\":\"b\"}\n\n"
    # Non-digit retry values are ignored per the grammar.
    retry_stream = b"retry: 250\nretry: -5\nretry: x\n\n"

    async def scenario(state, url):
        transport = await open_get_stream(url)
        assert (await asyncio.wait_for(transport.receive(), 1))["method"] == "a"
        assert (await asyncio.wait_for(transport.receive(), 1))["method"] == "b"
        await finish_get_stream(transport, state)

    with scripted(cr_stream, reset_stream, retry_stream) as (state, url):
        run(scenario(state, url))
        # An empty committed id omits the header on the next GET.
        assert state.get_resume == [None, "cr-one", None, None]
        assert state.get_times[3] - state.get_times[2] >= 0.25


def test_lone_cr_events_deliver_promptly_on_a_live_stream():
    first_delivered = threading.Event()
    second_delivered = threading.Event()
    live = [
        b'id: live\rdata: {"jsonrpc":"2.0","method":"a"}\r\r',
        first_delivered,
        b'data: {"jsonrpc":"2.0","method":"b"}\r\r',
        second_delivered,
    ]

    async def scenario(state, url):
        transport = await open_get_stream(url)
        # Each event arrives while the server holds the stream open: no
        # waiting for an LF or for EOF.
        assert (await asyncio.wait_for(transport.receive(), 1))["method"] == "a"
        first_delivered.set()
        assert (await asyncio.wait_for(transport.receive(), 1))["method"] == "b"
        second_delivered.set()
        await finish_get_stream(transport, state)

    with scripted(live) as (state, url):
        run(scenario(state, url))
        assert state.get_resume == [None, "live"]


def test_crlf_and_bom_split_across_network_reads():
    pause = 0.03  # long enough for the parts to arrive one by one
    parts = [b"\xef", pause, b'\xbb\xbfdata: {"jsonrpc":"2.0","method":"x"}\r', pause, b"\n\r", pause, b"\n", pause]

    async def scenario(state, url):
        transport = await open_get_stream(url)
        assert (await asyncio.wait_for(transport.receive(), 1))["method"] == "x"
        await finish_get_stream(transport, state)

    with scripted(parts) as (state, url):
        run(scenario(state, url))


def test_a_server_without_a_notification_stream_is_asked_for_it_once():
    async def scenario(state, url):
        transport = await open_get_stream(url)
        assert await asyncio.to_thread(state.gets_done.wait, 1)
        for number in range(3):
            await transport.send(request("test/json", f"later-{number}"))
            assert (await asyncio.wait_for(transport.receive(), 1))["id"] == f"later-{number}"
        await transport.close()

    with scripted() as (state, url):  # its first GET is answered 405
        run(scenario(state, url))
        assert len(state.get_times) == 1


@pytest.mark.parametrize("reports, answered", [(8, True), (0, False)])
def test_a_progress_report_restarts_the_requests_clock(reports, answered):
    class Working(Handler):
        """Answers a tool call after 0.4 s, reporting progress on the way."""

        def answer(self, body):
            if body["method"] != "tools/call":
                result = {"protocolVersion": LATEST_PROTOCOL_VERSION, "capabilities": {"tools": {}}, "serverInfo": {}}
                payload = json.dumps({"jsonrpc": "2.0", "id": body.get("id"), "result": result}).encode()
                self._body(200 if "id" in body else 202, "application/json", payload if "id" in body else b"")
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Connection", "close")
            self.end_headers()
            token = body["params"]["_meta"]["progressToken"]
            progress = {"jsonrpc": "2.0", "method": "notifications/progress",
                        "params": {"progressToken": token, "progress": 1}}
            reply = {"jsonrpc": "2.0", "id": body["id"], "result": {"content": []}}
            for message in [progress] * reports + [reply]:
                time.sleep(0.4 if message is reply and not reports else 0.05)
                self.wfile.write(b"data: " + json.dumps(message).encode() + b"\n\n")
                self.wfile.flush()

        def do_GET(self):
            self._body(405, "application/json", b"")

    async def scenario(url):
        client = MCPClient(lambda: StreamableHTTPTransport(url, timeout=0.2))
        await client.initialize()
        try:
            if answered:
                assert await client.call_tool("slow", {}, timeout=0.2) == {"content": []}
            else:
                with pytest.raises(MCPClientError, match="went 0.2 s without a response or progress report"):
                    await client.call_tool("slow", {}, timeout=0.2)
        finally:
            await client.close()

    with server(Working) as (_state, url):
        run(scenario(url))


@pytest.mark.parametrize("mcp_timeout, sent", [(0.05, False), (5, True)])
def test_mcp_timeout_bounds_a_message_no_request_clock_does(mcp_timeout, sent):
    async def scenario(state, url):
        transports = []

        class Client(MCPClient):
            async def initialize(self, *, timeout=None):
                transports.append(self._connect())
                raise MCPClientError("only the transport is of interest")

        configured = MCPServer("s", "s", "http", url=url)
        await MCPHost(MCPConfiguration((configured,), mcp_timeout), client_factory=Client).discover()
        [transport] = transports
        asyncio.get_running_loop().call_later(0.2, state.release_post.set)
        notification = {"jsonrpc": "2.0", "method": "notifications/initialized"}
        if sent:
            await transport.send(notification)
        else:
            with pytest.raises(TransportError):
                await transport.send(notification)
        await transport.close()

    with server() as (state, url):
        state.delay_post_headers = True
        run(scenario(state, url))
