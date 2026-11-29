from __future__ import annotations

import asyncio

import pytest
from test_mcp_runtime import FakeClient

from js.mcp.client import MCPClientError
from js.mcp.host import MCPHost
from js.mcp_config import MCPConfiguration, MCPPolicy, MCPServer


def configuration():
    return MCPConfiguration((MCPServer("fixture", "fixture", "stdio", command="fixture"),), MCPPolicy())


@pytest.mark.parametrize("operation", ["discover", "refresh", "before_model_call", "ensure_server"])
def test_terminal_closed_host_never_reconnects(operation):
    async def scenario():
        clients = []

        def factory(*args, **kwargs):
            client = FakeClient(*args, **kwargs)
            clients.append(client)
            return client

        host = MCPHost(configuration(), client_factory=factory)
        await host.discover()
        await host.close()
        before = len(clients)
        host._dirty["fixture"] = {"tools"}
        with pytest.raises(MCPClientError):
            if operation == "ensure_server":
                await host._ensure_server(host.config.servers[0])
            else:
                await getattr(host, operation)()
        await host.close()
        assert len(clients) == before
        assert all(client.closed for client in clients)
        assert host.clients == {}

    asyncio.run(scenario())


@pytest.mark.parametrize("operation", ["ensure_server", "discover"])
def test_client_finishing_initialization_after_close_is_closed_again(operation):
    async def scenario():
        started = asyncio.Event()
        release = asyncio.Event()
        clients = []

        class DelayedClient(FakeClient):
            async def initialize(self, **_kwargs):
                started.set()
                await release.wait()
                self.initialized = True
                self.closed = False

        def factory(*args, **kwargs):
            client = DelayedClient(*args, **kwargs)
            clients.append(client)
            return client

        host = MCPHost(configuration(), client_factory=factory)
        opening = asyncio.create_task(
            host._ensure_server(host.config.servers[0]) if operation == "ensure_server" else host.discover()
        )
        try:
            await asyncio.wait_for(started.wait(), 1)
            await host.close()
            release.set()
            with pytest.raises(MCPClientError):
                await opening
            assert clients[0].closed
            assert host.clients == {}
            assert host._dirty == {}
            assert host._server_errors == {}
        finally:
            release.set()
            await asyncio.gather(opening, return_exceptions=True)
            await host.close()

    asyncio.run(scenario())


def test_closed_host_does_not_publish_completed_tool_refresh():
    async def scenario():
        started = asyncio.Event()
        release = asyncio.Event()

        class DelayedClient(FakeClient):
            async def list_tools(self, **_kwargs):
                started.set()
                await release.wait()
                return self.tools

        host = MCPHost(configuration(), client_factory=DelayedClient)
        await host._ensure_server(host.config.servers[0])
        refreshing = asyncio.create_task(host.refresh())
        try:
            await asyncio.wait_for(started.wait(), 1)
            await host.close()
            release.set()
            with pytest.raises(MCPClientError):
                await refreshing
            assert host.remote_tools == {}
            assert host.clients == {}
        finally:
            release.set()
            await asyncio.gather(refreshing, return_exceptions=True)
            await host.close()

    asyncio.run(scenario())
