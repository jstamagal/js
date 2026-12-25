import asyncio
import json

import pytest

from js.mcp_config import MCPConfiguration, MCPServer
from js.toolkit.core import CatalogEntry, Tool, ToolContext
from js.toolkit.registry import ToolRegistry, build_default_registry


def _fits_inline(raw, cwd):
    """Whether a result reaches the model whole: past this limit it would be
    cut to a preview, which is no JSON."""
    return len(raw.encode()) <= ToolContext(cwd=cwd).max_tool_result_inline_bytes


@pytest.mark.parametrize('filters', [{}, {'kind': 'skill'}, {'source': 'global'}])
def test_browse_is_bounded_and_pages_all_entries(tmp_path, monkeypatch, filters):
    surface = build_default_registry().select(['read:lazy']).lazy_surface(tmp_path)
    entries = tuple(CatalogEntry(f'skill:item-{i:03}', f'item-{i:03}', '長' * 5000, 'skill', 'global') for i in range(120))
    monkeypatch.setattr(surface, 'catalog', lambda kind='': entries)
    seen = []
    offset = 0
    while True:
        raw = surface.discover(**filters, **({'offset': offset} if offset else {}))
        assert _fits_inline(raw, tmp_path)
        page = json.loads(raw)
        seen.extend(item['id'] for item in page['results'])
        if not page['truncated']:
            break
        offset = page['next_offset']
    assert seen == [entry.id for entry in entries]


@pytest.mark.parametrize(('query', 'expected'), [('download', 'fetch'), ('screenshot', 'terminal_snapshot'), ('jupyter', 'kernel'), ('edit file', 'patch'), ('find files', 'fs_search'), ('spawn agent', 'task')])
def test_intent_search_finds_native_tools(tmp_path, query, expected):
    surface = build_default_registry().select(['*:lazy']).lazy_surface(tmp_path)
    results = json.loads(surface.discover(query=query))['results']
    assert f'native:{expected}' in [item['id'] for item in results]


def test_a_query_reaches_a_tool_through_a_later_line_of_its_description(tmp_path):
    described = Tool('probe', 'Open a page in a real browser and\nsave a screenshot of it.', lambda: '', {})
    surface = ToolRegistry((described,), {}, lazy=frozenset({'probe'})).lazy_surface(tmp_path)
    results = json.loads(surface.discover(query='screenshot'))['results']
    assert 'probe' in [item['name'] for item in results]


def test_stop_words_match_nothing(tmp_path):
    surface = build_default_registry().select(['*:lazy']).lazy_surface(tmp_path)
    assert json.loads(surface.discover(query='the a of'))['total'] == 0


def test_word_boundaries_and_partial_match_ranking(tmp_path, monkeypatch):
    surface = build_default_registry().select(['read:lazy']).lazy_surface(tmp_path)
    entries = (CatalogEntry('skill:skills', 'skills', 'Skill instructions', 'skill', 'global'), CatalogEntry('native:kill', 'kill', 'Stop process', 'native', 'shell'))
    monkeypatch.setattr(surface, 'catalog', lambda kind='': entries)
    assert [item['id'] for item in json.loads(surface.discover(query='kill process unknown'))['results']] == ['native:kill']


def test_async_mcp_results_are_bounded(tmp_path):
    class Host:
        config = MCPConfiguration((MCPServer('Server', 'server', 'stdio', command='unused'),))

        def reserve_public_names(self, names):
            pass

        async def discover(self, **kwargs):
            return tuple(CatalogEntry(f'mcp:tool-{i}', f'tool-{i}', 'search ' + '長' * 5000, 'mcp', 'server') for i in range(100))

    surface = build_default_registry().select(['read:lazy']).lazy_surface(tmp_path, mcp_host=Host())
    raw = asyncio.run(surface.discover_async(kind='mcp', query='search'))
    assert _fits_inline(raw, tmp_path)
    assert json.loads(raw)['truncated']


@pytest.mark.parametrize('offset', [-1, True, '1', 1.5])
def test_invalid_offset_is_rejected(tmp_path, offset):
    surface = build_default_registry().select(['read:lazy']).lazy_surface(tmp_path)
    refused = surface.discover(offset=offset)
    assert refused.startswith('ERROR') and 'offset' in refused


def test_oversized_identifier_is_reported_without_corrupting_load_id(tmp_path, monkeypatch):
    surface = build_default_registry().select(['read:lazy']).lazy_surface(tmp_path)
    entries = (CatalogEntry('skill:' + '長' * 5000, 'large', '', 'skill', 'global'), CatalogEntry('skill:ok', 'ok', '', 'skill', 'global'))
    monkeypatch.setattr(surface, 'catalog', lambda kind='': entries)
    raw = surface.discover()
    assert _fits_inline(raw, tmp_path)
    page = json.loads(raw)
    assert page['omitted_oversized_entries'] == 1
    assert [item['id'] for item in page['results']] == ['skill:ok']
    assert not page['truncated']


def test_empty_search_provides_browse_hint(tmp_path):
    surface = build_default_registry().select(['read:lazy']).lazy_surface(tmp_path)
    page = json.loads(surface.discover(query='zqxnonexistent'))
    assert page['results'] == []
    assert page['hint']


def test_mcp_host_token_matching_preserves_partial_results(tmp_path):
    from js.mcp.host import MCPHost

    class Client:
        capabilities = {'tools': {}}
        instructions = ''

        def __init__(self, factory, **kwargs):
            self.initialized = False

        async def initialize(self, **kwargs):
            self.initialized = True

        async def list_tools(self, **kwargs):
            return [{'name': 'kill_process', 'description': 'Stop a process', 'inputSchema': {}},
                    {'name': 'skills', 'description': 'Skill catalog', 'inputSchema': {}}]

    async def drive():
        server = MCPServer('Tools', 'tools', 'stdio', command='unused')
        host = MCPHost(MCPConfiguration((server,)), client_factory=Client)
        surface = build_default_registry().select(["shell:ban"]).lazy_surface(tmp_path, mcp_host=host)
        results = json.loads(await surface.discover_async(query='kill process unknown', kind='mcp'))['results']
        assert [item['id'] for item in results] == ['mcp:tools__kill_process']

    asyncio.run(drive())
