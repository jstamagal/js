"""The session file's record of a turn's tool surface: the tools the model
loaded, and the tool list its calls send. Both come back under the same agent
when the next turn starts, in any directory. With -n (session file os.devnull)
they are kept on the turn's context (`ToolContext.unsaved_surfaces`)."""

from __future__ import annotations

import os
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from . import memory


class SurfaceJournal:
    def __init__(self, session_file: Path | str | None, unsaved: dict[str, dict], *, agent_id: str, registry: Any):
        self._file = None if session_file is None or str(session_file) == os.devnull else session_file
        self._unsaved = unsaved.setdefault(agent_id, {})
        self._scope = {"version": 1, "agent_id": agent_id}
        self._registry = registry
        self._prior = memory.load_tool_surface(self._file, scope=self._scope) if self._file else self._unsaved.get("surface")
        self._last: dict | None = None

    def _append(self, state: dict) -> None:
        self._prior = state
        if self._file:
            memory.append_tool_surface(self._file, state)
        else:
            self._unsaved["surface"] = state

    @property
    def saved(self) -> dict:
        return dict(self._prior or {})

    def record_operator(self, change: dict, unloaded: Iterable[str] = ()) -> None:
        """Append the saved surface with the operator's `/tools` change in
        place of its own; an empty ``change`` leaves the agent's own set.
        The tools named in ``unloaded`` are off its loaded set."""
        state = {"ids": [], "mcp_sources": [], **self.saved, **self._scope}
        state.pop("operator", None)
        # The servers of MCP tools the change adds, so a resume connects them.
        state["mcp_sources"] = sorted({*state["mcp_sources"], *self._registry.snapshot()["mcp_sources"]})
        gone = {f"{kind}:{name}" for name in unloaded for kind in ("native", "mcp")}
        state["ids"] = [item for item in state["ids"] if item not in gone]
        if change:
            state["operator"] = change
        self._append(state)

    async def restore(self) -> None:
        """Restore the surface saved under this scope, then journal every
        change the registry reports."""
        if self._prior is not None:
            await self._registry.restore(self._prior)
        listed = memory.load_tool_list(self._file, scope=self._scope) if self._file else self._unsaved.get("specs")
        if listed is not None:
            self._registry.adopt_published(listed)
        self._registry.on_publish = self.on_publish
        self._last = self._registry.snapshot()
        self._registry.on_change = self.on_change

    def on_publish(self, specs: list[dict]) -> None:
        """Later turns resend these specs to keep the provider's cached prefix;
        without tool_discovery, changes republish."""
        if self._file:
            memory.append_tool_list(self._file, {**self._scope, "specs": specs})
        else:
            self._unsaved["specs"] = specs

    def on_change(self, state: dict) -> None:
        if state != self._last:
            self._last = state
            self._append({**self._scope, **state})
