"""The swarm bus (js.swarm): inboxes, delivery at tool boundaries, sleep and
wake; and the runner (js.swarm_run) that runs every agent in one process."""

from __future__ import annotations

import asyncio
import io
import json
import os
import re
import select
import sys
import threading
import time
from pathlib import Path

import ai
import ai.types.usage
import pytest
from ai.providers import history_utils
from turn_driver import one_turn

from js import (
    board,
    history_record,
    memory,
    messages as msgs,
    model_roles,
    runtime,
    session_store,
    swarm,
    swarm_run,
)
from js.config import Config
from js.conversation import Conversation
from js.model_client import ModelStreamResult, ModelToolCall
from js.toolkit import ToolContext, bus_tools
from js.toolkit.core import Tool, call_tool
from js.toolkit.registry import ToolRegistry

# --------------------------------------------------------------------------
# the bus
# --------------------------------------------------------------------------

def _bus(name: str, context, **args):
    """What the bus tool ``name`` answers a call with ``args``."""
    tool = {tool.name: tool for tool in bus_tools.tools()}[name]
    return call_tool(tool, args, context)


def test_send_lands_in_each_target_inbox_and_the_log(tmp_path):
    room = swarm.Room(tmp_path / "bus")
    for name in ("a", "b", "c"):
        room.join(name)
    one = room.send("a", "b", "psst")
    everyone = room.send("a", "*", "hello all")
    assert (one.seq, everyone.seq) == (1, 2)
    assert [m.seq for m in room.join("b").drain()] == [1, 2]
    assert [m.seq for m in room.join("c").drain()] == [2]
    assert room.join("a").drain() == []  # a broadcast skips its sender
    assert [json.loads(line)["seq"] for line in room.log.read_text().splitlines()] == [1, 2]


def test_a_message_waits_for_an_agent_that_has_not_joined_yet(tmp_path):
    room = swarm.Room(tmp_path / "bus")
    room.send("runner", "late", "opener")
    assert [m.body for m in room.join("late").drain()] == ["opener"]


def test_an_agent_answers_every_rollcall_while_it_is_there_and_none_once_it_retired(tmp_path):
    agent = swarm.Agent(tmp_path / "bus" / "a")
    room = agent.room
    # Two at once, as two programs that look at one bus call them.
    first, second = room.ping(), room.ping()
    for stamp in (second, first):
        answer = room.answered("a", stamp)
        assert (answer["ping"], answer["pid"], answer["state"]) == (stamp, os.getpid(), "working")
    assert not agent.inbox.pending() and not room.log.exists()
    agent.retire("done")
    assert room.answered("a", first) is None


def test_a_message_to_a_name_with_no_agent_makes_no_member(tmp_path):
    agent = swarm.Agent(tmp_path / "bus" / "a")
    (tmp_path / "bus" / "a" / "asleep").touch()
    agent.room.send("steer", "typo", "hello")
    assert agent.room.members() == ["a"]
    assert [(m["name"], m["state"]) for m in swarm.standing(agent.room)] == [("a", "asleep")]
    assert agent.room.quiet() is True


_KILLED = """
import os, sys
from js import swarm
agent = swarm.Agent(sys.argv[1])
(agent.room.root / agent.name / "asleep").touch()
print("up", flush=True)
sys.stdin.read()
"""


def test_a_killed_agent_is_no_member_and_the_next_of_its_name_is_not_asleep(tmp_path):
    import subprocess

    room = swarm.Room(tmp_path / "bus")
    child = subprocess.Popen([sys.executable, "-c", _KILLED, str(room.root / "a")], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE)
    try:
        assert child.stdout.readline() == b"up\n"
        assert room.members() == ["a"] and room.quiet() is True
        with pytest.raises(ValueError):  # the seat is taken: below, once it is free, the same call takes it
            swarm.Agent(room.root / "a")
    finally:
        child.kill()
        child.communicate()
    assert room.members() == [] and room.quiet() is False
    again = swarm.Agent(room.root / "a")
    assert room.asleep(again.name) is False


def test_drain_hands_each_message_over_once_in_seq_order(tmp_path):
    room = swarm.Room(tmp_path / "bus")
    inbox = room.join("a")
    for i in range(3):
        room.send("b", "a", f"m{i}")
    assert [m.body for m in inbox.drain()] == ["m0", "m1", "m2"]
    assert inbox.drain() == []


def test_wait_returns_when_a_message_lands_and_empty_on_timeout(tmp_path):
    room = swarm.Room(tmp_path / "bus")
    inbox = room.join("a")
    assert inbox.wait(timeout=0.3) == []
    threading.Timer(0.2, lambda: room.send("b", "a", "ping")).start()
    started = time.monotonic()
    assert [m.body for m in inbox.wait(timeout=5)] == ["ping"]
    assert time.monotonic() - started < 2


# --------------------------------------------------------------------------
# delivery at the tool boundary (the steer hook, see tests/test_steering.py)
# --------------------------------------------------------------------------

def _cfg(tmp_path):
    base = tmp_path / "s" / "a"
    return Config(
        agent_id="a", agent_dir=base, model="offline-test-model", provider_id=None,
        provider_base_url=None, provider_api_key=None, reasoning_effort=None, max_output_tokens=None,
        max_bash_output_bytes=65536, max_tool_result_bytes=65536,
        fetch_timeout_s=5, history_file=base / ".history",
        sessions_dir=base, session_file=base / "auto" / "session.jsonl", prompts_dir=tmp_path / "p" / "a",
    )


def _text(text: str) -> ModelStreamResult:
    return ModelStreamResult(text=text, tool_calls=[], reasoning="",
                             usage=ai.types.usage.Usage(input_tokens=1, output_tokens=1),
                             finish_reason="stop", assistant_message=ai.assistant_message(text))


def _call(name: str, call_id: str, **args) -> ModelStreamResult:
    message = ai.types.messages.Message(
        role="assistant",
        parts=[ai.types.messages.ToolCallPart(tool_call_id=call_id, tool_name=name, tool_args=json.dumps(args))],
    )
    return ModelStreamResult(text="", tool_calls=[ModelToolCall(id=call_id, name=name, arguments=json.dumps(args))],
                             reasoning="", usage=ai.types.usage.Usage(input_tokens=1, output_tokens=1),
                             finish_reason="tool_calls", assistant_message=message)


def test_inbox_messages_reach_the_model_at_the_tool_boundary(monkeypatch, tmp_path):
    agent = swarm.Agent(tmp_path / "bus" / "a")
    seen: list[list] = []

    async def model(**kwargs):
        convo = kwargs["messages"]
        history_utils.validate(convo)
        seen.append(list(convo))
        return _call("probe", "c1") if len(seen) == 1 else _text("done")

    def probe() -> str:
        agent.room.send("bob", "a", "look left")  # lands while the tool runs
        return "probed"

    monkeypatch.setattr(runtime.model_client, "stream_model_async", model)
    registry = ToolRegistry(tools=(Tool("probe", "Probe.", probe, {}),), aliases={})
    messages = [{"role": "user", "content": "go"}]

    one_turn(_cfg(tmp_path), "SYS", messages, runtime.Telemetry(),
                     tool_registry=registry, tool_context=ToolContext(cwd=tmp_path), suppress_output=True,
                     steer=agent.steer)

    assert [m["role"] for m in messages] == ["user", "assistant", "tool", "user", "assistant"]
    assert messages[3].get("steered") is True and messages[3]["author"] == "bob"
    assert "bob" in messages[3]["content"] and "look left" in messages[3]["content"]


def test_what_the_bus_brings_is_not_the_users(tmp_path):
    agent = swarm.Agent(tmp_path / "bus" / "a")
    one, two = agent.room.send("b", "a", "done"), agent.room.send("c", "a", "me too")
    assert history_record.author(agent.wake_message([one])) == "b"
    assert history_record.author(agent.wake_message([one, two])) == "js"
    assert history_record.author(board.handover(["a task ended"])) == "js"


def test_only_what_a_person_sends_lets_a_limited_login_be_asked_again(tmp_path, monkeypatch):
    agent, other = swarm.Agent(tmp_path / "bus" / "a"), swarm.Agent(tmp_path / "bus" / "b")
    runner = swarm_run.Runner(agent.room.root, [], None, io.StringIO())
    monkeypatch.setattr(runner, "add", lambda spec: None)
    runner.ended["a"] = swarm_run.AgentSpec("a", "go")

    def cleared(sender: str, kind: str) -> bool:
        model_roles.limited[("Claude", "http://gate")] = "429"
        msg = agent.room.send(sender, "a", "go on", kind)
        runner.act("a", msg) if kind == swarm.RESTART else agent.wake_message([msg])
        return not model_roles.limited

    for kind in ("say", swarm.RESTART):
        assert [cleared(sender, kind) for sender in ("steer", other.name, swarm.LAUNCHER, swarm.CLOCK)] == [
            True, False, False, False]


# --------------------------------------------------------------------------
# the tools --swarm puts on the surface
# --------------------------------------------------------------------------

