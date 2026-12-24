from __future__ import annotations

import asyncio

import pytest

from js.mcp.client import (
    LATEST_PROTOCOL_VERSION,
    SUPPORTED_PROTOCOL_VERSIONS,
    Connection,
    MCPClient,
    MCPClientError,
    TransportError,
)


class FakeTransport:
    def __init__(self):
        self.incoming = asyncio.Queue()
        self.sent = asyncio.Queue()
        self.messages = []
        self.close_calls = 0

    async def send(self, message):
        self.messages.append(message)
        await self.sent.put(message)

    async def receive(self):
        return await self.incoming.get()

    async def close(self):
        self.close_calls += 1

    def output_tail(self):
        return ""

    async def server_send(self, message):
        await self.incoming.put(message)

    async def next_sent(self):
        return await asyncio.wait_for(self.sent.get(), 1)

    async def eof(self):
        await self.incoming.put(None)


async def make_peer(on_notification=lambda method, params: None):
    transport = FakeTransport()
    return Connection(transport, on_notification), transport


def test_initialize_orders_handshake_and_advertises_only_implemented_capabilities():
    async def drive():
        transport = FakeTransport()
        client = MCPClient(lambda: transport)

        task = asyncio.create_task(client.initialize())
        initialize = await transport.next_sent()
        client_info = initialize["params"]["clientInfo"]
        assert client_info["name"] and isinstance(client_info["version"], str) and client_info["version"]
        assert initialize == {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": LATEST_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": client_info,
            },
        }
        assert transport.messages == [initialize]

        await transport.server_send(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "result": {
                    "protocolVersion": LATEST_PROTOCOL_VERSION,
                    "capabilities": {"tools": {"listChanged": True}},
                    "serverInfo": {"name": "fake", "version": "1"},
                },
            }
        )
        await task
        initialized = await transport.next_sent()
        assert initialized == {"jsonrpc": "2.0", "method": "notifications/initialized"}
        assert client.capabilities == {"tools": {"listChanged": True}}
        await client.close()
        await client.close()
        assert transport.close_calls == 1

    asyncio.run(drive())


def test_server_ping_during_initialization_receives_success():
    async def drive():
        transport = FakeTransport()
        client = MCPClient(lambda: transport)
        initializing = asyncio.create_task(client.initialize())
        try:
            initialize = await transport.next_sent()
            await transport.server_send({"jsonrpc": "2.0", "id": "heartbeat", "method": "ping"})
            assert await transport.next_sent() == {
                "jsonrpc": "2.0", "id": "heartbeat", "result": {},
            }
            await transport.server_send({
                "jsonrpc": "2.0", "id": initialize["id"], "result": {
                    "protocolVersion": LATEST_PROTOCOL_VERSION,
                    "capabilities": {}, "serverInfo": {"name": "alive", "version": "1"},
                },
            })
            await initializing
            assert client.initialized
        finally:
            initializing.cancel()
            await asyncio.gather(initializing, return_exceptions=True)
            await client.close()

    asyncio.run(drive())


def test_close_during_handshake_prevents_initialize_result_publication():
    async def drive():
        class PausedInitializedTransport(FakeTransport):
            def __init__(self):
                super().__init__()
                self.initialized_started = asyncio.Event()
                self.release_initialized = asyncio.Event()

            async def send(self, message):
                if message.get("method") == "notifications/initialized":
                    self.initialized_started.set()
                    await self.release_initialized.wait()
                await super().send(message)

        transport = PausedInitializedTransport()
        client = MCPClient(lambda: transport)
        initialize_task = asyncio.create_task(client.initialize())
        request = await transport.next_sent()
        await transport.server_send(
            {
                "jsonrpc": "2.0",
                "id": request["id"],
                "result": {
                    "protocolVersion": LATEST_PROTOCOL_VERSION,
                    "capabilities": {},
                    "serverInfo": {"name": "fake", "version": "1"},
                },
            }
        )
        await transport.initialized_started.wait()

        await client.close()
        transport.release_initialized.set()

        with pytest.raises(MCPClientError):
            await initialize_task
        assert transport.close_calls == 1
        assert not client.initialized

    asyncio.run(drive())


def test_initialize_rejects_unsupported_version_and_invalid_capabilities():
    async def attempt(result, error):
        transport = FakeTransport()
        client = MCPClient(lambda: transport)
        task = asyncio.create_task(client.initialize())
        request = await transport.next_sent()
        await transport.server_send({"jsonrpc": "2.0", "id": request["id"], "result": result})
        with pytest.raises(error):
            await task
        assert not client.initialized
        assert not any(m.get("method") == "notifications/initialized" for m in transport.messages)
        assert transport.close_calls == 1

    async def drive():
        base = {
            "protocolVersion": LATEST_PROTOCOL_VERSION,
            "capabilities": {},
            "serverInfo": {"name": "fake", "version": "1"},
        }
        await attempt({**base, "protocolVersion": "2099-01-01"}, MCPClientError)
        await attempt({**base, "capabilities": {"tools": True}}, ValueError)

    asyncio.run(drive())


