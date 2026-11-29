"""The tree beneath a task: every subagent its workers start, at any depth,
foreground or background, is a node the main agent sees with its live state,
reaches by handle to poll, message, pause and kill, and whose kill stops
everything beneath it. Subagents run their real turns (`_run_one_task_async`)
with the model turn replaced."""

from __future__ import annotations

import asyncio
import gc
import inspect
import re
import threading
import time
import types
import weakref
from pathlib import Path

import pytest

from js import runtime, supervisor, usage
from js.tool_errors import ToolErrorTracker
from js.toolkit import ToolContext, subagent_gate, subagents, task_jobs, task_tree


@pytest.fixture
def loop_sup():
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    sup = supervisor.Supervisor(loop)
    supervisor.set_current(sup)
    try:
        yield loop
    finally:
        supervisor.set_current(None)
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=2)


def _until(check, what: str, timeout: float = 10) -> None:
    deadline = time.monotonic() + timeout
    while not check():
        assert time.monotonic() < deadline, what
        time.sleep(0.01)


def _handle(text: str) -> str:
    match = re.search(r"HANDLE (\S+) RUNNING", text)
    assert match is not None, text
    return match.group(1)


class Model:
    """Stands in for the model. A subagent whose prompt is `lead` waits on
    two subagents of its own (`dig a`, `dig b`); one whose prompt is
    `spawner` starts a background `orphan` and answers. Every other one is
    charged one call, then sits in a `shell` call reading its messages at
    each tool boundary until one says finish."""

    def __init__(self) -> None:
        self.heard: list[str] = []

    async def turn(self, cfg, system, messages, telemetry, *, tool_context=None, steer=None, **kwargs):
        prompt = messages[-1]["content"]
        self._charge(cfg, tool_context)
        if prompt == "lead":
            tool_context.turn_status.tool_begin(["task"])
            inner = await subagents.task_async(tasks=["dig a", "dig b"], labels=["dig at a", "dig at b"],
                                               agent_id="worker", context=tool_context)
            tool_context.turn_status.tool_end()
            messages.append({"role": "assistant", "content": f"lead saw {inner}"})
            return
        if prompt == "spawner":
            await subagents.task_async(tasks=["orphan"], agent_id="worker", background=True, context=tool_context)
            messages.append({"role": "assistant", "content": "spawned"})
            return
        messages.append({"role": "assistant", "content": f"working on {prompt}",
                         "tool_calls": [{"function": {"name": "shell", "arguments": '{"command": "just test"}'}}]})
        tool_context.turn_status.tool_begin(["shell"])
        while True:
            # A steer returns its message, or an awaitable of it.
            sent = steer() if steer is not None else None
            if inspect.isawaitable(sent):
                sent = await sent
            if sent is not None:
                self.heard.append(f"{prompt}: {sent['content']}")
                if "finish" in sent["content"]:
                    break
            await asyncio.sleep(0.01)
        tool_context.turn_status.tool_end()
        messages.append({"role": "assistant", "content": f"{prompt} done"})

    @staticmethod
    def _charge(cfg, context) -> None:
        sessions = (usage.session_key(Path(cfg.session_file), context), *context.usage_chain)
        token = usage.start(usage.Meter(sessions))
        try:
            usage.record(types.SimpleNamespace(input_tokens=1000, output_tokens=100, raw=None),
                         model="offline-model", provider_id=None)
        finally:
            usage.stop(token)