def test_send_tool_posts_from_the_agent_on_the_context(tmp_path):
    agent, other = swarm.Agent(tmp_path / "bus" / "a"), swarm.Agent(tmp_path / "bus" / "b")
    registry = bus_tools.with_bus_tools(ToolRegistry(tools=(), aliases={}))
    send, who = registry.resolve("send"), registry.resolve("who")
    on_bus = ToolContext(cwd=tmp_path, seat=agent)

    assert not send.handler(to="b", text="hi b", context=on_bus).startswith("ERROR")
    assert [m.body for m in other.inbox.drain()] == ["hi b"]
    roster = who.handler(context=on_bus)
    assert all(re.search(rf"\b{name}\b", roster) for name in ("a", "b"))
    assert swarm.roster(agent.room, "a") in roster  # as "a" sees it
    assert send.handler(to="b", text="x", context=ToolContext(cwd=tmp_path)).startswith("ERROR")


def test_a_subscriber_gets_every_message_of_that_kind(tmp_path):
    room = swarm.Room(tmp_path / "bus")
    for name in ("a", "b", "c"):
        room.join(name)
    room.subscribe("c", "claim")
    room.send("a", "b", "taking the parser", kind="claim")
    room.send("a", "b", "psst")
    room.send("c", "b", "the lexer is mine", kind="claim")  # not echoed to its sender
    assert [m.body for m in room.join("c").drain()] == ["taking the parser"]
    assert [m.body for m in room.join("b").drain()] == ["taking the parser", "psst", "the lexer is mine"]
    room.subscribe("c", "claim", on=False)
    room.send("a", "b", "and the printer", kind="claim")
    assert room.join("c").drain() == []


def test_a_claim_has_one_holder_until_released_or_expired(tmp_path, monkeypatch):
    room = swarm.Room(tmp_path / "bus")
    assert room.claim("parser", "a", ttl=60)[:2] == (True, "a")
    assert room.claim("parser", "b", ttl=60)[:2] == (False, "a")
    assert room.claim("parser", "a", ttl=60)[0] is True  # the holder renews
    assert room.release("parser", "b") is False
    assert room.release("parser", "a") is True
    assert room.claim("parser", "b", ttl=1)[0] is True
    now = time.time()
    monkeypatch.setattr(swarm.time, "time", lambda: now + 5)
    assert room.claim("parser", "a", ttl=60)[:2] == (True, "a")  # b's claim expired
    assert set(room.claims()) == {"parser"}


def test_a_burst_is_one_wake(tmp_path):
    agent = swarm.Agent(tmp_path / "bus" / "a")

    def burst():
        agent.room.send("b", "a", "one")
        time.sleep(0.2)
        agent.room.send("b", "a", "two")

    threading.Timer(0.1, burst).start()
    assert [m.body for m in asyncio.run(agent.sleep_async())] == ["one", "two"]


def test_on_a_bus_with_a_hold_broadcasts_pile_up_into_one_wake_and_a_message_by_name_wakes_at_once(tmp_path):
    agent = swarm.Agent(tmp_path / "bus" / "a")
    agent.room.set_hold(1.0)
    agent.room.send("b", "*", "one")
    threading.Timer(0.4, agent.room.send, ("b", "*", "two")).start()
    started = time.monotonic()
    assert [m.body for m in asyncio.run(agent.sleep_async())] == ["one", "two"]
    assert time.monotonic() - started >= 1.0
    agent.room.send("b", "*", "three")
    agent.room.send("b", "a", "for you")
    started = time.monotonic()
    assert [m.body for m in asyncio.run(agent.sleep_async())] == ["three", "for you"]
    assert time.monotonic() - started < 0.9


def test_a_second_wake_me_leaves_the_pending_alarm_where_it_was(tmp_path):
    agent = swarm.Agent(tmp_path / "bus" / "a")
    context = ToolContext(cwd=tmp_path)
    context.seat = agent
    _bus("wake_me", context, seconds=300)
    alarm = agent.alarm
    _bus("wake_me", context, seconds=600)
    assert agent.alarm == alarm


def test_wake_me_wakes_the_agent_with_a_tick_when_nothing_lands(tmp_path):
    agent = swarm.Agent(tmp_path / "bus" / "a")
    agent.wake_me(0.3)
    started = time.monotonic()
    landed = asyncio.run(agent.sleep_async())
    assert [(m.sender, m.kind) for m in landed] == [(swarm.CLOCK, swarm.TICK)]
    assert 0.2 < time.monotonic() - started < 3
    assert agent.alarm is None


def test_an_alarm_that_comes_due_while_messages_are_held_is_part_of_their_wake(tmp_path):
    agent = swarm.Agent(tmp_path / "bus" / "a")
    agent.room.set_hold(1.0)
    agent.wake_me(0.4)
    agent.room.send("b", "*", "one")
    assert [m.kind for m in asyncio.run(agent.sleep_async())] == ["say", swarm.TICK]
    # Nothing is left of it to wake the next sleep.
    assert agent.alarm is None


def test_quiet_means_every_member_asleep_with_an_empty_inbox(tmp_path):
    room = swarm.Room(tmp_path / "bus")
    assert room.quiet() is False  # nobody on the bus
    a, b = swarm.Agent(tmp_path / "bus" / "a"), swarm.Agent(tmp_path / "bus" / "b")
    assert room.quiet() is False  # both working
    sleepers = [threading.Thread(target=lambda x=x: asyncio.run(x.sleep_async()), daemon=True) for x in (a, b)]
    for t in sleepers:
        t.start()
    deadline = time.monotonic() + 3
    while not (room.asleep("a") and room.asleep("b")) and time.monotonic() < deadline:
        time.sleep(0.02)
    assert room.quiet() is True
    room.send("steer", "a", "go")
    assert room.quiet() is False  # a has mail, then a is awake
    sleepers[0].join(3)
    assert room.asleep("a") is False and room.quiet() is False
    room.send("steer", "b", "go")
    sleepers[1].join(3)


def test_retire_posts_the_handoff_and_leaves_the_bus(tmp_path):
    a, b = swarm.Agent(tmp_path / "bus" / "a"), swarm.Agent(tmp_path / "bus" / "b")
    retire = bus_tools.with_bus_tools(ToolRegistry(tools=(), aliases={})).resolve("retire")
    out = retire.handler(handoff="parser done; lexer left; branch feat/x", context=ToolContext(cwd=tmp_path, seat=a))
    assert not out.startswith("ERROR")
    assert a.stop_seen is True
    assert a.room.members() == ["b"]
    assert [(m.kind, m.body) for m in b.inbox.drain()] == [(swarm.RETIRE, "parser done; lexer left; branch feat/x")]


def test_a_posted_cell_tells_everyone_and_sits_open_on_the_board(tmp_path):
    room = swarm.Room(tmp_path / "bus")
    for name in ("a", "b"):
        room.join(name)
    cell = room.post_cell("a", "write the parser", "in src/parse.py; done when tests pass")
    assert (cell.id, cell.status) == (1, "open")
    assert [(m.kind, m.sender) for m in room.join("b").drain()] == [(swarm.TASK, "a")]
    assert [(c.id, c.status, c.holder) for c in room.cells()] == [(1, "open", "")]


def test_a_taken_cell_has_no_timer_and_opens_when_its_holder_lets_go(tmp_path, monkeypatch):
    room = swarm.Room(tmp_path / "bus")
    room.join("a")
    cell = room.post_cell("a", "write the parser")
    room.claim("src/parse.py", "b", 60)
    assert room.take_cell(cell.id, "b")[:2] == (True, "b")
    assert room.take_cell(cell.id, "c")[:2] == (False, "b")
    now = time.time()
    monkeypatch.setattr(swarm.time, "time", lambda: now + 10 * swarm.CLAIM_TTL_S)
    # Long past the ttl a plain claim has, the task is still b's; the file claim lapsed.
    assert [(c.status, c.holder) for c in room.cells()] == [("taken", "b")]
    assert "src/parse.py" not in room.claims()
    assert room.release_all("b") == [cell.key]
    assert [(c.status, c.holder) for c in room.cells()] == [("open", "")]
    assert room.take_cell(cell.id, "c")[:2] == (True, "c")


def test_finishing_a_cell_frees_it_and_tells_everyone(tmp_path):
    room = swarm.Room(tmp_path / "bus")
    for name in ("a", "b", "c"):
        room.join(name)
    first = room.post_cell("a", "write the parser")
    room.post_cell("a", "write the lexer")
    room.take_cell(first.id, "b")
    room.join("c").drain()
    done = room.finish_cell(first.id, "b", "branch feat/parser @ abc123")
    assert (done.status, done.holder, done.result) == ("done", "b", "branch feat/parser @ abc123")
    assert [(m.kind, m.sender) for m in room.join("c").drain()] == [(swarm.DONE, "b")]
    assert first.key not in room.claims()
    assert {c.id: c.status for c in room.cells()} == {2: "open", 1: "done"}


