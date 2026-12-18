"""A tool list decides the MCP tools as it does js's own: an agent reaches a
server, a tool of one or an MCP control only when its list names it."""

from __future__ import annotations

import asyncio
import json

import pytest

from js.mcp.host import MCPHost
from js.mcp_config import MCPConfiguration, MCPPolicy, MCPServer
from js.toolkit import discovery
from js.toolkit.registry import build_default_registry


class Client:
    """A connected server with two tools and one resource."""
    started: list[str] = []

    def __init__(self, _factory, **kwargs):
        self.initialized = False
        self.calls = []

    async def initialize(self, *, timeout=None):
        self.initialized = True
        type(self).started.append("started")

    async def list_tools(self, *, timeout=None):
        return [{"name": "term_start", "description": "run a command", "inputSchema": {"type": "object"}},
                {"name": "term_stop", "description": "stop it", "inputSchema": {"type": "object"}}]

    async def call_tool(self, name, arguments, *, progress_token=None, timeout=None):
        from js.mcp.types import CallToolResult
        self.calls.append(name)
        return CallToolResult(content=[{"type": "text", "text": f"ran {name}"}])

    async def list_resources(self, *, timeout=None):
        return [{"uri": "file:///x", "name": "x"}]

    async def close(self):
        pass


SERVERS = (MCPServer("ptyd", "ptyd", "stdio", command="fake"), MCPServer("cua", "cua", "stdio", command="fake"))


def host() -> MCPHost:
    Client.started = []
    return MCPHost(MCPConfiguration(SERVERS, MCPPolicy()), client_factory=Client)


def surface_for(entries, tmp_path, mcp_host):
    return build_default_registry().select(entries, warn=False).lazy_surface(tmp_path, mcp_host=mcp_host)


def ids(raw: str) -> set[str]:
    return {item["id"] for item in json.loads(raw)["results"]}


def run(coro):
    return asyncio.run(coro)


@pytest.mark.parametrize("entries", [["jev"], ["jev", "shell", "kernel", "task"], ["jev", "mcp:ban"]])
def test_a_list_that_names_no_mcp_tool_has_none_and_no_discovery_for_them(tmp_path, entries):
    async def scenario():
        mcp = host()
        surface = surface_for(entries, tmp_path, mcp)
        assert surface.mcp_host is None
        assert discovery.DISCOVERY_TOOL_NAME not in surface.by_name
        assert not [item for item in surface.catalog() if item.kind == "mcp"]
        # Asked for anyway, by id or by server, it has nothing and connects nothing.
        assert surface.discover(load="mcp:ptyd__term_start").startswith("ERROR")
        assert not ids(await surface.discover_async(kind="mcp"))
        assert not ids(await surface.discover_async(source="ptyd"))
        assert not mcp.clients and not Client.started
        await mcp.close()

    run(scenario())


def test_a_lazy_native_tool_brings_discovery_without_the_mcp_tools(tmp_path):
    async def scenario():
        mcp = host()
        surface = surface_for(["jev", "fetch:lazy"], tmp_path, mcp)
        assert discovery.DISCOVERY_TOOL_NAME in surface.by_name
        assert ids(await surface.discover_async()) == {"native:fetch"}
        assert not ids(await surface.discover_async(kind="mcp"))
        assert not mcp.clients
        await mcp.close()

    run(scenario())


def test_one_named_tool_is_the_only_one_and_only_its_server_is_connected(tmp_path):
    async def scenario():
        mcp = host()
        surface = surface_for(["jev", "ptyd__term_start"], tmp_path, mcp)
        found = ids(await surface.discover_async(kind="mcp"))
        assert "mcp:ptyd__term_start" in found and "mcp:ptyd__term_stop" not in found
        assert not {item for item in found if item.startswith(("mcp:cua", "mcp:mcp_"))}
        assert set(mcp.clients) == {"ptyd"}
        assert surface.discover(load="mcp:ptyd__term_stop").startswith("ERROR")
        assert json.loads(surface.discover(load="mcp:ptyd__term_start"))["loaded"] == ["ptyd__term_start"]
        result = await surface.by_name["ptyd__term_start"].handler()
        assert result.blocks[0]["text"] == "ran term_start"
        await mcp.close()

    run(scenario())


