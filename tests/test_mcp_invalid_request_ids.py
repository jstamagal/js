from __future__ import annotations

import asyncio

import pytest
from test_mcp_protocol import FakeTransport

from js.mcp.client import INVALID_REQUEST, METHOD_NOT_FOUND, Connection

INVALID_IDS = [None, 1.5, 1.0, True, False, [], {}, [1], {"value": 1}]


@pytest.mark.parametrize("request_id", INVALID_IDS)
@pytest.mark.parametrize("params", [{}, []])
def test_invalid_request_id_gets_null_error_and_peer_handles_next_request(request_id, params):
    async def scenario():
        transport = FakeTransport()
        peer = Connection(transport, lambda method, params: None)
        try:
            await transport.server_send({"jsonrpc": "2.0", "id": request_id, "method": "ping", "params": params})
            response = await transport.next_sent()
            assert response["id"] is None
            assert response["error"]["code"] == INVALID_REQUEST
            await transport.server_send({"jsonrpc": "2.0", "id": "valid", "method": "ping"})
            assert await transport.next_sent() == {"jsonrpc": "2.0", "id": "valid", "result": {}}
            assert not peer.closed
        finally:
            await peer.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("response_id", INVALID_IDS)
def test_invalid_response_id_cannot_close_peer_or_match_pending_request(response_id):
    async def scenario():
        transport = FakeTransport()
        peer = Connection(transport, lambda method, params: None)
        request = asyncio.create_task(peer.request("ping", {}, timeout=1))
        try:
            sent = await transport.next_sent()
            await transport.server_send({"jsonrpc": "2.0", "id": response_id, "result": "malformed"})
            await transport.server_send({"jsonrpc": "2.0", "id": sent["id"], "result": "valid"})
            assert await request == "valid"
            assert not peer.closed
        finally:
            await peer.close()
            await asyncio.gather(request, return_exceptions=True)

    asyncio.run(scenario())


@pytest.mark.parametrize("request_id", [0, "", "text", -1])
def test_valid_ids_and_notifications_keep_existing_semantics(request_id):
    async def scenario():
        transport = FakeTransport()
        seen = asyncio.Event()
        peer = Connection(transport, lambda _method, _params: seen.set())
        try:
            await transport.server_send({"jsonrpc": "2.0", "method": "note"})
            await asyncio.wait_for(seen.wait(), 1)
            assert transport.messages == []
            await transport.server_send({"jsonrpc": "2.0", "method": "ping", "id": request_id})
            assert await transport.next_sent() == {"jsonrpc": "2.0", "id": request_id, "result": {}}
            await transport.server_send({"jsonrpc": "2.0", "method": "sampling/createMessage", "id": request_id})
            refused = await transport.next_sent()
            assert refused["id"] == request_id and refused["error"]["code"] == METHOD_NOT_FOUND
        finally:
            await peer.close()

    asyncio.run(scenario())