def test_concurrent_subscriptions_preserve_all_kinds(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    room = swarm.Room(tmp_path / "bus")
    start = threading.Barrier(16)

    def subscribe(index):
        start.wait(timeout=5)
        for number in range(10):
            room.subscribe("a", f"kind-{index}-{number}")

    with ThreadPoolExecutor(max_workers=16) as pool:
        list(pool.map(subscribe, range(16)))
    assert room.subs_of("a") == {f"kind-{i}-{n}" for i in range(16) for n in range(10)}


def test_subscription_readers_see_complete_snapshot(tmp_path, monkeypatch):
    room = swarm.Room(tmp_path / "bus")
    room.subscribe("a", "original")
    rename = os.replace
    observations = []

    def interrupted_write(written, path):
        observations.append(room.subs_of("a"))
        rename(written, path)

    monkeypatch.setattr(os, "replace", interrupted_write)
    room.subscribe("a", "second")
    assert observations == [{"original"}]
    monkeypatch.undo()
    assert room.subs_of("a") == {"original", "second"}
    room.subscribe("a", "original", on=False)
    assert room.subs_of("a") == {"second"}


@pytest.mark.parametrize("case", ["other_holder", "released", "untaken", "done"])
def test_finish_requires_live_holder_and_unfinished_task(tmp_path, monkeypatch, case):
    agent = swarm.Agent(tmp_path / "bus" / "a")
    room = agent.room
    cell = room.post_cell("a", "work")
    if case != "untaken":
        room.take_cell(cell.id, "b" if case == "other_holder" else "a")
    if case == "released":
        room.release_all("a")
    if case == "done":
        room.finish_cell(cell.id, "a", "original")
    before_cells = (room.root / "cells.json").read_bytes()
    before_claims = room.claims()
    before_log = room.log.read_bytes()
    response = _bus("finish_task", ToolContext(cwd=tmp_path, seat=agent), id=cell.id, result="replacement")
    assert response.startswith("ERROR")
    assert (room.root / "cells.json").read_bytes() == before_cells
    assert room.claims() == before_claims
    assert room.log.read_bytes() == before_log


def test_task_tools_work_the_board_from_the_agent_on_the_context(tmp_path):
    a = swarm.Agent(tmp_path / "bus" / "a")
    registry = bus_tools.with_bus_tools(ToolRegistry(tools=(), aliases={}))
    post, take, finish, tasks = (registry.resolve(n) for n in ("post_task", "take_task", "finish_task", "tasks"))
    on_bus = ToolContext(cwd=tmp_path, seat=a)
    assert "1" in post.handler(title="write the parser", body="in src", context=on_bus)
    assert "write the parser" in take.handler(id=1, context=on_bus)
    assert (a.room.cell(1).status, a.room.cell(1).holder) == ("taken", "a")
    assert "7" in take.handler(id=7, context=on_bus)
    assert not finish.handler(id=1, result="done on feat/parser", context=on_bus).startswith("ERROR")
    [cell] = a.room.cells()
    assert (cell.id, cell.status, cell.holder, cell.result) == (1, "done", "a", "done on feat/parser")
    listed = tasks.handler(context=on_bus)
    assert "write the parser" in listed and msgs.SWARM_BOARD_DONE.format(holder="a") in listed


# --------------------------------------------------------------------------
# headless: a turn ends, the agent sleeps, a message wakes it
# --------------------------------------------------------------------------

def _agent_dir(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir(exist_ok=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("JS_DEFAULT_AGENT", "voice")
    monkeypatch.setenv("JS_MODEL", "offline-test-model")
    monkeypatch.setattr(runtime.T, "STOCK_CONTEXT", ToolContext(cwd=tmp_path))
    directory = tmp_path / ".js" / "etc" / "agents" / "voice"
    directory.mkdir(parents=True)
    (directory / "00-role.md").write_text("SYSTEM", encoding="utf-8")


# --------------------------------------------------------------------------
# every agent in one process: python -m js.swarm run SPEC.json
# --------------------------------------------------------------------------

def _spec(tmp_path, agents: list[dict], slots=None) -> str:
    spec = {"root": str(tmp_path / "bus"), "agents": agents}
    if slots is not None:
        spec["slots"] = slots
    path = tmp_path / "spec.json"
    path.write_text(json.dumps(spec))
    return str(path)


def _user_texts(kwargs) -> list[str]:
    return ["".join(p.text for p in m.parts if p.kind == "text") for m in kwargs["messages"] if m.role == "user"]


def _events(out: io.StringIO) -> list[dict]:
    return [json.loads(line) for line in out.getvalue().splitlines()]


def test_run_spec_runs_every_agent_in_one_process_until_each_stops(tmp_path, monkeypatch):
    _agent_dir(tmp_path, monkeypatch)
    room = swarm.Room(tmp_path / "bus")
    turns: dict[str, int] = {"a": 0, "b": 0}

    def stream(**kwargs):
        me = "a" if "a-opener" in _user_texts(kwargs)[0] else "b"
        turns[me] += 1
        if me == "a":
            room.send("a", "b", "ping")                       # b wakes to this
        if sum(turns.values()) == 3:                          # a once, b twice: everyone has worked
            room.send("steer", "*", "enough", kind="stop")
        kwargs["on_text"]("ok")
        return _text("ok")

    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream)
    out = io.StringIO()
    spec = _spec(tmp_path, [{"name": "a", "agent": "voice", "opener": "a-opener", "session": "s-a", "cwd": str(tmp_path)},
                            {"name": "b", "agent": "voice", "opener": "b-opener", "session": "s-b", "cwd": str(tmp_path)}])

    assert swarm_run.run(spec, out=out) == 0

    events = _events(out)
    assert turns == {"a": 1, "b": 2}
    assert all("agent" in e for e in events)
    assert {(e["agent"], e["reason"]) for e in events if e["type"] == "agent_end"} == {("a", "stopped"), ("b", "stopped")}
    assert events[-1]["type"] == "run_end"
    sessions = {e["agent"]: e["session"] for e in events if e["type"] == "agent_start"}
    assert len(memory.load_replay_messages(Path(sessions["b"]))) >= 4   # opener, reply, wake, reply
    assert "ping" in _user_texts_of(memory.load_replay_messages(Path(sessions["b"])))[-1]


def _user_texts_of(messages: list[dict]) -> list[str]:
    return [str(m.get("content") or "") for m in messages if m.get("role") == "user"]


def test_swarm_runner_fails_when_an_agent_cannot_be_configured(tmp_path, monkeypatch):
    def configure(spec):
        raise ValueError("invalid agent configuration")

    monkeypatch.setattr(swarm_run, "_configure", configure)
    out = io.StringIO()
    spec = _spec(tmp_path, [{"name": "a", "opener": "go", "cwd": str(tmp_path)}])

    assert swarm_run.run(spec, out=out) == 1
    events = _events(out)
    assert [(e["agent"], e["reason"]) for e in events if e["type"] == "agent_end"] == [("a", "error")]
    assert events[-1]["exit_code"] == 1


def test_recruit_in_process_adds_an_agent_to_the_same_loop(tmp_path, monkeypatch):
    _agent_dir(tmp_path, monkeypatch)
    room = swarm.Room(tmp_path / "bus")
    seen: list[str] = []

    def stream(**kwargs):
        texts = _user_texts(kwargs)
        me = "twig" if "twig-opener" in texts[0] else "a"
        seen.append(me)
        if me == "a" and seen.count("a") == 1:
            args = json.dumps({"name": "twig", "opener": "twig-opener"})
            message = ai.types.messages.Message(role="assistant", parts=[
                ai.types.messages.ToolCallPart(tool_call_id="c1", tool_name="recruit", tool_args=args)])
            return ModelStreamResult(text="", tool_calls=[ModelToolCall(id="c1", name="recruit", arguments=args)],
                                     reasoning="", usage=ai.types.usage.Usage(input_tokens=1, output_tokens=1),
                                     finish_reason="tool_calls", assistant_message=message)
        if me == "twig":
            room.send("steer", "*", "enough", kind="stop")
        kwargs["on_text"]("ok")
        return _text("ok")

    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream)
    out = io.StringIO()
    spec = _spec(tmp_path, [{"name": "a", "agent": "voice", "opener": "a-opener", "session": "s-a", "cwd": str(tmp_path)}])

    assert swarm_run.run(spec, out=out) == 0

    events = _events(out)
    starts = {e["agent"]: e for e in events if e["type"] == "agent_start"}
    assert set(starts) == {"a", "twig"}
    twig = Path(starts["twig"]["session"])
    assert twig.name == "session.jsonl" and twig.parent != Path(starts["a"]["session"]).parent
    # The recruit's chat sits in the swarm run's own directory, beside its recruiter's.
    assert session_store.chat_kind(twig.parent.parent.name) == "swarm"
    assert Path(starts["a"]["session"]).parent.parent == twig.parent.parent
    # A session the spec names is the chat directory's name, as given.
    assert Path(starts["a"]["session"]).parent.name == "s-a"
    # Every runner of the bus finds the swarm run's directory in its ROOT.
    assert (tmp_path / "bus" / swarm_run.SWARM_CHAT_FILE).read_text().strip() == str(twig.parent.parent)
    assert "twig" in seen
    assert json.loads((tmp_path / "bus" / "twig" / "spawned").read_text())["by"] == "a"
    assert {e["agent"] for e in events if e["type"] == "agent_end"} == {"a", "twig"}


def test_slots_cap_how_many_agents_are_mid_turn_at_once(tmp_path, monkeypatch):
    _agent_dir(tmp_path, monkeypatch)
    room = swarm.Room(tmp_path / "bus")
    busy = {"now": 0, "peak": 0, "turns": 0}

    async def stream(**kwargs):
        busy["now"] += 1
        busy["peak"] = max(busy["peak"], busy["now"])
        await asyncio.sleep(0.2)
        busy["now"] -= 1
        busy["turns"] += 1
        if busy["turns"] == 2:
            room.send("steer", "*", "enough", kind="stop")
        kwargs["on_text"]("ok")
        return _text("ok")

    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream)
    agents = [{"name": n, "agent": "voice", "opener": f"{n}-opener", "session": f"s-{n}", "cwd": str(tmp_path)}
              for n in ("a", "b")]

    assert swarm_run.run(_spec(tmp_path, agents, slots=1), out=io.StringIO()) == 0
    assert busy["peak"] == 1

    busy.update(now=0, peak=0, turns=0)
    for n in ("a", "b"):
        swarm.Room(tmp_path / "bus").leave(n)
    assert swarm_run.run(_spec(tmp_path, agents, slots=0), out=io.StringIO()) == 0
    assert busy["peak"] == 2


