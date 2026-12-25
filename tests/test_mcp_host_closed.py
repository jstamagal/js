from __future__ import annotations

import asyncio

import pytest
from test_mcp_runtime import FakeClient

from js.mcp import host as mcp_host
from js.mcp.client import MCPClientError
from js.mcp.host import MCPHost
from js.mcp_config import MCPConfiguration, MCPServer


def configuration():
    return MCPConfiguration((MCPServer("fixture", "fixture", "stdio", command="fixture", load="eager"),))


@pytest.mark.parametrize("operation", ["discover", "refresh", "connect_eager"])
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
        clients[0].notify("tools/list_changed")
        with pytest.raises(MCPClientError):
            await getattr(host, operation)()
        await host.close()
        assert len(clients) == before
        assert all(client.closed for client in clients)
        assert host.clients == {}

    asyncio.run(scenario())


@pytest.mark.parametrize("operation", ["connect_eager", "discover"])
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
        opening = asyncio.create_task(getattr(host, operation)())
        try:
            await asyncio.wait_for(started.wait(), 1)
            await host.close()
            release.set()
            with pytest.raises(MCPClientError):
                await opening
            assert clients[0].closed
            assert host.clients == {}
            assert [error for _name, _load, error in host.server_loads()] == [""]
        finally:
            release.set()
            await asyncio.gather(opening, return_exceptions=True)
            await host.close()

    asyncio.run(scenario())


def test_a_server_whose_jail_changed_is_not_started_again_on_a_host_that_closed_meanwhile(monkeypatch):
    async def scenario():
        clients = []

        class ClosingHost(FakeClient):
            async def close(self):
                await super().close()
                if not host._closed:
                    await host.close()

        def factory(*args, **kwargs):
            clients.append(ClosingHost(*args, **kwargs))
            return clients[-1]

        host = MCPHost(configuration(), client_factory=factory)
        await host.discover()
        monkeypatch.setattr(mcp_host, "jail_key", lambda _context: ("another jail",))
        with pytest.raises(MCPClientError):
            await host.discover()
        assert len(clients) == 1
        assert host.clients == {}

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
        refreshing = asyncio.create_task(host.discover())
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
