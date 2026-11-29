"""How many subagents a tree of them may start, and where each one stands in it.

A tree is one `task` call of the main agent (depth 0) and everything below
it: the workers that call starts and every subagent they start, at any depth.
Two caps hold it, read from the settings of the context that starts:

- SUBAGENT_TREE_MAX: the most subagents one tree holds, its own workers
  included. The main agent's call is never refused by it: its workers count,
  and what they leave is what all of them may start between them.
- SUBAGENT_CHILDREN_MAX: the most subagents one subagent starts over its run.

0 is no cap for either. SUBAGENT_DEPTH_MAX (how deep) and SUBAGENT_WORKERS_MAX
(how many run at once, `subagent_gate`) are separate.

Each subagent's context carries its `Place`: its tree, its depth and how many
it has started. A start is reserved before the subagents run, under the tree's
lock, so siblings starting at once never take more than the tree has.
"""

from __future__ import annotations

import threading
from contextvars import ContextVar
from dataclasses import dataclass, field

from .. import settings as _settings
from .sanitize import int_or_default


@dataclass
class Tree:
    """One tree of subagents: how many it holds and its cap (0 is none)."""

    limit: int
    started: int = 0
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)

    def left(self) -> int | None:
        """Starts the tree has left; None with no cap."""
        return None if self.limit <= 0 else max(0, self.limit - self.started)


@dataclass
class Place:
    """Where one subagent stands: its tree, its depth (1 for a worker of the
    main agent), the place of the subagent that started it, how many it has
    started itself and how many run below it in all."""

    tree: Tree
    depth: int
    parent: Place | None = None
    started: int = 0
    below: int = 0

    def count(self, n: int) -> None:
        """Record ``n`` subagents started by this one."""
        self.started += n
        place: Place | None = self
        while place is not None:
            place.below += n
            place = place.parent


# The place of the subagent a fan-out coroutine is about to run; set by the
# coroutine the fan-out schedules, read once by the subagent's turn.
PLACE: ContextVar[Place | None] = ContextVar("js_subagent_place", default=None)


def tree_cap(context) -> int:
    """SUBAGENT_TREE_MAX as ``context`` has it."""
    return int_or_default(getattr(context, "subagent_tree_max", None),
                          _settings.default_value("SUBAGENT_TREE_MAX"), minimum=0)


def children_cap(context) -> int:
    """SUBAGENT_CHILDREN_MAX as ``context`` has it."""
    return int_or_default(getattr(context, "subagent_children_max", None),
                          _settings.default_value("SUBAGENT_CHILDREN_MAX"), minimum=0)


def can_start(place: Place, children_max: int) -> int | None:
    """How many more subagents ``place`` may start now; None when nothing caps it."""
    mine = None if children_max <= 0 else max(0, children_max - place.started)
    tree = place.tree.left()
    if mine is None:
        return tree
    return mine if tree is None else min(mine, tree)


def reserve(context, n: int) -> tuple[Tree, Place | None, str | None]:
    """Reserve ``n`` starts for a fan-out of ``context``: the tree the new
    subagents join, the place of the one starting them (None for the main
    agent), and the refusal when the caps leave fewer than ``n``.

    The main agent's call starts a tree of its own and is never refused. A
    subagent with no place yet (a context built outside a fan-out) is the
    root of a tree of its own."""
    if getattr(context, "task_depth", 0) == 0:
        tree = Tree(limit=tree_cap(context), started=n)
        return tree, None, None
    place = getattr(context, "subagent_place", None)
    if place is None:
        place = Place(Tree(limit=tree_cap(context)), depth=getattr(context, "task_depth", 1))
        context.subagent_place = place
    children_max = children_cap(context)
    with place.tree.lock:
        left = can_start(place, children_max)
        if left is not None and n > left:
            return place.tree, place, refusal(place, n, children_max)
        place.tree.started += n
        place.count(n)
    return place.tree, place, None


def refusal(place: Place, n: int, children_max: int) -> str:
    """The task call's answer when ``n`` starts are more than ``place`` has."""
    left = can_start(place, children_max) or 0
    parts = []
    if children_max > 0:
        parts.append(f"you have started {place.started} of your {children_max} (SUBAGENT_CHILDREN_MAX)")
    tree_left = place.tree.left()
    if tree_left is not None:
        parts.append(f"your tree has {tree_left} of {place.tree.limit} starts left (SUBAGENT_TREE_MAX)")
    more = "none" if left == 0 else f"at most {left}"
    return (f"ERROR: subagent budget: this call would start {n} and you may start {more}: "
            f"{'; '.join(parts)}. Do the work yourself, or start fewer.")