def test_slots_cap_unpaired_startup_exchanges(tmp_path, monkeypatch):
    _agent_dir(tmp_path, monkeypatch)
    (tmp_path / ".js/etc/agents/voice/user.md").write_text("startup")
    room = swarm.Room(tmp_path / "bus")
    active = peak = openers = startups = 0

    async def stream(**kwargs):
        nonlocal active, peak, openers, startups
        active += 1
        peak = max(peak, active)
        if _user_texts(kwargs) == ["startup"]:
            startups += 1
        else:
            openers += 1
            if openers == 2:
                room.send("steer", "*", "enough", kind="stop")
        await asyncio.sleep(0)
        active -= 1
        return _text("ok")

    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream)
    agents = [{"name": name, "agent": "voice", "opener": f"{name}-opener"} for name in ("a", "b")]
    assert swarm_run.run(_spec(tmp_path, agents, slots=1), out=io.StringIO()) == 0
    assert startups == openers == 2
    assert peak == 1


def test_runner_flushes_a_delta_during_a_provider_pause(tmp_path, monkeypatch):
    _agent_dir(tmp_path, monkeypatch)
    room = swarm.Room(tmp_path / "bus")
    flushed = asyncio.Event()
    visible_during_turn = []

    class Output(io.StringIO):
        def flush(self):
            if any(event["type"] == "text" for event in _events(self)):
                flushed.set()

    async def stream(**kwargs):
        kwargs["on_text"]("first chunk")
        try:
            await asyncio.wait_for(flushed.wait(), timeout=0.5)
            visible_during_turn.append(True)
        except TimeoutError:
            pass
        room.send("steer", "a", "enough", kind="stop")
        return _text("first chunk")

    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream)
    assert swarm_run.run(_spec(tmp_path, [{"name": "a", "opener": "go"}]), out=Output()) == 0
    assert visible_during_turn


def test_a_swarm_agent_gets_its_subagents_question_and_then_its_result(tmp_path, monkeypatch):
    _agent_dir(tmp_path, monkeypatch)
    worker = tmp_path / ".js" / "etc" / "agents" / "subagents" / "worker"
    worker.mkdir(parents=True)
    (worker / "00-role.md").write_text("WORKER", encoding="utf-8")
    (worker / "agent.yaml").write_text("tools: [ask]\n", encoding="utf-8")
    (tmp_path / ".js/etc/agents/voice/agent.yaml").write_text("tools: [task]\n", encoding="utf-8")
    room = swarm.Room(tmp_path / "bus")
    turns = {"a": 0, "worker": 0}
    heard: list[str] = []

    def stream(**kwargs):
        me = "a" if "a-opener" in _user_texts(kwargs)[0] else "worker"
        turns[me] += 1
        if me == "worker":
            return _call("ask", "ask-1", question="which port?") if turns[me] == 1 else _text("listening on 8080")
        heard.append(repr(kwargs["messages"][-3:]))
        if turns[me] == 1:
            return _call("task", "task-1", tasks=["serve"], agent_id="worker")
        if turns[me] == 2:
            return _call("task", "task-2", action="send", handle=re.search(r"t\d+\.1", heard[-1])[0], message="8080")
        if "listening on 8080" in heard[-1]:
            room.send("steer", "a", "enough", kind="stop")
        return _text("ok")

    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream)
    spec = _spec(tmp_path, [{"name": "a", "agent": "voice", "opener": "a-opener", "cwd": str(tmp_path)}])
    out = io.StringIO()
    runner = threading.Thread(target=lambda: swarm_run.run(spec, out=out), daemon=True)
    runner.start()
    runner.join(30)
    if runner.is_alive():
        room.send("steer", "a", "enough", kind="stop")

    assert "which port?" in heard[1]
    assert "listening on 8080" in heard[-1]


def test_compaction_runs_before_a_swarm_agent_sleeps(tmp_path, monkeypatch):
    _agent_dir(tmp_path, monkeypatch)
    room = swarm.Room(tmp_path / "bus")
    timeline: list[str] = []

    def stream(**kwargs):
        timeline.append("turn")
        if timeline.count("turn") == 1:
            threading.Timer(0.3, lambda: room.send("b", "a", "ping")).start()
        else:
            room.send("steer", "a", "enough", kind="stop")
        kwargs["on_text"]("ok")
        return _text("ok")

    async def compact(self, **_kwargs):
        timeline.append("compact")
        return False

    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream)
    monkeypatch.setattr(Conversation, "maybe_compact", compact)
    spec = _spec(tmp_path, [{"name": "a", "agent": "voice", "opener": "go", "session": "s-a", "cwd": str(tmp_path)}])

    assert swarm_run.run(spec, out=io.StringIO()) == 0
    assert timeline == ["turn", "compact", "turn", "compact"]  # the trigger ran before each sleep


def test_recruit_past_the_spawn_cap_starts_no_agent(tmp_path, monkeypatch):
    _agent_dir(tmp_path, monkeypatch)
    monkeypatch.setenv("JS_SWARM_SPAWN_MAX", "0")
    room = swarm.Room(tmp_path / "bus")
    calls = 0

    def stream(**kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            args = json.dumps({"name": "twig", "opener": "twig-opener"})
            message = ai.types.messages.Message(role="assistant", parts=[
                ai.types.messages.ToolCallPart(tool_call_id="c1", tool_name="recruit", tool_args=args)])
            return ModelStreamResult(text="", tool_calls=[ModelToolCall(id="c1", name="recruit", arguments=args)],
                                     reasoning="", usage=ai.types.usage.Usage(input_tokens=1, output_tokens=1),
                                     finish_reason="tool_calls", assistant_message=message)
        room.send("steer", "*", "enough", kind="stop")
        kwargs["on_text"]("ok")
        return _text("ok")

    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream)
    out = io.StringIO()
    spec = _spec(tmp_path, [{"name": "a", "agent": "voice", "opener": "a-opener", "session": "s-a", "cwd": str(tmp_path)}])

    assert swarm_run.run(spec, out=out) == 0
    assert calls == 2
    assert {e["agent"] for e in _events(out) if e["type"] == "agent_start"} == {"a"}
    assert not (tmp_path / "bus" / "twig").exists()


def test_swarm_agent_turn_is_on_disk_before_it_ends(tmp_path, monkeypatch):
    from js.memory import load_replay_messages

    _agent_dir(tmp_path, monkeypatch)
    room = swarm.Room(tmp_path / "bus")
    on_disk: list[list[str]] = []

    async def turn(cfg, system, messages, telemetry, *, checkpoint, **kwargs):
        messages.append({"role": "assistant", "content": "", "tool_calls": [{
            "id": "read-1", "type": "function", "function": {"name": "read", "arguments": "{}"}}]})
        messages.append({"role": "tool", "tool_call_id": "read-1", "name": "read", "content": "found"})
        checkpoint()
        # What a kill here would leave behind.
        on_disk.append([m["role"] for m in load_replay_messages(cfg.session_file)])
        messages.append({"role": "assistant", "content": "done"})
        room.send("steer", "*", "enough", kind="stop")

    monkeypatch.setattr(runtime, "run_turn_async", turn)
    spec = _spec(tmp_path, [{"name": "a", "agent": "voice", "opener": "go", "session": "s-a", "cwd": str(tmp_path)}])
    assert swarm_run.run(spec, out=io.StringIO()) == 0
    assert on_disk == [["user", "assistant", "tool"]]


def test_swarm_runner_accepts_agent_configuration_service(tmp_path):
    configured = []
    def configure(spec):
        configured.append(spec.name)
        raise ValueError("configuration refused")
    spec = _spec(tmp_path, [{"name": "a", "opener": "go", "cwd": str(tmp_path)}])
    assert swarm_run.run(spec, out=io.StringIO(), configure=configure) == 1
    assert configured == ["a"]


def test_bus_send_hands_its_message_to_the_result_event(tmp_path, capsys):
    from js.toolkit.core import call_scope, call_view

    agent = swarm.Agent(tmp_path / "bus" / "a")
    context = ToolContext(cwd=tmp_path, seat=agent)
    with call_scope("send-1"):
        _bus("send", context, to="b", text="inspect the parser")
        message = call_view()["message"]

    assert message["from"] == "a"
    assert message["to"] == "b"
    assert message["body"] == "inspect the parser"
    assert message["seq"] == 1
    assert capsys.readouterr() == ("", "")


