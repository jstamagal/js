"""Every agent with a tool list has every MCP server's tools and the MCP
controls, loadable through tool_discovery; its list takes them away with a
ban, in the grammar of js's own tools."""

from __future__ import annotations

import asyncio
import json

import pytest

from js.mcp.host import MCPHost
from js.mcp_config import MCPConfiguration, MCPServer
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
    return MCPHost(MCPConfiguration(SERVERS), client_factory=Client)


def surface_for(entries, tmp_path, mcp_host):
    return build_default_registry().select(entries, warn=False).lazy_surface(tmp_path, mcp_host=mcp_host)


def ids(raw: str) -> set[str]:
    """The ids a discovery answer lists. A short catalog is listed in
    tool_discovery's description, and a search of it that finds nothing
    answers in one line, which lists none."""
    if not raw.startswith("{"):
        assert not raw.startswith("ERROR"), raw
        return set()
    return {item["id"] for item in json.loads(raw)["results"]}


def run(coro):
    return asyncio.run(coro)


@pytest.mark.parametrize("entries", [["jev"], ["jev:eager"], ["jev", "shell", "kernel", "task"], ["tag:read_only"]])
def test_a_list_that_says_nothing_of_mcp_has_every_server(tmp_path, entries):
    async def scenario():
        mcp = host()
        surface = surface_for(entries, tmp_path, mcp)
        assert surface.mcp_host is mcp
        assert discovery.DISCOVERY_TOOL_NAME in surface.by_name
        found = ids(await surface.discover_async(kind="mcp"))
        assert {"mcp:ptyd__term_start", "mcp:ptyd__term_stop", "mcp:cua__term_start",
                "mcp:mcp_resource_list"} <= found
        assert set(mcp.clients) == {"ptyd", "cua"}
        assert json.loads(surface.discover(load="mcp:ptyd__term_start"))["loaded"] == ["ptyd__term_start"]
        result = await surface.by_name["ptyd__term_start"].handler()
        assert result.blocks[0]["text"] == "ran term_start"
        await mcp.close()

    run(scenario())


@pytest.mark.parametrize("entries", [["jev", "mcp:ban"], ["*:ban", "jev"], ["jev", "*:ban"], [],
                                     # The controls work on no server then, so they alone bring nothing.
                                     ["jev", "ptyd:ban", "cua__*:ban"]])
def test_a_list_that_bans_mcp_has_none_and_no_discovery_for_them(tmp_path, entries):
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


def test_a_tool_loaded_before_any_discovery_connects_its_server_alone(tmp_path):
    async def scenario():
        mcp = host()
        surface = surface_for(["jev"], tmp_path, mcp)
        loaded = json.loads(await surface.discover_async(load="mcp:ptyd__term_start"))
        assert loaded["loaded"] == ["ptyd__term_start"]
        assert set(mcp.clients) == {"ptyd"}
        assert (await surface.by_name["ptyd__term_start"].handler()).blocks[0]["text"] == "ran term_start"
        # A banned one is not connected for it.
        banned = surface_for(["jev", "cua:ban"], tmp_path, host())
        assert (await banned.discover_async(load="mcp:cua__term_start")).startswith("ERROR")
        assert not banned.mcp_host.clients
        await mcp.close()

    run(scenario())


def test_a_lazy_native_tool_brings_discovery_without_the_banned_mcp_tools(tmp_path):
    async def scenario():
        mcp = host()
        surface = surface_for(["jev", "fetch:lazy", "mcp:ban"], tmp_path, mcp)
        assert discovery.DISCOVERY_TOOL_NAME in surface.by_name
        assert {item.id for item in surface.catalog()} == {"native:fetch"}
        assert "native:fetch" in surface.by_name[discovery.DISCOVERY_TOOL_NAME].description
        assert not ids(await surface.discover_async(kind="mcp"))
        assert not mcp.clients
        await mcp.close()

    run(scenario())


