"""What the host knows of a server that fails: the next thing that needs it
tries again, and nothing else does."""

from __future__ import annotations

import asyncio
import json

import pytest
from test_mcp_runtime import FakeClient

from js.mcp.client import MCPClientError
from js.mcp.host import MCPHost
from js.mcp_config import MCPConfiguration, MCPServer


def host_of(client, *names) -> MCPHost:
    servers = tuple(MCPServer(name, name, "stdio", command="fake", load="eager") for name in names)
    return MCPHost(MCPConfiguration(servers), client_factory=client)


class Slow(FakeClient):
    """A server that does not come up the first ``failures`` times."""
    failures = 1

    async def initialize(self, *, timeout=None):
        if self.failures:
            self.failures -= 1
            raise MCPClientError("still starting")
        await super().initialize()


def test_a_control_connects_a_server_whose_first_start_failed():
    # js-vywn: the control answered "has not completed initialization" until
    # a tool_discovery reached the server again.
    async def drive():
        host = host_of(Slow, "s")
        await host.discover()
        assert host.server_loads() == (("s", "eager", "still starting"),)
        listed = await host.tools({"mcp_resource_list"})[0].handler(server="s")
        assert json.loads(listed)[0]["uri"] == "file:///x"
        assert host.server_loads() == (("s", "eager", ""),)
        await host.refresh()
        assert "s__denied" in host.remote_tools

    asyncio.run(drive())


def test_a_control_says_why_a_server_does_not_start():
    async def drive():
        host = host_of(Slow, "s")
        host_control = host.tools({"mcp_resource_list"})[0]
        with pytest.raises(ValueError, match="not initialized"):
            await host_control.handler(server="s")
        await host.discover()
        host.clients["s"].failures = 1
        with pytest.raises(MCPClientError, match="still starting"):
            await host_control.handler(server="s")

    asyncio.run(drive())


def test_a_failing_tool_list_is_not_asked_for_at_every_model_call():
    # js-oq1u: each model call listed the tools of a dead server again, each
    # time through every reconnect and its timeout.
    class Dead(FakeClient):
        asked = 0
        dead = True

        async def list_tools(self, *, timeout=None):
            self.asked += 1
            if self.dead:
                raise MCPClientError("gone")
            return self.tools

    async def drive():
        host = host_of(Dead, "s")
        await host.connect_eager()
        client = host.clients["s"]
        for _model_call in range(3):
            await host.refresh()
        assert client.asked == 1
        assert host.server_loads()[0][2] == "gone"
        # The server says its tools changed, or a discovery reaches it: again.
        client.notify("tools/list_changed")
        await host.refresh()
        assert client.asked == 2
        client.dead = False
        found = await host.discover()
        assert client.asked == 3
        assert "mcp:s__denied" in {entry.id for entry in found}
        assert host.server_loads()[0][2] == ""

    asyncio.run(drive())


def test_servers_start_side_by_side():
    async def drive():
        together = asyncio.Barrier(3)

        class Waits(FakeClient):
            async def initialize(self, *, timeout=None):
                await together.wait()
                await super().initialize()

        host = host_of(Waits, "a", "b", "c")
        await asyncio.wait_for(host.connect_eager(), 1)
        assert len(host.eager_names()) == 9

    asyncio.run(drive())


def test_a_tool_name_two_ways_into_one_is_the_same_name_in_any_order():
    """Two tools of one server and one of another that all come to a__b__c
    each get a name, and the names do not depend on what else is there."""
    listed = {"a": ["b__c", "B--C"], "a__b": ["c"]}

    class Named(FakeClient):
        def __init__(self, factory, **kwargs):
            super().__init__(factory, **kwargs)
            self.tools = [{"name": name} for name in listed[factory().name]]

    async def names(*servers):
        host = host_of(Named, *servers)
        events = []
        host.event_sink = lambda kind, **fields: events.append(kind)
        await host.discover()
        await host.discover()
        assert events == ["mcp_catalog_collision"]
        assert not {"a__b__c"} & set(host.remote_tools)
        return {remote[:2]: public for public, remote in host.remote_tools.items()}

    first, second = asyncio.run(names("a", "a__b")), asyncio.run(names("a__b", "a"))
    assert first == second
    assert set(first) == {("a", "b__c"), ("a", "B--C"), ("a__b", "c")}
    assert len(set(first.values())) == 3
