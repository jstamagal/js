"""Counts finished subagents too; the main agent's call is not refused, even above
SUBAGENT_TREE_MAX. `refusal` does not await, so siblings that start at once cannot pass the cap
together."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .. import settings as _settings
from .sanitize import int_or_default

if TYPE_CHECKING:
    from .core import ToolContext
    from .task_jobs import Worker


def tree_cap(context: ToolContext) -> int:
    return int_or_default(context.subagent_tree_max, _settings.default_value("SUBAGENT_TREE_MAX"), minimum=0)


def held(starter: Worker | None, tree_max: int) -> tuple[int, int]:
    """Subagents in the starter's tree and its cap; a 0 cap means none."""
    if starter is None:
        return 0, tree_max
    root = starter.job.root()
    return len(root.nodes()), root.tree_max


def room(count: int, cap: int) -> int | None:
    return None if cap <= 0 else max(0, cap - count)


def left(context: ToolContext) -> int | None:
    if context.task_depth == 0:
        return None
    return room(*held(context.task_worker, tree_cap(context)))


def refusal(context: ToolContext, n: int) -> str | None:
    more = left(context)
    if more is None or n <= more:
        return None
    _count, cap = held(context.task_worker, tree_cap(context))
    return (f"ERROR: subagent budget: this call would start {n} and you may start "
            f"{'none' if more == 0 else f'at most {more}'}: "
            f"your tree has {more} of {cap} starts left (SUBAGENT_TREE_MAX). "
            "Do the work yourself, or start fewer.")