@pytest.mark.parametrize("version", ("2024-11-05", "2025-03-26", "2025-06-18"))
def test_initialize_accepts_each_supported_protocol_version(version):
    assert version in SUPPORTED_PROTOCOL_VERSIONS
    async def drive():
        transport = FakeTransport()
        client = MCPClient(lambda: transport)
        task = asyncio.create_task(client.initialize())
        request = await transport.next_sent()
        await transport.server_send({
            "jsonrpc": "2.0",
            "id": request["id"],
            "result": {
                "protocolVersion": version,
                "capabilities": {},
                "serverInfo": {"name": "compatible", "version": "1"},
            },
        })

        await task

        # Later messages carry it: the HTTP transport's version header.
        assert transport.protocol_version == version
        assert client.initialized
        await client.close()

    asyncio.run(drive())


def test_concurrent_requests_correlate_out_of_order_replies():
    async def drive():
        peer, transport = await make_peer()
        first = asyncio.create_task(peer.request("one", {"value": 1}))
        second = asyncio.create_task(peer.request("two", {"value": 2}))
        sent = [await transport.next_sent(), await transport.next_sent()]
        by_method = {message["method"]: message for message in sent}

        await transport.server_send(
            {"jsonrpc": "2.0", "id": by_method["two"]["id"], "result": "second"}
        )
        await transport.server_send(
            {"jsonrpc": "2.0", "id": by_method["one"]["id"], "result": "first"}
        )
        assert await asyncio.gather(first, second) == ["first", "second"]
        await peer.close()

    asyncio.run(drive())


def test_a_remote_error_fails_its_request_with_the_servers_words():
    async def drive():
        peer, transport = await make_peer()
        task = asyncio.create_task(peer.request("tools/call", {}))
        request = await transport.next_sent()
        await transport.server_send(
            {"jsonrpc": "2.0", "id": request["id"], "error": {"code": -32099, "message": "broken", "data": None}}
        )
        with pytest.raises(MCPClientError) as caught:
            await task
        assert str(caught.value) == "broken"
        assert not isinstance(caught.value, TransportError)
        await peer.close()

    asyncio.run(drive())


def test_notifications_arrive_in_order_past_a_handler_that_fails(caplog):
    async def drive():
        seen = []

        def note(method, params):
            seen.append((method, params))
            if params.get("sequence") == 1:
                raise RuntimeError("callback broke")

        peer, transport = await make_peer(note)
        for sequence in (1, 2):
            await transport.server_send({"jsonrpc": "2.0", "method": "note", "params": {"sequence": sequence}})
        await transport.server_send({"jsonrpc": "2.0", "id": "barrier", "method": "ping"})
        assert (await transport.next_sent())["id"] == "barrier"
        assert seen == [("note", {"sequence": 1}), ("note", {"sequence": 2})]
        assert not peer.closed
        assert "callback broke" in caplog.text
        await peer.close()

    asyncio.run(drive())


@pytest.mark.parametrize("cancel_kind", ["timeout", "task"])
def test_timeout_and_local_cancellation_notify_remote_peer(cancel_kind):
    async def drive():
        peer, transport = await make_peer()
        if cancel_kind == "timeout":
            task = asyncio.create_task(peer.request("slow", {}, timeout=0.01))
            request = await transport.next_sent()
            with pytest.raises(MCPClientError):
                await task
        else:
            task = asyncio.create_task(peer.request("slow", {}))
            request = await transport.next_sent()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        cancelled = await transport.next_sent()
        cancelled["params"].pop("reason", None)  # optional, and free text
        assert cancelled == {
            "jsonrpc": "2.0",
            "method": "notifications/cancelled",
            "params": {"requestId": request["id"]},
        }
        await peer.close()

    asyncio.run(drive())


def test_eof_fails_pending_requests_and_shutdown_is_idempotent():
    async def drive():
        peer, transport = await make_peer()
        pending = asyncio.create_task(peer.request("never", {}))
        await transport.next_sent()
        await transport.eof()
        with pytest.raises(TransportError):
            await pending
        assert peer.closed
        await peer.close()
        await peer.close()
        assert transport.close_calls == 1

    asyncio.run(drive())


def test_failed_result_send_is_retrieved_and_logged_without_exception_text(caplog):
    async def drive():
        transport = FakeTransport()
        sentinel = "Bearer sk-super-secret-token"

        original_send = transport.send

        async def send(message):
            if message.get("id") == "srv-1" and ("result" in message or "error" in message):
                raise ConnectionError(f"send failed: {sentinel}")
            await original_send(message)

        transport.send = send
        peer = Connection(transport, lambda method, params: None)

        unretrieved = []
        loop = asyncio.get_running_loop()
        loop.set_exception_handler(lambda _loop, ctx: unretrieved.append(ctx))

        await transport.server_send({"jsonrpc": "2.0", "id": "srv-1", "method": "ping"})

        def failure_logged():
            return any("ConnectionError" in record.getMessage() for record in caplog.records)

        for _ in range(1000):
            if failure_logged():
                break
            await asyncio.sleep(0)
        assert failure_logged(), "the failed request task was never settled"
        await peer.close()
        # Force any pending unretrieved-task diagnostics to surface now.
        import gc

        gc.collect()
        await asyncio.sleep(0)
        return unretrieved, sentinel

    with caplog.at_level("WARNING", logger="js.mcp.client"):
        unretrieved, sentinel = asyncio.run(drive())
    assert unretrieved == []
    assert any("ConnectionError" in record.getMessage() for record in caplog.records)
    assert all(sentinel not in record.getMessage() for record in caplog.records)