def test_cancel_ends_the_turn_of_an_agent_that_ignores_stop(tmp_path, monkeypatch):
    _agent_dir(tmp_path, monkeypatch)
    room = swarm.Room(tmp_path / "bus")
    calls: list[str] = []

    async def stream(**kwargs):
        calls.append(_user_texts(kwargs)[-1])
        # A turn that never reaches a tool boundary never reads the stop.
        room.send("steer", "a", "wrap up", kind=swarm.STOP)
        room.send("steer", "a", "", kind=swarm.CANCEL)
        await asyncio.Event().wait()

    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream)
    out = io.StringIO()
    spec = _spec(tmp_path, [{"name": "a", "agent": "voice", "opener": "a-opener", "session": "s-a", "cwd": str(tmp_path)}])

    assert swarm_run.run(spec, out=out) == 0

    events = _events(out)
    assert len(calls) == 1
    assert [e["type"] for e in events if e["type"] in ("turn_cancelled", "agent_end")] == ["turn_cancelled", "agent_end"]
    assert [e["reason"] for e in events if e["type"] == "agent_end"] == ["stopped"]
    session = next(e["session"] for e in events if e["type"] == "agent_start")
    assert "a-opener" in _user_texts_of(memory.load_replay_messages(Path(session)))[0]


def test_restart_runs_an_ended_agent_again_on_its_session(tmp_path, monkeypatch):
    _agent_dir(tmp_path, monkeypatch)
    room = swarm.Room(tmp_path / "bus")
    out = io.StringIO()
    seen: list[str] = []

    def ended(name: str) -> bool:
        return any(e["type"] == "agent_end" and e["agent"] == name for e in _events(out))

    async def stream(**kwargs):
        texts = _user_texts(kwargs)
        seen.append(texts[-1])
        if "a-opener" in texts[-1]:
            room.send("steer", "a", "done", kind=swarm.STOP)
        elif "b-opener" in texts[-1]:
            # b stays on the bus until a has ended, then brings it back.
            while not ended("a"):
                await asyncio.sleep(0.05)
            room.send("steer", "a", "come back", kind=swarm.RESTART)
        elif "come back" in texts[-1]:
            room.send("steer", "*", "enough", kind=swarm.STOP)
        kwargs["on_text"]("ok")
        return _text("ok")

    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream)
    spec = _spec(tmp_path, [{"name": "a", "agent": "voice", "opener": "a-opener", "cwd": str(tmp_path)},
                            {"name": "b", "agent": "voice", "opener": "b-opener", "session": "s-b", "cwd": str(tmp_path)}])

    assert swarm_run.run(spec, out=out) == 0

    events = _events(out)
    starts = [e for e in events if e["type"] == "agent_start" and e["agent"] == "a"]
    assert len(starts) == 2
    assert starts[0]["session"] == starts[1]["session"]
    assert any(e["type"] == "restart" and e["agent"] == "a" for e in events)
    texts = _user_texts_of(memory.load_replay_messages(Path(starts[1]["session"])))
    assert "a-opener" in texts[0] and "come back" in texts[-1]


def test_a_task_stays_with_its_running_holder_and_opens_when_its_run_ends(tmp_path, monkeypatch):
    _agent_dir(tmp_path, monkeypatch)
    room = swarm.Room(tmp_path / "bus")
    cell = room.post_cell("steer", "write the parser")
    # What a runner that was killed left: a's hold, with a gone.
    room.take_cell(cell.id, "a")
    out = io.StringIO()
    seen: dict[str, str] = {}

    def ended(name: str) -> bool:
        return any(e["type"] == "agent_end" and e["agent"] == name for e in _events(out))

    async def stream(**kwargs):
        texts = _user_texts(kwargs)
        if "a-opener" in texts[-1]:
            seen["when a starts"] = room.cell(cell.id).status
            room.take_cell(cell.id, "a")
        elif "b-opener" in texts[-1]:
            while room.cell(cell.id).status != "taken" or "when a starts" not in seen:
                await asyncio.sleep(0.05)
            seen["while a runs"] = room.claims()[cell.key]["holder"]
            assert room.claims()[cell.key]["expires"] is None
            room.send("steer", "a", "done", kind=swarm.STOP)
            while not ended("a"):
                await asyncio.sleep(0.05)
            seen["once a ended"] = room.cell(cell.id).status
            room.send("steer", "b", "enough", kind=swarm.STOP)
        kwargs["on_text"]("ok")
        return _text("ok")

    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream)
    spec = _spec(tmp_path, [{"name": "a", "agent": "voice", "opener": "a-opener", "cwd": str(tmp_path)},
                            {"name": "b", "agent": "voice", "opener": "b-opener", "session": "s-b", "cwd": str(tmp_path)}])

    assert swarm_run.run(spec, out=out) == 0
    assert seen == {"when a starts": "open", "while a runs": "a", "once a ended": "open"}


def test_a_runner_message_for_an_agent_not_in_that_state_is_dropped(tmp_path, monkeypatch):
    _agent_dir(tmp_path, monkeypatch)
    room = swarm.Room(tmp_path / "bus")
    out = io.StringIO()

    async def stream(**kwargs):
        room.send("steer", "a", "", kind=swarm.RESTART)   # a is running, not ended
        while not any(e["type"] == "dropped" for e in _events(out)):
            await asyncio.sleep(0.05)
        room.send("steer", "a", "enough", kind=swarm.STOP)
        kwargs["on_text"]("ok")
        return _text("ok")

    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream)
    spec = _spec(tmp_path, [{"name": "a", "agent": "voice", "opener": "a-opener", "session": "s-a", "cwd": str(tmp_path)}])

    assert swarm_run.run(spec, out=out) == 0

    events = _events(out)
    assert [(e["agent"], e["message_kind"]) for e in events if e["type"] == "dropped"] == [("a", "restart")]
    assert len([e for e in events if e["type"] == "agent_start"]) == 1


class _Kernel:
    def __init__(self):
        self.shut = 0

    def shutdown(self):
        self.shut += 1


def test_an_ended_swarm_agent_shuts_its_kernel_down(tmp_path, monkeypatch):
    _agent_dir(tmp_path, monkeypatch)
    room = swarm.Room(tmp_path / "bus")
    kernel = _Kernel()
    real_turn = runtime.run_turn_async

    async def turn_with_kernel(*args, **kwargs):
        kwargs["tool_context"].kernel_session = kernel
        return await real_turn(*args, **kwargs)

    def stream(**kwargs):
        room.send("steer", "a", "done", kind=swarm.STOP)
        kwargs["on_text"]("ok")
        return _text("ok")

    monkeypatch.setattr(runtime, "run_turn_async", turn_with_kernel)
    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream)
    spec = _spec(tmp_path, [{"name": "a", "agent": "voice", "opener": "go", "session": "s-a", "cwd": str(tmp_path)}])

    assert swarm_run.run(spec, out=io.StringIO()) == 0
    assert kernel.shut == 1


def _project_jsrc(tmp_path, text: str) -> None:
    (tmp_path / ".js").mkdir(exist_ok=True)
    (tmp_path / ".js" / "jsrc").write_text(text, encoding="utf-8")


def test_a_jsrc_tool_call_guard_vets_a_swarm_agents_calls(tmp_path, monkeypatch):
    _agent_dir(tmp_path, monkeypatch)
    monkeypatch.setenv("SHELL", "/bin/sh")
    _project_jsrc(tmp_path, "on tool_call exec sh -c 'echo off limits >&2; exit 2'\n")
    room = swarm.Room(tmp_path / "bus")
    calls = iter([_call("who", "c1")])

    def stream(**kwargs):
        reply = next(calls, None)
        if reply is not None:
            return reply
        room.send("steer", "a", "done", kind=swarm.STOP)
        kwargs["on_text"]("ok")
        return _text("ok")

    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream)
    out = io.StringIO()
    spec = _spec(tmp_path, [{"name": "a", "agent": "voice", "opener": "go", "session": "s-a", "cwd": str(tmp_path)}])

    assert swarm_run.run(spec, out=out) == 0

    session = next(e["session"] for e in _events(out) if e["type"] == "agent_start")
    results = [m for m in memory.load_replay_messages(Path(session)) if m.get("role") == "tool"]
    assert results and str(results[0]["content"]).startswith("ERROR: off limits")


def test_a_jsrc_handler_that_needs_the_repl_is_reported_once_and_not_run(tmp_path, monkeypatch, capsys):
    _agent_dir(tmp_path, monkeypatch)
    _project_jsrc(tmp_path, "on turn_start set READ_LINES_MAX 5\n")
    room = swarm.Room(tmp_path / "bus")

    def stream(**kwargs):
        room.send("steer", "*", "done", kind=swarm.STOP)
        kwargs["on_text"]("ok")
        return _text("ok")

    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream)
    out = io.StringIO()
    spec = _spec(tmp_path, [{"name": n, "agent": "voice", "opener": "go", "session": f"s-{n}", "cwd": str(tmp_path)}
                            for n in ("a", "b")])

    assert swarm_run.run(spec, out=out) == 0

    assert capsys.readouterr().err.count(f"{tmp_path / '.js' / 'jsrc'}:1") == 1
    assert all(json.loads(line) for line in out.getvalue().splitlines())


def test_a_second_agent_on_a_running_agents_session_fails_without_writing(tmp_path, monkeypatch):
    _agent_dir(tmp_path, monkeypatch)
    room = swarm.Room(tmp_path / "bus")
    out = io.StringIO()
    turns: list[str] = []

    async def stream(**kwargs):
        turns.append(_user_texts(kwargs)[-1])
        # The first agent keeps its session until the second has ended.
        for _ in range(100):
            if any(e["type"] == "agent_end" for e in _events(out)):
                break
            await asyncio.sleep(0.05)
        room.send("steer", "*", "done", kind=swarm.STOP)
        kwargs["on_text"]("ok")
        return _text("ok")

    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream)
    spec = _spec(tmp_path, [{"name": n, "agent": "voice", "opener": f"{n}-opener", "session": "shared", "cwd": str(tmp_path)}
                            for n in ("a", "b")])

    assert swarm_run.run(spec, out=out) == 1

    events = _events(out)
    ends = {e["agent"]: e["reason"] for e in events if e["type"] == "agent_end"}
    assert sorted(ends.values()) == ["error", "stopped"]
    assert len(turns) == 1


