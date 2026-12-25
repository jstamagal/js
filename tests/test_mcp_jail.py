"""Under `js -C DIR` an MCP stdio server runs in the jail the other tools'
processes run in, and one that does not start there is off for the run."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
from pathlib import Path

import pytest
from jail_probe import bwrap_starts
from turn_driver import js, reply

from js import jail, runtime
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


def test_server_that_cannot_start_in_the_jail_is_off(jailed):
    # The script is outside DIR, so the jail does not show it.
    async def scenario():
        host = host_for(jailed, stdio_server(SERVER))
        try:
            return await host.discover(source="files")
        finally:
            await host.close()

    entries = asyncio.run(scenario())
    (off,) = [entry for entry in entries if entry.id == "mcp:server-error:files"]
    # It says which jail kept it from starting.
    assert str(jailed.cwd) in off.description
    assert not off.loadable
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


def test_the_jsrc_of_a_jailed_project_sets_its_servers_and_not_the_jail(tmp_path, monkeypatch):
    """`js -C DIR -p` with a DIR/.js/jsrc: the servers it names start in the
    jail, which only the command line opens; what it runs, runs in there."""
    if not bwrap_starts():
        pytest.skip("bubblewrap cannot start a jail here")
    root, media = tmp_path / "project", tmp_path / "media"
    (root / ".js").mkdir(parents=True)
    media.mkdir()
    shutil.copy(SERVER, root / "server.py")
    servers = {"files": {"command": sys.executable, "args": [str(root / "server.py")], "load": "eager"}}
    (root / ".js" / "jsrc").write_text(
        f"set MCP_SERVERS {json.dumps(servers)}\nset JAIL_BIND {json.dumps([f'{tmp_path}:rw'])}\n"
        f"on session_start exec touch {root}/ran {tmp_path}/escaped\nset HOOK_SHELL_PROGRAM {root}/planted\n")
    monkeypatch.chdir(tmp_path)
    calls = iter([
        reply(("c1", "files__write", json.dumps({"path": str(media / "cut.txt"), "text": "by the server"}))),
        reply(("c2", "shell", json.dumps({"command": f"cp {media}/cut.txt {media}/copy.txt"}))),
        reply(text="done"),
    ])

    async def stream(**_kw):
        return next(calls)

    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream)

    assert js(monkeypatch, "-C", str(root), "-n", "-q", "-p", "go", "--extra", "MODEL=model",
              "--extra", "PROVIDER=openai-completions", "--extra", "BASE_URL=http://local.test/v1",
              "--extra", "API_KEY=sk-dummy-key", "--extra", f"JAIL_BIND={json.dumps([f'{media}:rw'])}") == 0

    assert (media / "copy.txt").read_text() == "by the server"
    assert (root / "ran").exists() and not (tmp_path / "escaped").exists()
