"""Swarm timing inputs are validated before isolated room state changes."""

import math

import pytest

from js import swarm
from js.toolkit import ToolContext, bus_tools
from js.toolkit.core import call_tool


def _bus(name: str, context, **args):
    """What the bus tool ``name`` answers a call with ``args``."""
    tool = {tool.name: tool for tool in bus_tools.tools()}[name]
    return call_tool(tool, args, context)


@pytest.mark.parametrize("ttl", [math.nan, math.inf, -math.inf, 1e300])
def test_invalid_claim_expiry_leaves_serialized_state_unchanged(tmp_path, ttl):
    room = swarm.Room(tmp_path / "bus")
    room.claim("existing", "alice", 60)
    room.post_cell("alice", "work")
    before = {path.name: path.read_bytes() for path in room.root.glob("*.json")}
    with pytest.raises(ValueError):
        room.claim("key", "alice", ttl)
    assert {path.name: path.read_bytes() for path in room.root.glob("*.json")} == before
    assert "key" not in room.claims()


def test_claim_tool_rejects_bad_expiry_without_mutation(tmp_path):
    agent = swarm.Agent(tmp_path / "bus" / "alice")
    context = ToolContext(cwd=tmp_path)
    context.seat = agent
    before = agent.room.claims()
    result = _bus("claim", context, key="key", ttl=1e300)
    assert result.startswith("ERROR")
    assert agent.room.claims() == before


@pytest.mark.parametrize("ttl", [60, 0, -5, 0.25])
def test_claim_finite_duration_is_never_over_at_once(tmp_path, monkeypatch, ttl):
    room = swarm.Room(tmp_path / "bus")
    monkeypatch.setattr(swarm.time, "time", lambda: 100.0)
    yours, holder, expires = room.claim("key", "alice", ttl)
    assert (yours, holder) == (True, "alice")
    assert expires == 160 if ttl == 60 else expires > 100


@pytest.mark.parametrize("seconds", [math.nan, math.inf, -math.inf, 1e300])
def test_invalid_direct_alarm_leaves_existing_deadline_unchanged(tmp_path, seconds):
    agent = swarm.Agent(tmp_path / "bus" / "alice")
    agent.wake_me(60)
    before = agent.alarm
    with pytest.raises(ValueError):
        agent.wake_me(seconds)
    assert agent.alarm == before


@pytest.mark.parametrize("seconds", ["nan", "inf", "-inf", 1e300])
@pytest.mark.parametrize("pending", [False, True])
def test_alarm_tool_rejects_invalid_duration_before_pending_check(tmp_path, seconds, pending):
    agent = swarm.Agent(tmp_path / "bus" / "alice")
    context = ToolContext(cwd=tmp_path)
    context.seat = agent
    if pending:
        agent.wake_me(60)
    before = agent.alarm
    assert _bus("wake_me", context, seconds=seconds).startswith("ERROR")
    assert agent.alarm == before


def test_finite_alarm_and_zero_clear_keep_existing_semantics(tmp_path, monkeypatch):
    agent = swarm.Agent(tmp_path / "bus" / "alice")
    monkeypatch.setattr(swarm.time, "monotonic", lambda: 100.0)
    agent.wake_me(0.25)
    assert agent.alarm == 100.25
    agent.wake_me(0)
    assert agent.alarm is None
    agent.wake_me(5)
    agent.wake_me(-1)
    assert agent.alarm is None
