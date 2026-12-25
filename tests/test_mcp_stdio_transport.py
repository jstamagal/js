from __future__ import annotations

import asyncio
import logging
import sys
from pathlib import Path

import pytest

from js.mcp.client import MCPClient, MCPClientError, TransportError
from js.mcp.transports import StdioTransport

FIXTURE = Path(__file__).parent / "fixtures" / "fake_mcp_stdio_server.py"
SECRET = "STDIO_SENTINEL_CREDENTIAL"


def factory(*extra: str, env: dict[str, str] | None = None, **kwargs):
    transports: list[StdioTransport] = []

    def create() -> StdioTransport:
        transport = StdioTransport(
            sys.executable,
            (str(FIXTURE), *extra),
            env=env,
            name="fake stdio",
            **kwargs,
        )
        transports.append(transport)
        return transport

    return create, transports


def run(coro):
    return asyncio.run(coro)


def test_initialize_paginated_tools_call_and_notification_over_real_pipes():
    async def scenario():
        changed = asyncio.Event()
        create, transports = factory()
        client = MCPClient(create, on_notification=lambda method, _params: (
            method == "notifications/tools/list_changed" and changed.set()))
        await client.initialize()
        await asyncio.wait_for(changed.wait(), 1)
        tools = await client.list_tools()
        assert [tool["name"] for tool in tools] == ["alpha", "beta"]
        call = await client.call_tool("alpha", {"text": "hello"})
        assert call["content"][0]["text"] == "hello"
        assert call["structuredContent"] == {"called": "alpha"}
        await client.close()
        process = transports[0].process
        assert process is not None and process.returncode == 0

    run(scenario())


def test_abrupt_death_is_reconnected_through_client_factory(tmp_path):
    async def scenario():
        marker = tmp_path / "died-once"
        create, transports = factory("--mode", "die-once", "--state-file", str(marker))
        client = MCPClient(create, reconnect_backoff=0, reconnect_attempts=2)
        await client.initialize()
        tools = await client.list_tools()
        assert [tool["name"] for tool in tools] == ["alpha", "beta"]
        assert len(transports) == 2
        assert transports[0].process is not None
        assert transports[0].process.returncode == 23
        await client.close()
        assert transports[1].process is not None
        assert transports[1].process.returncode == 0

    run(scenario())


def test_cancellation_reaches_subprocess_and_connection_remains_usable():
    async def scenario():
        cancelled = asyncio.Event()
        create, transports = factory()
        client = MCPClient(
            create,
            on_notification=lambda _method, params: params.get("data") == "cancelled" and cancelled.set(),
        )
        await client.initialize()
        with pytest.raises(MCPClientError):
            await client.connection.request("test/slow", {}, timeout=0.05)
        await asyncio.wait_for(cancelled.wait(), 1)
        assert [tool["name"] for tool in await client.list_tools()] == ["alpha", "beta"]
        await client.close()
        assert transports[0].process is not None
        assert transports[0].process.returncode == 0

    run(scenario())


def test_stderr_is_drained_without_leaking_credentials(caplog):
    async def scenario():
        create, transports = factory("--mode", "stderr", env={"MCP_SENTINEL": SECRET})
        client = MCPClient(create)
        await asyncio.wait_for(client.initialize(), 2)
        assert [tool["name"] for tool in await client.list_tools()] == ["alpha", "beta"]
        await client.close()
        assert transports[0].process is not None
        assert transports[0].process.returncode is not None

    with caplog.at_level(logging.DEBUG):
        run(scenario())
    assert SECRET not in caplog.text


def test_large_json_rpc_message_exceeds_asyncio_default_line_limit():
    async def scenario():
        create, transports = factory()
        client = MCPClient(create)
        await client.initialize()
        text = "x" * (128 * 1024)
        call = await client.call_tool("alpha", {"text": text})
        assert call["content"][0]["text"] == text
        await client.close()
        assert transports[0].process is not None
        assert transports[0].process.returncode == 0

    run(scenario())


def test_close_waits_for_concurrent_start_and_reaps_child(monkeypatch):
    async def scenario():
        original_spawn = asyncio.create_subprocess_exec
        spawned = asyncio.Event()
        release_spawn = asyncio.Event()

        async def delayed_spawn(*args, **kwargs):
            process = await original_spawn(*args, **kwargs)
            spawned.set()
            await release_spawn.wait()
            return process

        monkeypatch.setattr(asyncio, "create_subprocess_exec", delayed_spawn)
        transport = StdioTransport(sys.executable, (str(FIXTURE),))
        start_task = asyncio.create_task(transport.start())
        await asyncio.wait_for(spawned.wait(), 1)
        close_task = asyncio.create_task(transport.close())
        await asyncio.sleep(0)
        release_spawn.set()
        await start_task
        await close_task
        process = transport.process
        assert process is not None
        assert process.returncode == 0

    run(scenario())


def test_close_terminates_stubborn_child_with_bounded_fallback():
    async def scenario():
        transport = StdioTransport(
            sys.executable,
            (str(FIXTURE), "--mode", "stubborn"),
            close_timeout=0.02,
            terminate_timeout=0.2,
        )
        await transport.start()
        process = transport.process
        assert process is not None and process.returncode is None
        await transport.close()
        assert process.returncode is not None
        await transport.close()

    run(scenario())


def test_a_close_cut_short_leaves_no_stubborn_child():
    async def scenario():
        transport = StdioTransport(sys.executable, (str(FIXTURE), "--mode", "stubborn"))
        process = await transport.start()
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(transport.close(), 0.1)
        assert process.returncode is not None

    run(scenario())


def test_close_is_bounded_when_stubborn_child_leaves_stdin_buffered():
    async def scenario():
        transport = StdioTransport(
            sys.executable,
            (str(FIXTURE), "--mode", "stubborn"),
            close_timeout=0.02,
            terminate_timeout=0.2,
        )
        await transport.start()
        process = transport.process
        assert process is not None and process.returncode is None

        message = {
            "jsonrpc": "2.0",
            "method": "test/fill",
            "params": {"data": "x" * 1_000_000},
        }
        send_task = asyncio.create_task(transport.send(message))
        await asyncio.sleep(0.05)
        assert not send_task.done()

        await asyncio.wait_for(transport.close(), 1)
        assert process.returncode is not None
        await asyncio.gather(send_task, return_exceptions=True)
        await transport.close()

    run(scenario())


def test_spawn_failure_does_not_expose_arguments_or_environment():
    async def scenario():
        transport = StdioTransport(
            "/definitely/missing/mcp-server",
            (SECRET,),
            env={"TOKEN": SECRET},
            name="configured server",
        )
        with pytest.raises(TransportError) as caught:
            await transport.start()
        text = str(caught.value)
        assert "configured server" in text
        assert "/definitely/missing/mcp-server" in text
        assert SECRET not in text

    run(scenario())