@pytest.mark.parametrize("how", ["stopped", "error"])
def test_an_agent_that_ended_is_off_the_bus_and_broadcasts_do_not_pile_up_for_it(tmp_path, monkeypatch, how):
    _agent_dir(tmp_path, monkeypatch)
    room = swarm.Room(tmp_path / "bus")
    out = io.StringIO()
    seen: dict[str, object] = {}

    async def stream(**kwargs):
        if "a-opener" in _user_texts(kwargs)[0]:
            if how == "error":
                raise RuntimeError("the model is gone")
            room.send("steer", "a", "done", kind=swarm.STOP)
        else:
            while not any(e["type"] == "agent_end" for e in _events(out)):
                await asyncio.sleep(0.05)
            seen["standing"] = [(m["name"], m["state"]) for m in swarm.standing(room)]
            room.send("b", "*", "anyone?")
            seen["waiting"] = swarm.Inbox(room, "a").pending()
            room.send("steer", "b", "done", kind=swarm.STOP)
        kwargs["on_text"]("ok")
        return _text("ok")

    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream)
    spec = _spec(tmp_path, [{"name": n, "agent": "voice", "opener": f"{n}-opener", "session": f"s-{n}",
                             "cwd": str(tmp_path)} for n in ("a", "b")])

    swarm_run.run(spec, out=out)

    assert [e["reason"] for e in _events(out) if e["type"] == "agent_end"] == [how, "stopped"]
    assert seen == {"standing": [("b", "working")], "waiting": False}


def test_what_an_agent_writes_to_stderr_is_tagged_and_kept_in_its_own_file(tmp_path, monkeypatch, capsys):
    _agent_dir(tmp_path, monkeypatch)
    room = swarm.Room(tmp_path / "bus")

    def stream(**kwargs):
        me = "a" if "a-opener" in _user_texts(kwargs)[0] else "b"
        print(f"trouble in {me}", file=sys.stderr)
        room.send("steer", me, "done", kind=swarm.STOP)
        kwargs["on_text"]("ok")
        return _text("ok")

    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream)
    spec = _spec(tmp_path, [{"name": n, "agent": "voice", "opener": f"{n}-opener", "session": f"s-{n}",
                             "cwd": str(tmp_path)} for n in ("a", "b")])

    assert swarm_run.run(spec, out=io.StringIO()) == 0

    err = capsys.readouterr().err.splitlines()
    for name in ("a", "b"):
        [line] = [line for line in err if line.endswith(f"trouble in {name}")]
        assert name in line.removesuffix(f"trouble in {name}")
        assert (tmp_path / "bus" / name / "stderr").read_text(encoding="utf-8") == f"trouble in {name}\n"


def test_a_swarm_is_spread_over_one_process_per_sixteen_agents_up_to_the_cpus(monkeypatch):
    monkeypatch.setattr(os, "cpu_count", lambda: 8)
    monkeypatch.setattr(swarm_run, "AGENTS_PER_PROCESS", 16)
    assert [swarm_run.processes_for(n, 0) for n in (1, 16, 17, 100, 500)] == [1, 1, 2, 7, 8]
    assert swarm_run.processes_for(100, 1) == 1
    assert swarm_run.processes_for(3, 12) == 3  # never more runners than agents
    assert swarm_run.processes_for(100, 0, slots=2) == 2  # each runner holds a slot


def test_a_sharded_spec_deals_every_agent_out_once_and_shares_the_slots():
    raw = {"root": "/tmp/bus", "slots": 6, "agents": [{"name": f"a{i}"} for i in range(10)]}
    shards = swarm_run._shard_specs(raw, 3)
    names = [a["name"] for shard in shards for a in shard["agents"]]
    assert sorted(names) == sorted(a["name"] for a in raw["agents"])
    assert all(shard["processes"] == 1 and shard["root"] == "/tmp/bus" for shard in shards)
    assert [shard["slots"] for shard in shards] == [2, 2, 2]
    assert all("slots" not in s or s["slots"] == 0 for s in swarm_run._shard_specs({**raw, "slots": 0}, 3))


def test_a_sharded_run_relays_every_runner_and_ends_once(tmp_path):
    # An agent dir that does not exist fails each agent at configure, in its
    # own runner process; the parent relays their events and ends the run.
    agents = [{"name": f"a{i}", "agent": "no-such-agent", "opener": "go", "cwd": str(tmp_path)} for i in range(3)]
    out = io.StringIO()

    assert swarm_run.run_sharded(_spec(tmp_path, agents), 3, out=out) == 1
    events = _events(out)
    assert sorted(e["agent"] for e in events if e["type"] == "agent_end") == ["a0", "a1", "a2"]
    assert [e["type"] for e in events].count("run_end") == 1 and events[-1]["agents"] == ["a0", "a1", "a2"]
    assert not list((tmp_path / "bus" / ".runners").iterdir())


def test_two_runners_recruiting_one_name_at_once_start_one_agent(tmp_path, monkeypatch):
    # Two runners on one bus, as a sharded run has; each recruit takes long
    # enough between its check and its marker for the other to arrive.
    root = tmp_path / "bus"
    added: list[str] = []
    monkeypatch.setattr(swarm_run.Runner, "add", lambda self, spec: added.append(spec.name))

    def cap(_key):
        time.sleep(0.2)
        return 5

    monkeypatch.setattr(swarm_run._settings, "live_value", cap)
    parent = swarm_run.AgentSpec.from_dict({"name": "a", "agent": "voice", "opener": "go"})

    async def both() -> list:
        recruits = [swarm_run.Runner(root, [], None, io.StringIO()).recruiter(parent, swarm.Agent(root / name))
                    for name in ("a", "b")]
        outcomes = await asyncio.gather(*(asyncio.to_thread(recruit, "twig", "hello") for recruit in recruits),
                                        return_exceptions=True)
        await asyncio.sleep(0)
        return outcomes

    outcomes = asyncio.run(both())

    assert sorted(type(o).__name__ for o in outcomes) == ["NoneType", "ValueError"]
    assert added == ["twig"]


def test_a_recruit_that_never_came_up_holds_neither_its_name_nor_a_place_under_the_cap(tmp_path, monkeypatch):
    root = tmp_path / "bus"
    # What a runner killed as it recruited leaves.
    (root / "twig").mkdir(parents=True)
    (root / "twig" / "spawned").write_text('{"by": "a"}')
    added: list[swarm_run.AgentSpec] = []
    monkeypatch.setattr(swarm_run.Runner, "add", lambda self, spec: added.append(spec))
    monkeypatch.setenv("JS_SWARM_SPAWN_MAX", "1")
    parent = swarm_run.AgentSpec.from_dict({"name": "a", "opener": "go", "seat_file": "/seats/a.md"})

    async def recruit(name: str) -> None:
        await asyncio.to_thread(swarm_run.Runner(root, [], None, io.StringIO()).recruiter(parent, agent), name, "hello")
        await asyncio.sleep(0)

    agent = swarm.Agent(root / "a")
    asyncio.run(recruit("twig"))
    [twig] = added
    # Its seat file would tell the recruit that it is its parent.
    assert (twig.name, twig.opener, twig.seat_file) == ("twig", "hello", "")
    assert agent.room.members() == ["a", "twig"]
    with pytest.raises(ValueError, match="twig"):
        asyncio.run(recruit("twig"))
    with pytest.raises(ValueError):  # a free name: only the cap refuses it
        asyncio.run(recruit("leaf"))


def test_a_sharded_swarm_runs_under_the_one_cap_its_first_agent_has(tmp_path, monkeypatch):
    # No ``slots`` in the spec and no cap in the launcher's own settings: the
    # cap is the one a single runner would take from its first agent's run.
    _agent_dir(tmp_path, monkeypatch)
    expanded: list = []
    monkeypatch.setattr(swarm_run.run_assembly, "expand", lambda spec, cfg: expanded.append(spec) or spec)
    monkeypatch.setenv("JS_SWARM_PROCESSES", "2")
    agents = [{"name": f"a{i}", "agent": "voice", "opener": "go", "cwd": str(tmp_path), "session": f"s-a{i}",
               "opts": {"SWARM_ACTIVE_MAX": "3"} if i == 0 else {}} for i in range(4)]
    given: list[dict] = []
    monkeypatch.setattr(swarm_run, "run_sharded", lambda path, count, raw: given.append(raw) or 0)

    assert swarm_run.main(_spec(tmp_path, agents)) == 0
    assert [shard["slots"] for shard in swarm_run._shard_specs(given[0], 2)] == [2, 1]
    # Reading the cap made no session and expanded no prompt: the inline
    # directives of the agent's prompt run in its runner alone.
    assert not list(tmp_path.rglob("*.jsonl")) and not expanded

    # A cap of one is one runner: there is no second to hold a slot of it.
    agents[0]["opts"] = {"SWARM_ACTIVE_MAX": "1"}
    ran: list[int] = []
    monkeypatch.setattr(swarm_run, "run", lambda path, *, slots: ran.append(slots) or 0)
    assert swarm_run.main(_spec(tmp_path, agents)) == 0
    assert len(given) == 1 and ran == [1]


