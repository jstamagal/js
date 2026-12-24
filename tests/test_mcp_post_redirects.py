from __future__ import annotations

import asyncio
import json
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from js.mcp.client import TransportError
from js.mcp.transports import StreamableHTTPTransport


@contextmanager
def redirect_server(code, target="/target"):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def handle_message(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            self.server.requests.append((self.command, self.path, dict(self.headers), body))
            if self.path == "/mcp":
                self.send_response(code)
                self.send_header("Location", self.server.target)
                payload = b""
            else:
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                payload = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"method": self.command}}).encode()
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        do_POST = handle_message
        do_GET = handle_message

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.requests = []
    server.target = target
    server.url = f"http://127.0.0.1:{server.server_port}"
    thread = threading.Thread(target=lambda: server.serve_forever(poll_interval=0.01), daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
        assert not thread.is_alive()


@pytest.mark.parametrize("code, method", [(303, "GET"), (307, "POST"), (308, "POST")])
def test_same_origin_redirect_preserves_required_post_semantics(code, method):
    async def scenario():
        with redirect_server(code) as server:
            transport = StreamableHTTPTransport(server.url + "/mcp", headers={"Authorization": "Bearer fixture", "X-Fixture": "kept"})
            message = {"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {"text": "payload"}}
            try:
                await transport.send(message)
                assert await transport.receive() == {"jsonrpc": "2.0", "id": 1, "result": {"method": method}}
            finally:
                await transport.close()
            assert len(server.requests) == 2
            first, redirected = server.requests
            assert first[0] == "POST"
            assert redirected[0] == method
            assert redirected[2]["Authorization"] == "Bearer fixture"
            assert redirected[2]["X-Fixture"] == "kept"
            if method == "POST":
                assert redirected[3] == first[3]
                assert json.loads(redirected[3]) == message
                assert redirected[2]["Content-Type"] == "application/json"
            else:
                assert redirected[3] == b""

    asyncio.run(scenario())


@pytest.mark.parametrize("code", [303, 307, 308])
def test_cross_origin_redirect_never_sends_credentials_or_body_to_other_port(code):
    async def scenario():
        with redirect_server(200) as target, redirect_server(code, target.url + "/target") as source:
            transport = StreamableHTTPTransport(source.url + "/mcp", headers={"Authorization": "Bearer fixture"})
            try:
                with pytest.raises(TransportError):
                    await transport.send({"jsonrpc": "2.0", "id": 1, "method": "ping"})
            finally:
                await transport.close()
            assert len(source.requests) == 1
            assert target.requests == []

    asyncio.run(scenario())


@pytest.mark.parametrize("target, followed", [
    ("http://LOCALHOST:{port}/target", True),
    ("https://localhost:{port}/target", False),
    ("http://127.0.0.1:{port}/target", False),
    ("http://localhost/target", False),
])
def test_the_origin_is_the_scheme_the_host_in_any_case_and_the_port(target, followed):
    async def scenario():
        with redirect_server(307) as server:
            server.target = target.format(port=server.server_port)
            transport = StreamableHTTPTransport(f"http://localhost:{server.server_port}/mcp")
            message = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
            try:
                if followed:
                    await transport.send(message)
                else:
                    with pytest.raises(TransportError, match="HTTP 307"):
                        await transport.send(message)
            finally:
                await transport.close()
            assert len(server.requests) == (2 if followed else 1)

    asyncio.run(scenario())


@pytest.mark.parametrize("code", [307, 308])
def test_post_redirect_loops_remain_bounded(code):
    async def scenario():
        with redirect_server(code, "/mcp") as server:
            transport = StreamableHTTPTransport(server.url + "/mcp")
            try:
                with pytest.raises(TransportError):
                    await transport.send({"jsonrpc": "2.0", "id": 1, "method": "ping"})
            finally:
                await transport.close()
            assert 1 < len(server.requests) <= 11

    asyncio.run(scenario())