@pytest.mark.parametrize("entries", [["ptyd"], ["ptyd:lazy"], ["ptyd__*"], ["ptyd__*:lazy"]])
def test_a_server_by_name_or_glob_is_that_server_alone(tmp_path, entries):
    async def scenario():
        mcp = host()
        surface = surface_for(["jev", *entries], tmp_path, mcp)
        found = ids(await surface.discover_async(kind="mcp"))
        assert {"mcp:ptyd__term_start", "mcp:ptyd__term_stop"} <= found
        assert not {item for item in found if "cua" in item or item.startswith("mcp:mcp_")}
        assert set(mcp.clients) == {"ptyd"}
        assert not ids(await surface.discover_async(source="cua"))
        assert set(mcp.clients) == {"ptyd"}
        await mcp.close()

    run(scenario())


def test_mcp_names_every_server_and_the_controls(tmp_path):
    async def scenario():
        mcp = host()
        surface = surface_for(["jev", "mcp:lazy"], tmp_path, mcp)
        found = ids(await surface.discover_async(kind="mcp"))
        assert {"mcp:ptyd__term_start", "mcp:cua__term_start", "mcp:mcp_resource_list"} <= found
        assert set(mcp.clients) == {"ptyd", "cua"}
        await mcp.close()

    run(scenario())


def test_a_ban_under_mcp_keeps_one_server_or_one_tool_away(tmp_path):
    async def scenario():
        mcp = host()
        surface = surface_for(["jev", "mcp:lazy", "cua:ban", "ptyd__term_stop:ban"], tmp_path, mcp)
        found = ids(await surface.discover_async(kind="mcp"))
        assert "mcp:ptyd__term_start" in found and "mcp:ptyd__term_stop" not in found
        assert not {item for item in found if "cua" in item}
        assert set(mcp.clients) == {"ptyd"}
        await mcp.close()

    run(scenario())


def test_a_control_works_only_on_a_server_the_list_reaches(tmp_path):
    async def scenario():
        mcp = host()
        # A session's host keeps a server another agent connected.
        await mcp.discover(source="cua")
        surface = surface_for(["jev", "ptyd", "mcp_resource_list"], tmp_path, mcp)
        await surface.discover_async(source="ptyd")
        surface.discover(load="mcp:mcp_resource_list")
        control = surface.by_name["mcp_resource_list"].handler
        assert "file:///x" in await control(server="ptyd")
        with pytest.raises(ValueError, match="not initialized"):
            await control(server="cua")
        await mcp.close()

    run(scenario())


def test_a_tool_loaded_under_one_list_does_not_come_back_under_another(tmp_path):
    async def scenario():
        mcp = host()
        first = surface_for(["jev", "mcp:lazy"], tmp_path, mcp)
        await first.discover_async(source="ptyd")
        first.discover(load="mcp:ptyd__term_start")
        tool = first.by_name["ptyd__term_start"]
        saved = first.snapshot()
        second = surface_for(["jev"], tmp_path, mcp)
        await second.restore(saved)
        assert "ptyd__term_start" not in second.by_name
        assert discovery.DISCOVERY_TOOL_NAME not in second.by_name
        # The tool object the first surface made still answers to its own list.
        assert (await tool.handler()).blocks[0]["text"] == "ran term_start"
        await mcp.close()

    run(scenario())


def test_the_operator_s_lazy_change_makes_one_mcp_tool_loadable(tmp_path):
    async def scenario():
        mcp = host()
        await mcp.discover(source="ptyd")
        surface = surface_for(["jev"], tmp_path, mcp)
        surface.set_operator(lazy=["ptyd__term_start"])
        found = ids(await surface.discover_async(kind="mcp"))
        assert "mcp:ptyd__term_start" in found and "mcp:ptyd__term_stop" not in found
        surface.set_operator(add=["ptyd__term_stop"])
        assert "ptyd__term_stop" in surface.by_name
        await mcp.close()

    run(scenario())
