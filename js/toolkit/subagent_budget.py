"""How many subagents a tree of them may start, counted on the task tree.

A tree is one `task` call of the main agent (depth 0) and everything below
it: the workers that call starts and every subagent they start, at any depth.
Its one record is the task tree (`task_jobs`): a root job, its workers, and
the jobs their turns open, so what the budget counts and what the task tool
lists are the same nodes. SUBAGENT_TREE_MAX holds it: the most subagents one
tree holds, its own workers included; the cap its root call's context had
(`TaskJob.tree_max`), 0 for none. The main agent's call is never refused by
it: its workers count, and what they leave is what all of them may start
between them. SUBAGENT_DEPTH_MAX (how deep) and SUBAGENT_WORKERS_MAX (how many
run at once, `subagent_gate`) are separate.

A start is admitted as its job opens (`refusal`, read by `task_jobs.open_job`
under the jobs' lock), so siblings starting at once never take more than
the tree has: the new nodes count from that moment.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from .. import settings as _settings
from .sanitize import int_or_default

if TYPE_CHECKING:
    from .core import ToolContext
    from .task_jobs import Worker


def tree_cap(context: ToolContext) -> int:
    """SUBAGENT_TREE_MAX as ``context`` has it."""
    return int_or_default(context.subagent_tree_max, _settings.default_value("SUBAGENT_TREE_MAX"), minimum=0)


def held(starter: Worker | None, tree_max: int) -> tuple[int, int]:
    """How many subagents the tree of ``starter`` holds now and its cap (0
    is none); a starter outside any tree holds none under ``tree_max``."""
    if starter is None:
        return 0, tree_max
    root = starter.job.root()
    return len(root.nodes()), root.tree_max


def room(count: int, cap: int) -> int | None:
    """How many more subagents a tree holding ``count`` under ``cap`` (0 is
    none) may start; None when nothing caps it."""
    return None if cap <= 0 else max(0, cap - count)


def left(context: ToolContext) -> int | None:
    """How many more subagents ``context`` may start now; None when nothing
    caps it: the main agent's call starts a tree of its own."""
    if context.task_depth == 0:
        return None
    return room(*held(context.task_worker, tree_cap(context)))


def refusal(context: ToolContext, n: int) -> str | None:
    """The task call's answer when ``n`` starts are more than ``context``
    has; None when they fit."""
    more = left(context)
    if more is None or n <= more:
        return None
    _count, cap = held(context.task_worker, tree_cap(context))
    return (f"ERROR: subagent budget: this call would start {n} and you may start "
            f"{'none' if more == 0 else f'at most {more}'}: "
            f"your tree has {more} of {cap} starts left (SUBAGENT_TREE_MAX). "
            "Do the work yourself, or start fewer.")