def test_a_spec_with_a_jail_runs_inside_it(tmp_path, monkeypatch):
    from js import cli

    _agent_dir(tmp_path, monkeypatch)
    work = tmp_path / "work"
    work.mkdir()
    entered: list[str] = []
    monkeypatch.setattr(cli, "enter_run_directory", lambda cd: entered.append(cd) or monkeypatch.chdir(cd))
    ran: list[str] = []
    monkeypatch.setattr(swarm_run, "run", lambda path, *, slots: ran.append(path) or 0)
    spec = tmp_path / "spec.json"
    spec.write_text(json.dumps({"root": str(tmp_path / "bus"), "jail": str(work), "processes": 1,
                                "agents": [{"name": "a", "agent": "voice", "opener": "go"}]}))

    assert swarm_run.main("spec.json") == 0
    assert entered == [str(work)]
    # The spec is still found from inside the jail.
    assert ran == [str(spec)]

    monkeypatch.setattr(cli, "enter_run_directory", lambda cd: 2)
    assert swarm_run.main(str(spec)) == 2


@pytest.mark.parametrize("processes", [1, 2])
def test_first_agents_cap_survives_a_failed_seat(tmp_path, monkeypatch, capsys, processes):
    _agent_dir(tmp_path, monkeypatch)
    monkeypatch.setenv("JS_SWARM_PROCESSES", str(processes))
    monkeypatch.setenv("JS_SWARM_ACTIVE_MAX", "0")
    room = swarm.Room(tmp_path / "bus")
    active = peak = finished = 0

    async def stream(**kwargs):
        nonlocal active, peak, finished
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0)
        active -= 1
        finished += 1
        if finished == 2:
            room.send("steer", "*", "enough", kind="stop")
        kwargs["on_text"]("ok")
        return _text("ok")

    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream)
    agents = [{"name": name, "agent": "voice", "opener": "go", "cwd": str(tmp_path)}
              for name in ("first", "second", "third")]
    agents[0].update(opts={"SWARM_ACTIVE_MAX": "1"}, seat_file=str(tmp_path / "missing-seat"))

    assert swarm_run.main(_spec(tmp_path, agents)) == 1
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert {event["agent"] for event in events if event["type"] == "agent_start"} == {"second", "third"}
    assert finished == 2
    assert peak == 1


def test_a_sharded_run_that_cannot_start_a_runner_ends_the_ones_it_started(tmp_path, monkeypatch):
    import subprocess

    started: list[subprocess.Popen] = []
    real = subprocess.Popen

    # The first runner is deaf to SIGTERM, as one blocked writing events to a
    # full pipe is, and has filled its pipe by the time the second fails.
    deaf = ("import signal, sys, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
            "sys.stdout.write('x' * 1_000_000); sys.stdout.flush(); time.sleep(60)")

    def popen(_args, **kwargs):
        if started:
            select.select([started[0].stdout], [], [], 10)
            raise OSError("no more processes")
        started.append(real([sys.executable, "-c", deaf], **kwargs))
        return started[0]

    monkeypatch.setattr(subprocess, "Popen", popen)
    agents = [{"name": f"a{i}", "agent": "voice", "opener": "go"} for i in range(2)]

    with pytest.raises(OSError):
        swarm_run.run_sharded(_spec(tmp_path, agents), 2, out=io.StringIO())

    assert started[0].poll() is not None
    assert not list((tmp_path / "bus" / ".runners").iterdir())


def test_a_recruit_cannot_take_a_spec_agents_name_before_its_runner_starts_it(tmp_path, monkeypatch):
    import subprocess

    monkeypatch.setattr(swarm_run.Runner, "add", lambda self, spec: None)
    monkeypatch.setattr(swarm_run._settings, "live_value", lambda _key: 5)
    root = tmp_path / "bus"
    parent = swarm_run.AgentSpec.from_dict({"name": "a0", "agent": "voice", "opener": "go"})
    outcomes: list = []

    async def recruit() -> None:
        runner = swarm_run.Runner(root, [parent], None, io.StringIO())
        await asyncio.to_thread(runner.recruiter(parent, swarm.Agent(root / "b")), "a1", "hello")

    def popen(_args, **_kwargs):
        # No runner has started yet: a0's runner recruits a1, the spec agent
        # the second runner is to start.
        try:
            asyncio.run(recruit())
            outcomes.append(None)
        except ValueError as exc:
            outcomes.append(exc)
        raise OSError("no runner started")

    monkeypatch.setattr(subprocess, "Popen", popen)
    agents = [{"name": f"a{i}", "agent": "voice", "opener": "go"} for i in range(2)]

    with pytest.raises(OSError):
        swarm_run.run_sharded(_spec(tmp_path, agents), 2, out=io.StringIO())

    assert len(outcomes) == 1 and isinstance(outcomes[0], ValueError)


def _until(out: io.StringIO, done) -> list[dict]:
    """The events in ``out`` once ``done`` holds of them, or the run has ended."""
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        events = _events(out)
        if done(events) or any(e["type"] == "run_end" for e in events):
            return events
        time.sleep(0.05)
    raise AssertionError("the runner did not get there")


def _controlled_spec(tmp_path, agents: list[dict], control: int) -> str:
    path = Path(_spec(tmp_path, agents))
    path.write_text(json.dumps({**json.loads(path.read_text()), "control": control}))
    return str(path)


def test_a_sharded_runner_with_no_agents_left_restarts_one_and_ends_when_its_launcher_is_gone(tmp_path, monkeypatch):
    _agent_dir(tmp_path, monkeypatch)
    room = swarm.Room(tmp_path / "bus")
    out = io.StringIO()
    read, write = os.pipe()

    async def stream(**kwargs):
        room.send("steer", "a", "done", kind=swarm.STOP)
        kwargs["on_text"]("ok")
        return _text("ok")

    def launcher() -> None:
        # Another runner's agent restarts a once it has ended; when a has
        # ended again, the launcher goes away.
        try:
            _until(out, lambda events: any(e["type"] == "agent_end" for e in events))
            room.send("steer", "a", "come back", kind=swarm.RESTART)
            _until(out, lambda events: len([e for e in events if e["type"] == "agent_end"]) == 2)
        finally:
            os.close(write)

    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream)
    spec = _controlled_spec(tmp_path, [{"name": "a", "agent": "voice", "opener": "a-opener", "session": "s-a",
                                        "cwd": str(tmp_path)}], read)
    thread = threading.Thread(target=launcher, daemon=True)
    thread.start()

    assert swarm_run.run(spec, out=out) == 0
    thread.join()

    events = _events(out)
    starts = [e for e in events if e["type"] == "agent_start"]
    assert len(starts) == 2 and starts[0]["session"] == starts[1]["session"]
    assert "come back" in _user_texts_of(memory.load_replay_messages(Path(starts[1]["session"])))[-1]
    assert events[-1]["type"] == "run_end"


@pytest.mark.parametrize("name", ["SIGTERM", "SIGHUP"])
def test_a_signal_ends_a_sharded_runner_with_no_agents_left(tmp_path, monkeypatch, name):
    import signal

    signal.signal(signal.SIGHUP, signal.SIG_DFL)  # `nohup` has it ignored
    _agent_dir(tmp_path, monkeypatch)
    room = swarm.Room(tmp_path / "bus")
    out = io.StringIO()
    read, write = os.pipe()

    async def stream(**kwargs):
        room.send("steer", "a", "done", kind=swarm.STOP)
        kwargs["on_text"]("ok")
        return _text("ok")

    def interrupt() -> None:
        try:
            events = _until(out, lambda events: any(e["type"] == "runner_idle" for e in events))
            if not any(e["type"] == "run_end" for e in events):
                os.kill(os.getpid(), getattr(signal, name))
                _until(out, lambda _events: False)
        finally:
            os.close(write)

    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream)
    spec = _controlled_spec(tmp_path, [{"name": "a", "agent": "voice", "opener": "a-opener", "session": "s-a",
                                        "cwd": str(tmp_path)}], read)
    thread = threading.Thread(target=interrupt, daemon=True)
    thread.start()

    assert swarm_run.run(spec, out=out) == 130
    thread.join()


def test_a_restart_waiting_when_the_launcher_asks_keeps_a_sharded_runner_up(tmp_path, monkeypatch):
    _agent_dir(tmp_path, monkeypatch)
    room = swarm.Room(tmp_path / "bus")
    out = io.StringIO()
    read, write = os.pipe()

    async def stream(**kwargs):
        room.send("steer", "a", "done", kind=swarm.STOP)
        kwargs["on_text"]("ok")
        return _text("ok")

    def launcher() -> None:
        # The restart is in a's inbox when the launcher's round asks this
        # runner to sweep and then to finish.
        try:
            _until(out, lambda events: any(e["type"] == "runner_idle" for e in events))
            room.send("steer", "a", "come back", kind=swarm.RESTART)
            os.write(write, b"query 1\nfinish\n")
            _until(out, lambda events: len([e for e in events if e["type"] == "agent_end"]) == 2)
        finally:
            os.close(write)

    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream)
    spec = _controlled_spec(tmp_path, [{"name": "a", "agent": "voice", "opener": "a-opener", "session": "s-a",
                                        "cwd": str(tmp_path)}], read)
    thread = threading.Thread(target=launcher, daemon=True)
    thread.start()

    assert swarm_run.run(spec, out=out) == 0
    thread.join()

    events = _events(out)
    assert len([e for e in events if e["type"] == "agent_start"]) == 2
    assert not any(e["type"] == "runner_ready" for e in events)


