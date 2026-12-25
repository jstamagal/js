"""The tool surface a session loaded is journaled to the session file and
restored on the next turn of the same agent, in whatever directory."""

from __future__ import annotations

import asyncio
import os
from dataclasses import replace
from pathlib import Path

import pytest
from turn_driver import config, one_turn, reply

from js import memory, runtime
from js.toolkit import ToolContext
from js.toolkit.registry import build_default_registry
from js.turn_surface import SurfaceJournal


def test_a_surface_saved_by_another_agent_is_not_restored(tmp_path, monkeypatch):
    cfg = config(tmp_path)
    scope = {"version": 1, "agent_id": "elsewhere"}
    memory.append_tool_surface(cfg.session_file, {**scope, "ids": ["native:shell"], "mcp_sources": []})
    seen = []

    def stream(**kwargs):
        seen.append([tool.name for tool in kwargs["tools"]])
        return reply(text="ready")

    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream)
    one_turn(cfg, "system", [{"role": "user", "content": "hi"}], runtime.Telemetry(None),
                     tool_registry=build_default_registry().select(["shell:lazy"]),
                     tool_context=ToolContext(cwd=tmp_path))
    assert seen == [["tool_discovery"]]


@pytest.mark.parametrize("cwd", [None, "elsewhere"])
def test_a_surface_saved_under_this_scope_is_restored(tmp_path, monkeypatch, cwd):
    """A surface saved before the directory left the scope carries its
    directory; it is restored in any other."""
    cfg = config(tmp_path)
    memory.append_tool_surface(cfg.session_file, {
        "version": 1, "agent_id": cfg.agent_id, **({"cwd": cwd} if cwd else {}),
        "ids": ["native:shell"], "mcp_sources": []})
    seen = []

    def stream(**kwargs):
        seen.append(sorted(tool.name for tool in kwargs["tools"]))
        return reply(text="ready")

    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream)
    one_turn(replace(cfg), "system", [{"role": "user", "content": "hi"}], runtime.Telemetry(None),
                     tool_registry=build_default_registry().select(["shell:lazy"]),
                     tool_context=ToolContext(cwd=tmp_path))
    assert seen == [["shell", "tool_discovery"]]


# --------------------------------------------------------------------------
# SurfaceJournal
# --------------------------------------------------------------------------

class _Registry:
    def __init__(self, state):
        self.state = state
        self.restored = []
        self.on_change = None

    async def restore(self, saved):
        self.restored.append(saved)
        self.state = {"ids": saved["ids"], "mcp_sources": saved["mcp_sources"]}

    def snapshot(self):
        return self.state

    def adopt_published(self, specs):
        pass


def _journal(path, registry, tmp_path, agent="agent", unsaved=None):
    return SurfaceJournal(path, {} if unsaved is None else unsaved, agent_id=agent, registry=registry)


def _scope(tmp_path):
    return {"version": 1, "agent_id": "agent"}


def test_restore_takes_the_surface_saved_under_the_same_scope(tmp_path):
    path = tmp_path / "session.jsonl"
    saved = {**_scope(tmp_path), "ids": ["native:shell"], "mcp_sources": []}
    memory.append_tool_surface(path, saved)
    registry = _Registry({"ids": [], "mcp_sources": []})
    journal = _journal(path, registry, tmp_path)
    asyncio.run(journal.restore())
    assert registry.restored == [saved]
    assert registry.on_change == journal.on_change


def test_restore_skips_a_surface_saved_under_another_scope(tmp_path):
    path = tmp_path / "session.jsonl"
    memory.append_tool_surface(path, {**_scope(tmp_path), "agent_id": "other",
                                      "ids": ["native:shell"], "mcp_sources": []})
    registry = _Registry({"ids": [], "mcp_sources": []})
    asyncio.run(_journal(path, registry, tmp_path).restore())
    assert registry.restored == []


def test_the_latest_surface_is_restored_wherever_it_was_saved_until_a_reset(tmp_path):
    path = tmp_path / "session.jsonl"
    saved = {**_scope(tmp_path), "ids": ["native:shell"], "mcp_sources": []}
    memory.append_tool_surface(path, {**saved, "ids": ["native:read"]})
    memory.append_tool_surface(path, {**saved, "cwd": str(tmp_path / "other"), "ids": ["native:write"]})
    registry = _Registry({"ids": [], "mcp_sources": []})

    asyncio.run(_journal(path, registry, tmp_path).restore())

    assert [state["ids"] for state in registry.restored] == [["native:write"]]
    memory.append_mark(path, "session_reset")
    registry = _Registry({"ids": [], "mcp_sources": []})
    asyncio.run(_journal(path, registry, tmp_path).restore())
    assert registry.restored == []


def test_a_change_is_appended_once_under_the_scope(tmp_path):
    path = tmp_path / "session.jsonl"
    registry = _Registry({"ids": [], "mcp_sources": []})
    journal = _journal(path, registry, tmp_path)
    asyncio.run(journal.restore())
    journal.on_change({"ids": [], "mcp_sources": []})
    assert memory.load_tool_surface(path) is None
    loaded = {"ids": ["native:shell"], "mcp_sources": []}
    journal.on_change(loaded)
    journal.on_change(dict(loaded))
    lines = path.read_text().splitlines()
    assert len(lines) == 1
    assert memory.load_tool_surface(path) == {**_scope(tmp_path), **loaded}


def test_a_devnull_session_is_never_read_or_written(tmp_path, monkeypatch):
    touched = []
    monkeypatch.setattr(memory, "load_tool_surface", lambda path: touched.append(("load", path)))
    monkeypatch.setattr(memory, "append_tool_surface", lambda path, state: touched.append(("append", path)))
    monkeypatch.setattr(memory, "load_tool_list", lambda path, scope: touched.append(("load", path)))
    registry = _Registry({"ids": [], "mcp_sources": []})
    journal = _journal(Path(os.devnull), registry, tmp_path)
    asyncio.run(journal.restore())
    journal.on_change({"ids": ["native:shell"], "mcp_sources": []})
    assert touched == []
    assert registry.restored == []


def test_an_unsaved_session_keeps_its_surface_from_turn_to_turn(tmp_path):
    """`js -n`: the `/tools` change and the loads are the session's own, on its context."""
    context = ToolContext(cwd=tmp_path)
    first = _Registry({"ids": [], "mcp_sources": []})
    journal = _journal(Path(os.devnull), first, tmp_path, unsaved=context.unsaved_surfaces)
    asyncio.run(journal.restore())
    journal.on_change({"ids": ["native:shell"], "mcp_sources": []})
    journal.record_operator({"add": [], "lazy": ["ptyd__term_start"], "remove": []})

    later = _Registry({"ids": [], "mcp_sources": []})
    asyncio.run(_journal(Path(os.devnull), later, tmp_path, unsaved=context.unsaved_surfaces).restore())
    [restored] = later.restored
    assert restored["ids"] == ["native:shell"]
    assert restored["operator"] == {"add": [], "lazy": ["ptyd__term_start"], "remove": []}
    # Another agent's surface is its own, and so is another session's of the same agent (two subagents of one task call).
    for agent, unsaved in (("other", context.unsaved_surfaces), ("agent", ToolContext(cwd=tmp_path).unsaved_surfaces)):
        elsewhere = _Registry({"ids": [], "mcp_sources": []})
        asyncio.run(_journal(Path(os.devnull), elsewhere, tmp_path, agent=agent, unsaved=unsaved).restore())
        assert elsewhere.restored == []