@pytest.mark.parametrize("entries", [["ptyd:ban"], ["ptyd__*:ban"], ["mcp:lazy", "ptyd:ban"], ["ptyd:ban", "mcp"]])
def test_a_banned_server_is_kept_away_and_never_connected(tmp_path, entries):
    async def scenario():
        mcp = host()
        surface = surface_for(["jev", *entries], tmp_path, mcp)
        found = ids(await surface.discover_async(kind="mcp"))
        assert {"mcp:cua__term_start", "mcp:cua__term_stop", "mcp:mcp_resource_list"} <= found
        assert not {item for item in found if "ptyd" in item}
        assert set(mcp.clients) == {"cua"}
        assert not ids(await surface.discover_async(source="ptyd"))
        assert surface.discover(load="mcp:ptyd__term_start").startswith("ERROR")
        assert set(mcp.clients) == {"cua"}
        await mcp.close()

    run(scenario())


def test_one_banned_tool_is_the_only_one_kept_away(tmp_path):
    async def scenario():
        mcp = host()
        surface = surface_for(["jev", "ptyd__term_stop:ban"], tmp_path, mcp)
        found = ids(await surface.discover_async(kind="mcp"))
        assert {"mcp:ptyd__term_start", "mcp:cua__term_stop"} <= found and "mcp:ptyd__term_stop" not in found
        assert surface.discover(load="mcp:ptyd__term_stop").startswith("ERROR")
        assert json.loads(surface.discover(load="mcp:ptyd__term_start"))["loaded"] == ["ptyd__term_start"]
        await mcp.close()

    run(scenario())


@pytest.mark.parametrize("entries", [["mcp:ban", "ptyd"], ["ptyd:lazy", "mcp:ban"], ["*:ban", "jev", "ptyd"]])
def test_a_name_lets_one_server_past_a_broader_ban(tmp_path, entries):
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


def test_a_control_works_only_on_a_server_the_list_does_not_ban(tmp_path):
    async def scenario():
        mcp = host()
        # A session's host keeps a server another agent connected.
        await mcp.discover(source="cua")
        surface = surface_for(["jev", "cua:ban"], tmp_path, mcp)
        await surface.discover_async(source="ptyd")
        surface.discover(load="mcp:mcp_resource_list")
        control = surface.by_name["mcp_resource_list"].handler
        assert "file:///x" in await control(server="ptyd")
        with pytest.raises(ValueError, match="not initialized"):
            await control(server="cua")
        await mcp.close()

    run(scenario())


def test_a_tool_loaded_under_one_list_does_not_come_back_under_one_that_bans_it(tmp_path):
    async def scenario():
        mcp = host()
        first = surface_for(["jev"], tmp_path, mcp)
        await first.discover_async(source="ptyd")
        first.discover(load="mcp:ptyd__term_start")
        tool = first.by_name["ptyd__term_start"]
        saved = first.snapshot()
        second = surface_for(["jev", "mcp:ban"], tmp_path, mcp)
        await second.restore(saved)
        assert "ptyd__term_start" not in second.by_name
        assert discovery.DISCOVERY_TOOL_NAME not in second.by_name
        # The tool object the first surface made still answers to its own list.
        assert (await tool.handler()).blocks[0]["text"] == "ran term_start"
        await mcp.close()

    run(scenario())


def test_the_operator_s_lazy_change_makes_one_banned_mcp_tool_loadable(tmp_path):
    async def scenario():
        mcp = host()
        await mcp.discover(source="ptyd")
        surface = surface_for(["jev", "mcp:ban"], tmp_path, mcp)
        surface.set_operator(lazy=["ptyd__term_start"])
        found = ids(await surface.discover_async(kind="mcp"))
        assert "mcp:ptyd__term_start" in found and "mcp:ptyd__term_stop" not in found
        surface.set_operator(add=["ptyd__term_stop"])
        assert "ptyd__term_stop" in surface.by_name
        await mcp.close()

    run(scenario())
