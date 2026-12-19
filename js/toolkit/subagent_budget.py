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

A start is admitted as its job opens (`admit`, run by `task_jobs.open_job`
under the jobs' lock), so siblings starting at once never take more than
the tree has: the new nodes count from that moment.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from .. import settings as _settings
from .sanitize import int_or_default

if TYPE_CHECKING:
    from .task_jobs import Worker


def tree_cap(context) -> int:
    """SUBAGENT_TREE_MAX as ``context`` has it."""
    return int_or_default(getattr(context, "subagent_tree_max", None),
                          _settings.default_value("SUBAGENT_TREE_MAX"), minimum=0)


def held(starter: Worker | None, tree_max: int) -> tuple[int, int]:
    """How many subagents the tree of ``starter`` holds now and its cap (0
    is none); a starter outside any tree holds none under ``tree_max``."""
    if starter is None:
        return 0, tree_max
    root = starter.job.root()
    return len(root.nodes()), root.tree_max


def left(starter: Worker | None, tree_max: int) -> int | None:
    """How many more subagents ``starter`` may start now; None when nothing
    caps it. ``tree_max`` is the cap of a starter outside any tree."""
    return room(*held(starter, tree_max))


def room(count: int, cap: int) -> int | None:
    """How many more subagents a tree holding ``count`` under ``cap`` (0 is
    none) may start; None when nothing caps it."""
    return None if cap <= 0 else max(0, cap - count)


def admit(context, n: int) -> Callable[[], str | None] | None:
    """The check a job of ``n`` subagents started from ``context`` must pass
    as it opens: the refusal when the tree has room for fewer than ``n``, else None.
    None for the main agent's call, which starts a tree and is never refused."""
    if getattr(context, "task_depth", 0) == 0:
        return None
    starter = getattr(context, "task_worker", None)
    tree_max = tree_cap(context)

    def check() -> str | None:
        room = left(starter, tree_max)
        return refusal(starter, n, tree_max) if room is not None and n > room else None

    return check


def refusal(starter: Worker | None, n: int, tree_max: int) -> str:
    """The task call's answer when ``n`` starts are more than ``starter`` has."""
    room = left(starter, tree_max) or 0
    count, cap = held(starter, tree_max)
    more = "none" if room == 0 else f"at most {room}"
    return (f"ERROR: subagent budget: this call would start {n} and you may start {more}: "
            f"your tree has {max(0, cap - count)} of {cap} starts left (SUBAGENT_TREE_MAX). "
            "Do the work yourself, or start fewer.")
