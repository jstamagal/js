"""MCP_SERVERS `load`: an eager server is connected as the run starts and
its tools are on the agent's surface from the first model call; a lazy one
waits for tool_discovery; an off one is never started and has no tools
anywhere. The agent's tool list still bans, and names a server or tool
eager or lazy for itself."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import ai
import pytest

from js import mcp_config, model_client, runtime
from js.mcp.host import MCPHost
from js.mcp.types import CallToolResult
from js.mcp_config import MCPConfiguration, MCPServer
from js.toolkit import discovery
from js.toolkit.core import ToolContext
from js.toolkit.registry import build_default_registry


class Client:
    """A server with two tools; `broken` names servers that do not start."""
    started: list[str] = []
    broken: set[str] = set()

    def __init__(self, factory, **kwargs):
        self.name = factory()._name
        self.initialized = False

    async def initialize(self, *, timeout=None):
        type(self).started.append(self.name)
        if self.name in type(self).broken:
            raise RuntimeError(f"{self.name} exited at start")
        self.initialized = True

    async def list_tools(self, *, timeout=None):
        return [{"name": "term_start", "description": "run a command", "inputSchema": {"type": "object"}},
                {"name": "term_stop", "description": "stop it", "inputSchema": {"type": "object"}}]

    async def call_tool(self, name, arguments, *, progress_token=None, timeout=None):
        return CallToolResult(content=[{"type": "text", "text": f"{self.name} ran {name}"}])

    async def close(self):
        pass


def host(**loads) -> MCPHost:
    """ptyd and cua, each with the `load` given (default lazy)."""
    Client.started, Client.broken = [], set()
    servers = tuple(MCPServer(name, name, "stdio", command="fake", load=loads.get(name, "lazy"))
                    for name in ("ptyd", "cua"))
    return MCPHost(MCPConfiguration(servers), client_factory=Client)


def surface_for(entries, tmp_path, mcp_host):
    return build_default_registry().select(entries, warn=False).lazy_surface(tmp_path, mcp_host=mcp_host)


def mcp_names(surface) -> set[str]:
    return {name for name in surface.by_name if "__" in name}


def run(coro):
    return asyncio.run(coro)


def test_an_eager_server_s_tools_are_on_the_surface_without_tool_discovery(tmp_path):
    async def scenario():
        mcp = host(ptyd="eager")
        surface = surface_for(["jev"], tmp_path, mcp)
        assert await surface.connect_eager() == ()
        # Only the eager server is started; the lazy one waits for a discovery.
        assert Client.started == ["ptyd"]
        assert mcp_names(surface) == {"ptyd__term_start", "ptyd__term_stop"}
        result = await surface.by_name["ptyd__term_start"].handler()
        assert result.blocks[0]["text"] == "ptyd ran term_start"
        # The lazy server's tools are still a tool_discovery load away.
        assert discovery.DISCOVERY_TOOL_NAME in surface.by_name
        assert json.loads(await surface.discover_async(load="mcp:cua__term_start"))["loaded"] == ["cua__term_start"]
        assert mcp_names(surface) == {"ptyd__term_start", "ptyd__term_stop", "cua__term_start"}
        assert surface.mcp_server_loads() == (("ptyd", "eager", ""), ("cua", "lazy", ""))
        await mcp.close()

    run(scenario())


def test_a_second_connect_starts_nothing_again(tmp_path):
    async def scenario():
        mcp = host(ptyd="eager")
        await surface_for(["jev"], tmp_path, mcp).connect_eager()
        await surface_for(["jev"], tmp_path, mcp).connect_eager()
        assert Client.started == ["ptyd"]
        await mcp.close()

    run(scenario())


@pytest.mark.parametrize("entries", [["ptyd:ban"], ["mcp:ban"], ["*:ban", "jev"], ["ptyd__*:ban"]])
def test_a_ban_keeps_an_eager_server_away_and_unstarted(tmp_path, entries):
    async def scenario():
        mcp = host(ptyd="eager")
        surface = surface_for(["jev", *entries], tmp_path, mcp)
        await surface.connect_eager()
        assert not Client.started and not mcp_names(surface)
        await mcp.close()

    run(scenario())


def test_one_banned_tool_of_an_eager_server_is_the_only_one_missing(tmp_path):
    async def scenario():
        mcp = host(ptyd="eager")
        surface = surface_for(["jev", "ptyd__term_stop:ban"], tmp_path, mcp)
        await surface.connect_eager()
        assert mcp_names(surface) == {"ptyd__term_start"}
        await mcp.close()

    run(scenario())


@pytest.mark.parametrize("entries, eager", [
    (["cua:eager"], {"cua__term_start", "cua__term_stop"}),
    (["cua"], {"cua__term_start", "cua__term_stop"}),
    (["cua__term_start:eager"], {"cua__term_start"}),
    (["cua__term_s*:eager"], {"cua__term_start", "cua__term_stop"}),
    # Past a broader ban, too.
    (["mcp:ban", "cua__term_stop"], {"cua__term_stop"}),
])
def test_a_list_names_a_lazy_server_or_tool_eager_for_itself(tmp_path, entries, eager):
    async def scenario():
        mcp = host()
        surface = surface_for(["jev", *entries], tmp_path, mcp)
        await surface.connect_eager()
        assert Client.started == ["cua"]
        assert mcp_names(surface) == eager
        # Another agent on the same host has them lazy.
        assert not mcp_names(surface_for(["jev"], tmp_path, mcp))
        await mcp.close()

    run(scenario())


@pytest.mark.parametrize("entries", [["ptyd:lazy"], ["ptyd__*:lazy"]])
def test_a_list_names_an_eager_server_lazy_for_itself(tmp_path, entries):
    async def scenario():
        mcp = host(ptyd="eager")
        surface = surface_for(["jev", *entries], tmp_path, mcp)
        await surface.connect_eager()
        assert not mcp_names(surface)
        assert json.loads(await surface.discover_async(load="mcp:ptyd__term_start"))["loaded"] == ["ptyd__term_start"]
        await mcp.close()

    run(scenario())


@pytest.mark.parametrize("entries", [["*:eager"], ["*"], ["mcp:eager"], ["mcp:lazy"]])
def test_mcp_and_a_broad_glob_leave_each_server_s_load_as_it_is(tmp_path, entries):
    async def scenario():
        mcp = host(ptyd="eager")
        surface = surface_for(entries, tmp_path, mcp)
        await surface.connect_eager()
        assert Client.started == ["ptyd"]
        assert mcp_names(surface) == {"ptyd__term_start", "ptyd__term_stop"}
        await mcp.close()

    run(scenario())


def test_the_operator_s_change_moves_an_eager_tool_and_a_lazy_one(tmp_path):
    async def scenario():
        mcp = host(ptyd="eager")
        surface = surface_for(["jev"], tmp_path, mcp)
        surface.set_operator(lazy=["ptyd__term_stop"], add=["cua__term_start"])
        await surface.connect_eager()
        assert mcp_names(surface) == {"ptyd__term_start", "cua__term_start"}
        surface.set_operator(remove=["ptyd__term_start"])
        assert not {"ptyd__term_start", "cua__term_start"} & mcp_names(surface)
        await mcp.close()

    run(scenario())


def test_an_eager_server_that_does_not_start_is_said_once_and_not_retried(tmp_path):
    async def scenario():
        mcp = host(ptyd="eager", cua="eager")
        Client.broken = {"ptyd"}
        surface = surface_for(["jev"], tmp_path, mcp)
        down = await surface.connect_eager()
        assert [name for name, _error in down] == ["ptyd"] and "exited at start" in down[0][1]
        assert mcp_names(surface) == {"cua__term_start", "cua__term_stop"}
        assert await surface.connect_eager() == ()
        assert Client.started == ["ptyd", "cua"]
        assert surface.mcp_server_loads()[0][:2] == ("ptyd", "eager") and surface.mcp_server_loads()[0][2]
        await mcp.close()

    run(scenario())


def test_an_off_server_is_never_started_and_names_nothing(tmp_path):
    resolved = mcp_config.resolve({"MCP_SERVERS": {
        "ptyd": {"command": "fake", "load": "eager"}, "cua": {"command": "fake", "load": "off"}}})
    assert [server.name for server in resolved.servers] == ["ptyd"]

    async def scenario():
        Client.started, Client.broken = [], set()
        mcp = MCPHost(resolved, client_factory=Client)
        surface = surface_for(["jev", "cua__term_start:eager"], tmp_path, mcp)
        await surface.connect_eager()
        assert Client.started == ["ptyd"]
        found = json.loads(await surface.discover_async(kind="mcp"))["results"]
        assert not [item for item in found if "cua" in item["id"]]
        assert (await surface.discover_async(load="mcp:cua__term_start")).startswith("ERROR")
        assert Client.started == ["ptyd"]
        await mcp.close()

    run(scenario())


def test_a_turn_sends_an_eager_server_s_tools_in_its_first_request(monkeypatch, tmp_path):
    async def drive():
        Client.started, Client.broken = [], set()
        config = MCPConfiguration((MCPServer("ptyd", "ptyd", "stdio", command="fake", load="eager"),
                                   MCPServer("cua", "cua", "stdio", command="fake")))
        sent: list[list[str]] = []

        async def stream_stub(**kwargs):
            sent.append([tool.name for tool in kwargs.get("tools") or []])
            return model_client.ModelStreamResult(text="done", tool_calls=[], reasoning="",
                                   usage=SimpleNamespace(input_tokens=1, output_tokens=1),
                                   finish_reason="stop", assistant_message=ai.assistant_message("done"))

        monkeypatch.setattr(runtime.model_client, "stream_model_async", stream_stub)
        from js.config import Config
        from js.mcp import host as host_module

        monkeypatch.setattr(host_module, "MCPHost",
                            lambda cfg, *, telemetry=None: MCPHost(cfg, telemetry=telemetry, client_factory=Client))
        cfg = Config(
            agent_id="test", agent_dir=tmp_path, model="offline", provider_id=None,
            provider_base_url=None, provider_api_key=None, reasoning_effort=None,
            max_output_tokens=10, max_bash_output_bytes=65536,
            max_tool_result_bytes=65536, fetch_timeout_s=5, trace=False,
            history_file=tmp_path / "history", sessions_dir=tmp_path,
            session_file=tmp_path / "session.jsonl", prompts_dir=tmp_path,
            settings={}, mcp=config,
        )
        await runtime.run_turn_async(
            cfg, "system", [{"role": "user", "content": "hi"}], runtime.Telemetry(None),
            tool_registry=build_default_registry().select(["jev"], warn=False),
            tool_context=ToolContext(cwd=tmp_path), suppress_output=True,
        )
        assert Client.started == ["ptyd"]
        assert {"ptyd__term_start", "ptyd__term_stop", discovery.DISCOVERY_TOOL_NAME} <= set(sent[0])
        assert not [name for name in sent[0] if name.startswith("cua")]

    asyncio.run(drive())
