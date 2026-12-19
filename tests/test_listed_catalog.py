"""A short lazy catalog is listed once, in tool_discovery's own description:
the model loads from the list instead of searching, and a search for what
the list lacks answers in one line. A long catalog keeps the search."""

from __future__ import annotations

import asyncio
import json

from js.mcp.host import MCPHost
from js.mcp_config import MCPConfiguration, MCPServer
from js.toolkit import discovery
from js.toolkit.core import CatalogEntry
from js.toolkit.registry import build_default_registry


def _surface(tmp_path, entries, **kwargs):
    return build_default_registry().select(entries, warn=False).lazy_surface(tmp_path, **kwargs)


def _sent_discovery(surface) -> dict:
    return next(spec["function"] for spec in surface.request_specs()
                if spec["function"]["name"] == discovery.DISCOVERY_TOOL_NAME)


def test_a_short_catalog_is_listed_in_the_description_the_chat_sends(tmp_path):
    surface = _surface(tmp_path, ["read:lazy", "shell:lazy", "mcp:ban"])
    sent = _sent_discovery(surface)
    lines = [line for line in sent["description"].splitlines() if line.startswith("- ")]
    assert [line.split(":", 1)[0] for line in lines] == ["- read (native", "- shell (native"]
    # The search's own instructions are left out, and the query takes no browse.
    assert "next_offset" not in sent["description"]
    assert "compact index" not in sent["parameters"]["properties"]["query"]["description"]
    # The same bytes on every call, and loading changes no definition of it.
    assert json.loads(asyncio.run(surface.discover_async(load="native:shell")))["loaded"] == ["shell"]
    assert _sent_discovery(surface) == sent
    told = discovery.told_definitions([{"role": "user", "content": surface.definitions_note([])}])
    assert set(told) == {"shell"}


def test_a_search_the_list_lacks_answers_in_one_line(tmp_path):
    surface = _surface(tmp_path, ["read:lazy", "shell:lazy", "mcp:ban"])
    missing = asyncio.run(surface.discover_async(query="web search"))
    assert missing == discovery.listed_answer("web search", "", "", discovery.DISCOVERY_TOOL_NAME)
    assert "\n" not in missing and not missing.startswith("{")
    assert asyncio.run(surface.discover_async(kind="skill")) == discovery.listed_answer(
        "", "skill", "", discovery.DISCOVERY_TOOL_NAME)
    # The index is the description's list; it is not sent again.
    assert asyncio.run(surface.discover_async()) == discovery.listed_answer(
        "", "", "", discovery.DISCOVERY_TOOL_NAME)
    assert asyncio.run(surface.discover_async(offset=-1)).startswith("ERROR")
    # A search that finds an entry still lists it.
    found = json.loads(asyncio.run(surface.discover_async(query="run a shell command")))
    assert "native:shell" in {row["id"] for row in found["results"]}


def test_a_long_catalog_keeps_the_search(tmp_path):
    surface = _surface(tmp_path, ["*:lazy", "mcp:ban"])
    assert surface.catalog_listing() is None
    sent = _sent_discovery(surface)
    assert "next_offset" in sent["description"]
    assert not [line for line in sent["description"].splitlines() if "(native:" in line]
    page = json.loads(asyncio.run(surface.discover_async(query="zqxnonexistent")))
    assert page["results"] == [] and "hint" in page
    assert json.loads(asyncio.run(surface.discover_async()))["total"] == len(surface.catalog())


def test_the_listing_budget():
    entry = CatalogEntry("native:x", "x", "One line. Then more that the list leaves out.", "native", "fs")
    listing = discovery.catalog_listing([entry])
    assert listing is not None and listing.text == "- x (native:x): One line."
    many = [CatalogEntry(f"native:tool_{i}", f"tool_{i}", "d" * 100, "native", "fs") for i in range(40)]
    assert discovery.catalog_listing(many) is None
    fit = discovery.LISTED_CATALOG_MAX // len(discovery.catalog_listing(many[:1]).text.encode())
    assert discovery.catalog_listing(many[:fit]) is not None
    assert discovery.catalog_listing([]) is None


def test_an_operator_change_sends_the_new_list_once(tmp_path):
    surface = _surface(tmp_path, ["read:lazy", "mcp:ban"], pool=build_default_registry)
    before = _sent_discovery(surface)
    assert surface.definitions_note([]) == ""
    surface.set_operator(lazy=["fetch"])
    note = surface.definitions_note([])
    told = discovery.told_definitions([{"role": "user", "content": note}])
    assert "native:fetch" in told[discovery.DISCOVERY_TOOL_NAME]["description"]
    assert "native:fetch" not in before["description"]
    # The tool list itself is unchanged, so the prompt cache holds.
    assert _sent_discovery(surface) == before
    assert surface.definitions_note([{"role": "user", "content": note}]) == ""


class _Client:
    def __init__(self, _factory, **kwargs):
        self.initialized = False

    async def initialize(self, *, timeout=None):
        self.initialized = True

    async def list_tools(self, *, timeout=None):
        return [{"name": "term_start", "description": "run a command", "inputSchema": {"type": "object"}}]

    async def list_resources(self, *, timeout=None):
        return []

    async def close(self):
        pass


def test_mcp_servers_are_named_and_searched(tmp_path):
    async def scenario():
        host = MCPHost(MCPConfiguration((MCPServer("ptyd", "ptyd", "stdio", command="fake"),)),
                       client_factory=_Client)
        surface = _surface(tmp_path, ["read:lazy"], mcp_host=host)
        listing = surface.catalog_listing()
        assert listing is not None and listing.servers == ("ptyd",)
        assert "ptyd" in _sent_discovery(surface)["description"]
        # Their tools are not in the list, so an empty search lists them.
        found = {row["id"] for row in json.loads(await surface.discover_async())["results"]}
        assert "mcp:ptyd__term_start" in found
        assert not (await surface.discover_async(query="zqxnonexistent")).startswith("{")
        await host.close()

    asyncio.run(scenario())
