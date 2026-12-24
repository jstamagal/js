"""Under `js -C DIR` an MCP stdio server runs in the jail the other tools'
processes run in, and one that does not start there is off for the run."""

from __future__ import annotations

import asyncio
import os
import shutil
import sys
from pathlib import Path

import pytest
from jail_probe import bwrap_starts

from js import jail
from js.mcp.host import MCPHost
from js.mcp_config import MCPConfiguration, MCPServer
from js.toolkit import ToolContext

SERVER = Path(__file__).parent / "fixtures" / "mcp_file_server.py"


@pytest.fixture
def jailed(tmp_path, monkeypatch):
    """A jail at tmp_path/foo with the file server in it, and a context there."""
    if not bwrap_starts():
        pytest.skip("bubblewrap cannot start a jail here")
    (Path(os.environ["HOME"]) / "notes.txt").write_text("operator's notes")
    root = tmp_path / "foo"
    root.mkdir()
    shutil.copy(SERVER, root / "server.py")
    monkeypatch.chdir(root)
    jail.enter(root)
    context = ToolContext(cwd=root)
    context.jail_bind = ()
    return context


def stdio_server(script: Path, name: str = "files") -> MCPServer:
    return MCPServer(name=name, normalized_name=name, transport="stdio",
                     command=sys.executable, args=(str(script),))


def host_for(context: ToolContext | None, *servers: MCPServer) -> MCPHost:
    host = MCPHost(MCPConfiguration(servers, 20))
    host.tool_context = context
    return host


async def write(host: MCPHost, path: Path) -> str:
    """The `files__write` tool's answer to writing ``path``, after discovering it."""
    await host.discover(source="files")
    (tool,) = host.tools(host.load("mcp:files__write"))
    result = await tool.handler(path=str(path), text="written by the server")
    return result.blocks[0]["text"]


def test_stdio_server_of_a_jailed_run_cannot_write_outside_the_jail(jailed, tmp_path):
    outside, inside = tmp_path / "outside.txt", jailed.cwd / "inside.txt"

    async def scenario():
        host = host_for(jailed, stdio_server(jailed.cwd / "server.py"))
        try:
            return await write(host, outside), await write(host, inside)
        finally:
            await host.close()

    lost, wrote = asyncio.run(scenario())
    # The home it wrote to is the jail's own empty one: nothing reached the host's.
    assert not outside.exists()
    assert "notes.txt" not in lost
    assert inside.read_text() == "written by the server"
    assert f"cwd={jailed.cwd}" in wrote


def test_stdio_server_is_jailed_without_a_tool_context(jailed, tmp_path):
    outside = tmp_path / "outside.txt"

    async def scenario():
        host = host_for(None, stdio_server(jailed.cwd / "server.py"))
        try:
            return await write(host, outside)
        finally:
            await host.close()

    assert "notes.txt" not in asyncio.run(scenario())
    assert not outside.exists()


def test_stdio_server_outside_a_jail_runs_as_configured(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    target = tmp_path / "anywhere.txt"

    async def scenario():
        host = host_for(ToolContext(cwd=tmp_path), stdio_server(SERVER))
        try:
            return await write(host, target)
        finally:
            await host.close()

    assert asyncio.run(scenario()).startswith(f"wrote {target}")
    assert target.read_text() == "written by the server"


def test_server_that_cannot_start_in_the_jail_is_off_in_one_line(jailed):
    # The script is outside DIR, so the jail does not show it.
    async def scenario():
        host = host_for(jailed, stdio_server(SERVER))
        try:
            return await host.discover(source="files")
        finally:
            await host.close()

    entries = asyncio.run(scenario())
    (off,) = [entry for entry in entries if entry.id == "mcp:server-error:files"]
    assert off.description.startswith(f"off in this jailed run (js -C {jailed.cwd})")
    assert "\n" not in off.description and not off.loadable
    assert not [entry for entry in entries if entry.id == "mcp:files__write"]


def test_http_server_is_reached_from_a_jailed_run_as_the_network_is(jailed):
    # js cannot start it in the jail: it runs where its operator put it, and
    # the jail shares the network.
    server = MCPServer(name="api", normalized_name="api", transport="streamable-http",
                       url="http://127.0.0.1:9/mcp")

    class Client:
        capabilities = {"tools": {}}
        instructions = ""

        def __init__(self, _factory, **kwargs):
            self.initialized = False

        async def initialize(self, *, timeout=None):
            self.initialized = True

        async def list_tools(self, *, timeout=None):
            return [{"name": "render", "description": "render a shot", "inputSchema": {"type": "object"}}]

        async def close(self):
            pass

    async def scenario():
        host = MCPHost(MCPConfiguration((server,)), client_factory=Client)
        host.tool_context = jailed
        try:
            return await host.discover(source="api")
        finally:
            await host.close()

    assert "mcp:api__render" in {entry.id for entry in asyncio.run(scenario())}


def test_server_started_outside_the_jail_is_started_again_inside_it(tmp_path, monkeypatch):
    if not bwrap_starts():
        pytest.skip("bubblewrap cannot start a jail here")
    (Path(os.environ["HOME"]) / "notes.txt").write_text("operator's notes")
    root = tmp_path / "foo"
    root.mkdir()
    shutil.copy(SERVER, root / "server.py")
    monkeypatch.chdir(root)
    outside = tmp_path / "outside.txt"
    context = ToolContext(cwd=root)
    context.jail_bind = ()

    async def scenario():
        host = host_for(context, stdio_server(root / "server.py"))
        try:
            await host.discover(source="files")
            (tool,) = host.tools(host.load("mcp:files__write"))
            jail.enter(root)
            result = await tool.handler(path=str(outside), text="x")
            return result.blocks[0]["text"]
        finally:
            await host.close()

    assert "notes.txt" not in asyncio.run(scenario())
    assert not outside.exists()
