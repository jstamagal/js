"""Opt-in --lock: one locked run per agent at a time.

The lock is an flock on var/cache/agents/<agent>/run.lock, held until the process exits,
so a crash or kill releases it. Commands the agent starts do not inherit it. Runs without --lock never
look at it.
"""

from __future__ import annotations

from . import messages as msgs, oslock, paths


class Busy(Exception):
    pass


_held: list[int] = []


def acquire(agent_id: str) -> None:
    path = paths.agent_cache_dir(agent_id) / "run.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()
    try:
        _held.append(oslock.take(path, oslock.EXCLUSIVE, wait=False))
    except oslock.Busy as exc:
        raise Busy(msgs.AGENT_LOCK_ANOTHER_LOCK_RUN_OF_AGENT_IS_RUNNING.format(agent_id=agent_id, path=path)) from exc