# A runner as the launcher sees it: each reports that its agents have all
# ended, a1 only once a0 has, and answers the launcher's control lines. a0
# exits 5 when told to finish while a1 still had an agent running.
_IDLE_RUNNER = r"""
import json, os, select, sys, time
spec = json.load(open(sys.argv[1]))
me, bus, control = spec["agents"][0]["name"], spec["root"], spec.get("control")
def say(**event):
    sys.stdout.write(json.dumps({"agent": "", **event}) + "\n")
    sys.stdout.flush()
def wait_for(path):
    deadline = time.monotonic() + 60
    while not os.path.exists(path):
        if time.monotonic() > deadline:
            sys.exit(9)
        time.sleep(0.01)
say(agent=me, type="agent_end", reason="stopped")
if control is None:
    say(type="runner_idle")
    sys.exit(7)
if me == "a1":
    wait_for(os.path.join(bus, "a0.idle"))
    open(os.path.join(bus, "a1.idle"), "w").close()
say(type="runner_idle")
if me == "a0":
    open(os.path.join(bus, "a0.idle"), "w").close()
pending = ""
while True:
    if not select.select([control], [], [], 60)[0]:
        sys.exit(9)
    data = os.read(control, 100).decode()
    if not data:
        sys.exit(8)
    pending += data
    while "\n" in pending:
        line, pending = pending.split("\n", 1)
        word, _, arg = line.partition(" ")
        if word == "query":
            say(type="runner_ready", round=int(arg))
        elif word == "finish":
            if me == "a0" and not os.path.exists(os.path.join(bus, "a1.idle")):
                sys.exit(5)
            say(type="run_end", agents=[me], exit_code=0)
            sys.exit(0)
"""


def test_a_sharded_run_ends_its_runners_once_every_one_has_no_agents_left(tmp_path, monkeypatch):
    import subprocess

    real = subprocess.Popen
    monkeypatch.setattr(subprocess, "Popen",
                        lambda args, **kwargs: real([sys.executable, "-c", _IDLE_RUNNER, args[-1]], **kwargs))
    agents = [{"name": f"a{i}", "agent": "voice", "opener": "go"} for i in range(2)]
    out = io.StringIO()

    assert swarm_run.run_sharded(_spec(tmp_path, agents), 2, out=out) == 0

    events = _events(out)
    assert sorted(e["agent"] for e in events if e["type"] == "agent_end") == ["a0", "a1"]
    assert [e["type"] for e in events if not e["agent"]] == ["run_end"]
    assert events[-1]["type"] == "run_end"


# Two runners in one round: a1 has an agent again when it is asked, and a0
# answers the round only after that.
_LATE_RUNNER = r"""
import json, os, sys, time
spec = json.load(open(sys.argv[1]))
me, bus, control = spec["agents"][0]["name"], spec["root"], spec["control"]
def say(**event):
    sys.stdout.write(json.dumps({"agent": "", **event}) + "\n")
    sys.stdout.flush()
def done(name):
    open(os.path.join(bus, name), "w").close()
def wait_for(name):
    while not os.path.exists(os.path.join(bus, name)):
        time.sleep(0.01)
    time.sleep(0.2)
say(type="runner_idle")
for line in os.fdopen(control):
    word, _, arg = line.strip().partition(" ")
    if word == "finish":
        sys.exit(0)
    if arg == "1" and me == "a1":
        say(type="runner_busy")
        done("busy")
        wait_for("answered")
        say(type="runner_idle")
        continue
    if arg == "1":
        wait_for("busy")
    say(type="runner_ready", round=int(arg))
    if arg == "1":
        done("answered")
"""


def test_an_answer_to_a_round_that_was_called_off_does_not_stop_the_next(tmp_path, monkeypatch):
    import subprocess

    real = subprocess.Popen
    children = []

    def spawn(args, **kwargs):
        children.append(real([sys.executable, "-c", _LATE_RUNNER, args[-1]], **kwargs))
        return children[-1]

    monkeypatch.setattr(subprocess, "Popen", spawn)
    watchdog = threading.Timer(20, lambda: [child.kill() for child in children])
    watchdog.start()
    agents = [{"name": f"a{i}", "agent": "voice", "opener": "go"} for i in range(2)]
    try:
        assert swarm_run.run_sharded(_spec(tmp_path, agents), 2, out=io.StringIO()) == 0
    finally:
        watchdog.cancel()


class _ClosedOut(io.StringIO):
    """A stdout whose reader has gone, as ``| head`` leaves it."""

    def write(self, _text):
        raise BrokenPipeError(32, "Broken pipe")

    def flush(self):
        raise BrokenPipeError(32, "Broken pipe")


def test_a_sharded_run_whose_stdout_is_closed_ends_its_runners(tmp_path, monkeypatch):
    import subprocess

    started: list[subprocess.Popen] = []
    real = subprocess.Popen
    # Each runner writes more events than its pipe holds, then runs on.
    chatty = ("import sys, time\n"
              "line = '{\"agent\": \"a\", \"type\": \"tool_call\", \"name\": \"" + "x" * 200 + "\"}\\n'\n"
              "sys.stdout.write(line * 5000); sys.stdout.flush(); time.sleep(120)\n")

    def popen(args, **kwargs):
        started.append(real([sys.executable, "-c", chatty, args[-1]], **kwargs))
        return started[-1]

    monkeypatch.setattr(subprocess, "Popen", popen)
    hung = threading.Event()

    def watchdog() -> None:
        hung.set()
        for child in started:
            child.kill()

    timer = threading.Timer(60, watchdog)
    timer.start()
    agents = [{"name": f"a{i}", "agent": "voice", "opener": "go"} for i in range(2)]
    try:
        swarm_run.run_sharded(_spec(tmp_path, agents), 2, out=_ClosedOut())
    finally:
        timer.cancel()

    assert not hung.is_set()
    assert all(child.poll() is not None for child in started)

@pytest.mark.parametrize("send_delta", [False, True], ids=["sleeping", "paused-after-delta"])
def test_sharded_output_survives_quiet_periods_and_detects_reader_disconnect(tmp_path, monkeypatch, send_delta):
    import subprocess

    real = subprocess.Popen
    children = []
    events = ['{"type":"sleep"}']
    if send_delta:
        events.append('{"type": "text"}')
    quiet_runner = f"import time; print({chr(10).join(events)!r}, flush=True); time.sleep(120)"

    def spawn(args, **kwargs):
        child = real([sys.executable, "-c", quiet_runner, args[-1]], **kwargs)
        children.append(child)
        return child

    monkeypatch.setattr(subprocess, "Popen", spawn)
    reading, writing = os.pipe()
    received = bytearray()
    expected_lines = len(events) * 2

    def read_then_disconnect():
        try:
            while received.count(b"\n") < expected_lines and select.select([reading], [], [], 1)[0]:
                received.extend(os.read(reading, 4096))
        finally:
            os.close(reading)

    reader = threading.Thread(target=read_then_disconnect)
    reader.start()
    watchdog = threading.Event()

    def stop():
        watchdog.set()
        for child in children:
            child.kill()

    timer = threading.Timer(3, stop)
    timer.start()
    agents = [{"name": name, "opener": "go"} for name in ("a", "b")]
    try:
        with os.fdopen(writing, "w") as out:
            assert swarm_run.run_sharded(_spec(tmp_path, agents), 2, out=out) == 130
    finally:
        reader.join()
        timer.cancel()

    assert received.count(b"\n") == expected_lines
    assert not watchdog.is_set()
    assert len(children) == 2 and all(child.poll() is not None for child in children)


def test_unsharded_runner_stops_when_reader_disconnects_during_sleep(tmp_path, monkeypatch):
    _agent_dir(tmp_path, monkeypatch)
    room = swarm.Room(tmp_path / "bus")

    async def stream(**kwargs):
        kwargs["on_text"]("offline reply")
        return _text("offline reply")

    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream)
    spec = _spec(tmp_path, [{"name": "a", "opener": "go", "session": "s-a"}])
    reading, writing = os.pipe()
    received = []
    watchdog = threading.Event()

    def read_until_sleep():
        with os.fdopen(reading, "r") as reader:
            for line in reader:
                event = json.loads(line)
                received.append(event)
                if event["type"] == "sleep":
                    return

    def stop():
        watchdog.set()
        room.send("steer", "a", "test timeout", kind=swarm.STOP)

    reader = threading.Thread(target=read_until_sleep)
    timer = threading.Timer(3, stop)
    reader.start()
    timer.start()
    try:
        with os.fdopen(writing, "w") as out:
            assert swarm_run.run(spec, out=out) == 130
    finally:
        timer.cancel()
        reader.join()

    assert received[-1]["type"] == "sleep"
    assert not watchdog.is_set()
    started = next(event for event in received if event["type"] == "agent_start")
    messages = memory.load_replay_messages(Path(started["session"]))
    assert [message["content"] for message in messages] == ["go", "offline reply"]
