"""Flock held until js exits or execs (/new, session switch); commands it starts do not inherit
it."""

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