@pytest.fixture
def main(monkeypatch, tmp_path):
    """The main agent's context, its subagents running real turns on `Model`."""
    from js.config import from_env

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("JS_DEFAULT_AGENT", raising=False)
    monkeypatch.delenv("JS_SESSION", raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(task_jobs, "_JOBS", {})
    monkeypatch.setattr(subagent_gate, "GATE", subagent_gate.SubagentGate())
    model = Model()
    monkeypatch.setattr(runtime, "run_turn_async", model.turn)
    agent = tmp_path / ".js" / "etc" / "agents" / "worker"
    agent.mkdir(parents=True)
    (agent / "agent.yaml").write_text("tools: []\n", encoding="utf-8")
    (agent / "01-prompt.md").write_text("WORKER\n", encoding="utf-8")
    context = ToolContext(cwd=tmp_path)
    context.config = from_env()
    context.delivers_task_results = True
    context.model_stand_in = model
    return context


def _start(loop, context, tasks, **kwargs) -> task_jobs.TaskJob:
    started = asyncio.run_coroutine_threadsafe(
        subagents.task_async(tasks=tasks, agent_id="worker", context=context, **kwargs), loop).result(timeout=10)
    job = task_jobs.find(_handle(started), context.task_owner)
    assert job is not None
    return job


def _call(loop, context, **kwargs) -> str:
    return asyncio.run_coroutine_threadsafe(subagents.task_async(context=context, **kwargs), loop).result(timeout=15)


def _by_title(job: task_jobs.TaskJob) -> dict[str, task_jobs.Worker]:
    return {worker.label: worker for worker in job.nodes()}


def _open(owner, *, parent=None, depth=0, background=False):
    return task_jobs.open_job(
        [(1, "synthetic worker")], agent_id="worker", depth=depth,
        owner=owner, parent=parent, background=background, results_dir=owner.cwd,
    )


def _complete(owner, **kwargs):
    job = _open(owner, **kwargs)
    task_jobs.finish(job, "synthetic result")
    return job


@pytest.mark.parametrize("late_descendant", [False, True])
def test_retention_ranks_whole_trees_by_last_completion(main, late_descendant):
    owner = main.task_owner
    child = ToolContext(cwd=main.cwd)
    tree = _open(main)
    descendant = _open(child, parent=tree.workers[0], depth=1)
    if late_descendant:
        task_jobs.finish(tree, "parent finished early")
    old = _open(main)
    old_descendant = _complete(child, parent=old.workers[0], depth=1)
    task_jobs.finish(old, "old tree")
    other = _complete(child)
    for _ in range(task_jobs.KEEP_FINISHED_JOBS - 1):
        _complete(main)

    assert task_jobs.find(tree.id, owner) is tree
    assert task_jobs.find(descendant.id, owner) is descendant
    task_jobs.finish(descendant, "descendant finished")
    if not late_descendant:
        task_jobs.finish(tree, "parent finished last")

    assert task_jobs.find(tree.id, owner) is tree
    assert task_jobs.find(descendant.id, child.task_owner) is descendant
    assert task_jobs.find(descendant.id, owner) is descendant
    assert task_jobs.find(old.id, owner) is None
    assert task_jobs.find(old_descendant.id, child.task_owner) is None
    assert task_jobs.find(other.id, child.task_owner) is other
    assert task_jobs.find(other.id, owner) is None

    tracker = ToolErrorTracker(limit=1)
    for handle in (old.id, old_descendant.workers[0].handle, f"{tree.id}.999"):
        result = subagents.task(action="poll", handle=handle, context=main)
        assert handle in result
        assert tracker.record("task", result) == result
    assert tracker.steer_due() == []


def test_retention_protects_pending_delivery_even_when_the_last_job_is_old(main):
    tree = _open(main, background=True)
    child = ToolContext(cwd=main.cwd)
    descendant = _complete(child, parent=tree.workers[0], depth=1)
    task_jobs.finish(tree, "unread root result")
    for _ in range(task_jobs.KEEP_FINISHED_JOBS):
        _complete(main)
    assert task_jobs.find(descendant.id, main.task_owner) is descendant
    [note] = task_jobs.completion_notes(main.task_owner)
    assert "unread root result" in note
    assert task_jobs.find(tree.id, main.task_owner) is None
    assert task_jobs.find(descendant.id, child.task_owner) is None


def test_prune_reclaims_dead_owners_only_after_the_whole_tree_finishes(main):
    owner = ToolContext(cwd=main.cwd)
    owner_id = owner.task_owner
    owner_ref = weakref.ref(owner)
    unread = _complete(owner, background=True)
    tree = _open(owner, background=True)
    descendant = _open(owner, parent=tree.workers[0], depth=1)
    task_jobs.finish(tree, "parent result")
    del owner
    gc.collect()
    assert owner_ref() is None
    _complete(main)
    assert task_jobs.find(unread.id, owner_id) is None
    assert task_jobs.find(tree.id, owner_id) is tree
    assert task_jobs.find(descendant.id, owner_id) is descendant
    task_jobs.finish(descendant, "last result")
    assert task_jobs.jobs(owner_id) == []


def test_new_descendants_of_an_expired_tree_share_its_retention_and_owner_scope(main):
    root = _complete(main)
    for _ in range(task_jobs.KEEP_FINISHED_JOBS):
        _complete(main)
    owner = main.task_owner
    assert task_jobs.find(root.id, owner) is None

    child = ToolContext(cwd=main.cwd, task_depth=1, task_worker=root.workers[0])
    descendant = _open(child, parent=child.task_worker, depth=1)
    grandchild = _complete(child, parent=descendant.workers[0], depth=2)
    for _ in range(task_jobs.KEEP_FINISHED_JOBS):
        _complete(main)
    assert task_jobs.find(descendant.id, owner) is descendant
    task_jobs.finish(descendant, "late result")
    assert task_jobs.find(root.id, owner) is None
    assert task_jobs.find(descendant.id, owner) is descendant
    assert task_jobs.find(descendant.id, child.task_owner) is descendant
    assert task_jobs.find(grandchild.id, owner) is grandchild
    assert task_jobs.find(descendant.id, "unrelated") is None

    for _ in range(task_jobs.KEEP_FINISHED_JOBS):
        _complete(main)
    assert task_jobs.find(descendant.id, owner) is None
    assert task_jobs.find(descendant.id, child.task_owner) is None
    assert task_jobs.find(grandchild.id, owner) is None


@pytest.mark.parametrize("action", ["kill", "pause", "resume", "send", "wait"])
@pytest.mark.parametrize("handle", ["", "   ", "t1.", ".1", "t1.0", "t1.1.1", "t999999999"])
def test_invalid_or_unavailable_handles_cannot_mutate_the_default_task(main, action, handle):
    main.delivers_task_results = False
    job = _open(main)
    worker = job.workers[0]
    result = subagents.task(action=action, handle=handle, message="finish", context=main)
    assert result.startswith("ERROR")
    assert job.running() and worker.running()
    assert not worker.paused and not worker.inbox

def test_the_main_agent_sees_and_steers_the_whole_tree(main, loop_sup):
    loop = loop_sup
    job = _start(loop, main, ["lead", "spawner"], labels=["lead the dig", "spawn an orphan"])
    _until(lambda: {"dig at a", "dig at b", "orphan"} <= {w.label for w in job.nodes()}
           and all(w.state == "running" for w in job.nodes() if w.label != "spawn an orphan")
           and _by_title(job)["spawn an orphan"].state == "done", "the tree grew")
    nodes = _by_title(job)
    lead, spawner = nodes["lead the dig"], nodes["spawn an orphan"]
    dig_a, dig_b, orphan = nodes["dig at a"], nodes["dig at b"], nodes["orphan"]
    _until(lambda: task_tree.activity(dig_a)[0] == "tool" and task_tree.activity(lead)[0] == "waiting",
           "the digs are in their shell calls")

    # Parentage: what a subagent starts hangs under it, waited on or not.
    assert dig_a.parent is lead and dig_b.parent is lead and orphan.parent is spawner
    assert not dig_a.job.background and orphan.job.background

    # One list shows every node with its live state, and counts them.
    listed = _call(loop, main, action="list")
    for worker in (lead, spawner, dig_a, dig_b, orphan):
        assert worker.handle in listed
    assert f"{lead.name} [waiting]" in listed and f"{dig_a.name} [tool]" in listed
    assert f"{spawner.name} [done]" in listed
    assert "4 running" in listed.splitlines()[0] and "1 done" in listed.splitlines()[0]

    # Tokens roll up: a node's tree counts its own calls and those beneath it.
    assert dig_a.usage().input_tokens == 1000
    assert lead.usage().input_tokens == 3000
    assert lead.own_usage().input_tokens == 1000
    assert spawner.usage().input_tokens == 2000

    # A grandchild answers to its handle: poll, send.
    polled = _call(loop, main, action="poll", handle=dig_a.handle)
    assert dig_a.handle in polled and "working on dig a" in polled
    assert _call(loop, main, action="send", handle=dig_a.handle, message="finish").startswith("sent to")
    _until(lambda: dig_a.state == "done", "dig a finished")

    # Killing a grandchild stops it, says so, and its parent carries on.
    killed = _call(loop, main, action="kill", handle=dig_b.handle)
    assert dig_b.handle in killed
    _until(lambda: lead.state == "done", "lead finished after its digs")
    assert dig_b.state == "stopped"

    # The orphan outlives its parent's turn and is still reachable.
    assert orphan.running()
    _call(loop, main, action="send", handle=orphan.handle, message="finish")
    job.future.result(timeout=10)
    _until(lambda: not orphan.running(), "orphan finished")

    # The completion note says what the tree did, naming the stopped one.
    [note] = task_jobs.completion_notes(main.task_owner)
    assert dig_b.handle in note and "lead saw" in note


def test_a_kill_stops_everything_beneath_it_and_reports_it(main, loop_sup):
    loop = loop_sup
    job = _start(loop, main, ["lead", "spawner"])
    _until(lambda: len(job.nodes()) == 5 and sum(w.running() for w in job.nodes()) == 4, "the tree grew")
    nodes = job.nodes()
    running = [w for w in nodes if w.running()]
    orphan = next(w for w in nodes if w.prompt == "orphan")

    killed = _call(loop, main, action="kill", handle=job.id)

    # Every node that ran stopped, the background orphan included, and the
    # reply names each of them and the one that had already finished.
    assert all(w.state == "stopped" for w in running)
    assert orphan.job.cancelled()
    for worker in nodes:
        assert worker.handle in killed
    assert job.cancelled()
    assert task_jobs.completion_notes(main.task_owner) == []


def test_a_subagent_kill_leaves_its_siblings_and_takes_its_own_tree(main, loop_sup):
    loop = loop_sup
    job = _start(loop, main, ["lead", "other"])
    _until(lambda: sum(w.running() for w in job.nodes()) == 4, "the tree grew")
    lead, other = job.workers
    below = lead.descendants()
    killed = _call(loop, main, action="kill", handle=lead.handle)
    assert all(w.handle in killed for w in [lead, *below])
    assert lead.state == "stopped" and all(w.state == "stopped" for w in below)
    assert other.running() and job.running()
    _call(loop, main, action="send", handle=other.handle, message="finish")
    assert "STOPPED" in job.future.result(timeout=10)


def test_queued_and_paused_are_live_states_and_a_pause_gives_up_its_slot(main, loop_sup):
    loop = loop_sup
    main.subagent_max_workers = 1
    job = _start(loop, main, ["one", "two"])
    first, second = job.workers
    _until(lambda: first.state == "running" and second.state == "queued", "one runs, two waits")
    assert task_tree.activity(second)[0] == "queued"
    assert f"{second.name} [queued]" in _call(loop, main, action="list")

    # Paused, the first holds at its next tool boundary and lends its slot.
    assert not _call(loop, main, action="pause", handle=first.handle).startswith("ERROR")
    _until(lambda: task_tree.activity(first)[0] == "paused", "one holds")
    _until(lambda: second.state == "running", "two got the slot")
    assert first.running()

    # A message sent while paused is read once it is resumed.
    _call(loop, main, action="send", handle=first.handle, message="finish")
    time.sleep(0.2)
    assert first.running()
    _call(loop, main, action="resume", handle=first.handle)
    _call(loop, main, action="send", handle=second.handle, message="finish")
    job.future.result(timeout=10)
    assert [w.state for w in job.workers] == ["done", "done"]
    assert main.model_stand_in.heard == ["two: finish", "one: finish"]


def test_a_subagent_reaches_only_its_own_tree(main, loop_sup):
    loop = loop_sup
    job = _start(loop, main, ["lead"])
    _until(lambda: len(job.nodes()) == 3, "the tree grew")
    lead = job.workers[0]
    dig_a = lead.descendants()[0]
    # The lead's context reaches the job it started, not the main agent's.
    assert task_jobs.find(dig_a.handle, lead.context.task_owner) is dig_a.job
    assert task_jobs.find(job.id, lead.context.task_owner) is None
    assert task_jobs.find(dig_a.handle, main.task_owner) is dig_a.job
    _call(loop, main, action="kill", handle=job.id)
