"""The MCP controls and the tool descriptions are read once, not on every
`tools` lookup: a REPL asks for its surface's tools at every reply."""
from __future__ import annotations

from js import paths
from js.mcp.host import MCPHost
from js.mcp_config import MCPConfiguration, MCPServer
from js.toolkit import descriptions
from js.toolkit.core import Tool
from js.toolkit.registry import ToolRegistry


def _surface(tmp_path):
    host = MCPHost(MCPConfiguration((MCPServer("fixture", "fixture", "stdio", command="fixture"),)))
    native = Tool("native_fixture", "fixture native", lambda: "native", {})
    surface = ToolRegistry((native,), {}).lazy_surface(tmp_path, mcp_host=host)
    surface.discover(load="mcp:mcp_resource_list")
    surface.discover(load="mcp:mcp_prompt_get")
    return host, surface


def test_second_tools_lookup_loads_no_description(tmp_path, monkeypatch):
    _, surface = _surface(tmp_path)
    assert {"mcp_resource_list", "mcp_prompt_get"} <= {tool.name for tool in surface.tools}
    loads = []
    real = descriptions._description_path
    monkeypatch.setattr(descriptions, "_description_path", lambda name: loads.append(name) or real(name))
    tools = surface.tools
    assert {"mcp_resource_list", "mcp_prompt_get"} <= {tool.name for tool in tools}
    assert loads == []


def test_reloaded_descriptions_reach_the_controls(tmp_path, monkeypatch):
    host, surface = _surface(tmp_path)
    by_name = {tool.name: tool for tool in surface.tools}
    assert by_name["mcp_resource_list"].description == descriptions.load_description("mcp_resource_list")
    override = paths.etc_dir() / "tool_descriptions" / "mcp_resource_list.md"
    override.parent.mkdir(parents=True, exist_ok=True)
    override.write_text("Edited control description.\n", encoding="utf-8")
    descriptions.reset_cache()
    try:
        assert dict(host.control_tools())["mcp_resource_list"] == "Edited control description."
        assert {tool.name: tool for tool in surface.tools}["mcp_resource_list"].description == "Edited control description."
    finally:
        override.unlink()
        descriptions.reset_cache()


def test_a_description_is_found_once_per_process(monkeypatch):
    descriptions.reset_cache()
    descriptions.load_description("shell")
    finds = []
    real = paths.find
    monkeypatch.setattr(paths, "find", lambda rel: finds.append(rel) or real(rel))
    descriptions.load_description("shell")
    descriptions.load_parameter_description("shell", "timeout")
    assert finds == []
    descriptions.reset_cache()
    descriptions.load_description("shell")
    assert len(finds) == 1
