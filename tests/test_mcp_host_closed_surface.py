from __future__ import annotations

import asyncio

import pytest
from test_mcp_client import SpecServer
from test_mcp_host_closed import configuration

from js.mcp.client import MCPClient, MCPClientError
from js.mcp.host import MCPHost
from js.toolkit.core import Tool
from js.toolkit.registry import ToolRegistry


def test_close_removes_only_host_publication_and_keeps_native_tools(tmp_path):
    async def scenario():
        server = SpecServer()
        host = MCPHost(configuration(), client_factory=lambda _factory, **kwargs: MCPClient(server.factory, **kwargs))
        await host.discover()
        native = Tool("native_fixture", "fixture native", lambda: "native", {})
        surface = ToolRegistry((native,), {}).lazy_surface(tmp_path, mcp_host=host)
        surface.discover(load="mcp:fixture__alpha")
        surface.discover(load="mcp:mcp_resource_list")
        assert {"native_fixture", "fixture__alpha", "mcp_resource_list"} <= set(surface.by_name)
        remote = surface.by_name["fixture__alpha"]
        control = surface.by_name["mcp_resource_list"]
        initial_connections = len(server.connections)
        try:
            assert not (await remote.handler()).is_error
            assert server.calls == 1
            await host.close()
            assert host.initial_catalog() == ()
            assert host.remote_tools == {}
            assert host.load("mcp:fixture__alpha") is None
            assert host.load("mcp:mcp_resource_list") is None
            assert host.tools({"fixture__alpha", "mcp_resource_list"}) == ()
            assert "fixture__alpha" not in surface.by_name
            assert "mcp_resource_list" not in surface.by_name
            assert surface.by_name["native_fixture"] is native
            assert native.handler() == "native"
            result = await remote.handler()
            assert result.is_error
            assert result.dehydrated().startswith("ERROR:")
            with pytest.raises(MCPClientError):
                await control.handler(server="fixture")
            assert server.calls == 1
            assert len(server.connections) == initial_connections
            assert all(connection.closed for connection in server.connections)
        finally:
            await host.close()

    asyncio.run(scenario())
