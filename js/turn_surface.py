"""The session file's record of a turn's tool surface.

A lazy registry changes its surface as the model loads tools. `SurfaceJournal`
appends each new surface to the session file under a scope (the agent), and
restores the last one saved under the same scope when the next turn starts.
It also keeps the tool list the chat's model calls send, as it was first sent
(`TurnToolSurface.request_specs`): every later turn and launch sends those
bytes, so the provider's cached prefix holds.
The working directory is not part of it: the chat keeps its loads and the
operator's `/tools` change across `/cd`. (A surface saved before carries the
directory it was saved in; that field is ignored.) A session file of
os.devnull (`-n`) is never read or written: such a session's surface is held
in this process (`_UNSAVED`), so its `/tools` change and its loads still last
from one turn to the next.
"""

from __future__ import annotations

import os
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from . import memory

# The last surface of each unsaved session's agent, in this process, and the
# tool list its model calls send.
_UNSAVED: dict[str, dict] = {}
_UNSAVED_LISTS: dict[str, list[dict]] = {}


def forget_unsaved() -> None:
    """Drop the unsaved sessions' surfaces: the state a new process starts in."""
    _UNSAVED.clear()
    _UNSAVED_LISTS.clear()


class SurfaceJournal:
    def __init__(self, session_file: Path | str | None, *, agent_id: str, registry: Any):
        unsaved = session_file is not None and Path(session_file).resolve() == Path(os.devnull)
        if unsaved:
            session_file = None
        self._file = session_file
        self._scope = {"version": 1, "agent_id": agent_id}
        self._unsaved = agent_id if unsaved else None
        self._registry = registry
        self._prior = (memory.load_tool_surface(session_file, scope=self._scope) if session_file is not None
                       else _UNSAVED.get(self._unsaved) if self._unsaved is not None else None)
        self._last: dict | None = None

    def _append(self, state: dict) -> None:
        if self._file is not None:
            memory.append_tool_surface(self._file, state)
        elif self._unsaved is not None:
            _UNSAVED[self._unsaved] = state

    @property
    def saved(self) -> dict:
        """The surface saved under this scope, or an empty one."""
        return dict(self._prior or {})

    def record_operator(self, change: dict, unloaded: Iterable[str] = ()) -> None:
        """Append the saved surface with the operator's `/tools` change in
        place of its own; an empty ``change`` leaves the agent's own set.
        The tools named in ``unloaded`` are off its loaded set."""
        state = {"ids": [], "mcp_sources": [], **self.saved, **self._scope}
        state.pop("operator", None)
        state.pop("cwd", None)
        # The servers of MCP tools the change adds, so a resume connects them.
        sources = self._registry.snapshot().get("mcp_sources", [])
        if isinstance(state["mcp_sources"], list) and isinstance(sources, list):
            state["mcp_sources"] = sorted(set(state["mcp_sources"]) | set(sources))
        gone = {f"{kind}:{name}" for name in unloaded for kind in ("native", "mcp")}
        if gone and isinstance(state["ids"], list):
            state["ids"] = [item for item in state["ids"] if item not in gone]
        if change:
            state["operator"] = change
        self._append(state)
        self._prior = state

    async def restore(self) -> None:
        """Restore the surface saved under this scope, then journal every
        change the registry reports."""
        prior = self._prior
        if prior is not None and all(prior.get(k) == v for k, v in self._scope.items()):
            await self._registry.restore(prior)
        if hasattr(self._registry, "adopt_published"):
            listed = (memory.load_tool_list(self._file, scope=self._scope) if self._file is not None
                      else _UNSAVED_LISTS.get(self._unsaved) if self._unsaved is not None else None)
            if listed is not None:
                self._registry.adopt_published(listed)
            self._registry.on_publish = self.on_publish
        self._last = self._registry.snapshot()
        self._registry.on_change = self.on_change

    def on_publish(self, specs: list[dict]) -> None:
        """Keep ``specs``, the tool list the chat's model calls now send, so
        every later turn and launch of it sends the same bytes."""
        if self._file is not None:
            memory.append_tool_list(self._file, {**self._scope, "specs": specs})
        elif self._unsaved is not None:
            _UNSAVED_LISTS[self._unsaved] = specs

    def on_change(self, state: dict) -> None:
        """Append ``state`` when it differs from the last surface seen."""
        if state == self._last:
            return
        self._prior = {**self._scope, **state}
        self._append(self._prior)
        self._last = state
