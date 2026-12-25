"""task(background=true) hands back a handle at once. poll, wait and kill act
on it the way they act on a shell handle, and a run that finishes unread is
named in a js-reminder on the next user message."""

from __future__ import annotations

import asyncio
import contextlib
import gc
import json
import os
import re
import signal
import threading
import time
import types
import weakref
from dataclasses import replace
from pathlib import Path

import pytest
from repl_driver import record_turns, run_async as run_repl
from task_loop import on_loop as _on_loop, result_of, until as _until
from task_results import without_digest
from test_agent_messages import _agent as _prompt_agent
from test_runtime_offline_integration import offline_config
from turn_driver import (
    config as turn_config,
    js,
    run_async as run_turn_async,
    script as turn_script,
)

from js import (
    board,
    console,
    context_window,
    history_record,
    repl_session_commands,
    runtime,
    session_store,
    turn_budget,
)
from js.toolkit import ToolContext, subagents, task_jobs, task_records
from js.toolkit.registry import ToolRegistry


def _plain(content: str) -> str:
    """What was said in a board reminder that carries one message: its last line."""
    return content.removesuffix("</js-reminder>").strip().splitlines()[-1]



def _ctx() -> ToolContext:
    ctx = ToolContext()
    ctx.config = types.SimpleNamespace(lock_subagent_model=False, prompt_roots=None)
    return ctx


class Workers:
    """Stands in for the child turns: each blocks until released."""

    def __init__(self) -> None:
        self.release = threading.Event()
        self.cancelled = threading.Event()
        self.started = threading.Event()

    async def run(self, idx, total, item, context, parent_cfg, full_registry, agent_id, session_id, model=""):
        self.started.set()
        try:
            while not self.release.is_set():
                await asyncio.sleep(0.01)
        except asyncio.CancelledError:
            self.cancelled.set()
            raise
        return f"result of {item}"


@pytest.fixture
def workers(monkeypatch):
    fake = Workers()
    monkeypatch.setattr(subagents, "_run_one_task_async", fake.run)
    yield fake
    fake.release.set()


@pytest.fixture
def ctx(monkeypatch):
    """The main agent's context, as the REPL's turns use it."""
    main = _ctx()
    main.delivers_task_results = True
    monkeypatch.setattr(runtime.T, "STOCK_CONTEXT", main)
    return main


def _handle(text: str) -> str:
    """The task a reply started, read as js reads it back from a chat."""
    match = task_records._STARTED.search(text)
    assert match is not None, text
    return match.group(1)


def _says_running(text: str, handle: str) -> bool:
    """Whether a reply shows the task with its first subagent, and not that it
    ended, read as js reads it back from a chat."""
    return f"{handle}.1" in text and not task_records._JOB_ENDED.search(text)


def _job(handle: str, ctx: ToolContext) -> task_jobs.TaskJob:
    job = task_jobs.find(handle, ctx.task_owner)
    assert job is not None
    return job


def _notes(ctx: ToolContext) -> list[str]:
    return task_jobs.completion_notes(ctx.task_owner)


def _sent(monkeypatch, tmp_path, *lines: str, saved: bool = True) -> list[str]:
    """The user message each prompt among `lines` starts its turn with, typed
    into a REPL session, or into one that is not ``saved`` (`js -n`)."""
    cfg = offline_config(tmp_path)
    if not saved:
        cfg = replace(cfg, session_file=Path(os.devnull))
    cfg.prompts_dir.mkdir(parents=True, exist_ok=True)
    (cfg.prompts_dir / "01-prompt.md").write_text("sys\n", encoding="utf-8")
    turns = record_turns(monkeypatch)
    run_repl(monkeypatch, cfg, list(lines), wait=True)
    return [str(turn.messages[-1]["content"]) for turn in turns]


def _subagent_ctx() -> ToolContext:
    child = _ctx()
    child.delivers_task_results = True
    child.task_depth = 1
    return child


def test_background_returns_a_handle_while_the_worker_still_runs(workers, ctx, loop_sup):
    began = time.monotonic()
    started = subagents.task(tasks=["alpha"], agent_id="do", background=True, context=ctx)
    assert time.monotonic() - began < 5
    handle = _handle(started)
    assert workers.started.wait(5)
    assert _job(handle, ctx).running()


def test_poll_reports_running_then_the_result(workers, ctx, loop_sup):
    handle = _handle(subagents.task(tasks=["alpha"], agent_id="do", background=True, context=ctx))
    polled = subagents.task(action="poll", handle=handle, context=ctx)
    assert _says_running(polled, handle)

    workers.release.set()
    result_of(_job(handle, ctx))
    done = subagents.task(action="poll", handle=handle, context=ctx)
    assert not _says_running(done, handle)
    assert "result of alpha" in done


def test_wait_blocks_for_the_result_and_a_timeout_returns_running(workers, loop_sup):
    ctx = _ctx()  # nothing hands this context its results, so it waits on them
    handle = _handle(subagents.task(tasks=["alpha", "beta"], agent_id="do", background=True, context=ctx))
    assert _says_running(subagents.task(action="wait", handle=handle, timeout=1, context=ctx), handle)

    threading.Timer(0.2, workers.release.set).start()
    finished = subagents.task(action="wait", handle=handle, context=ctx)
    # In the order the tasks were given, so each answer is known by its place.
    assert -1 < finished.find("result of alpha") < finished.find("result of beta")


def test_the_result_is_saved_where_the_handle_says(workers, ctx, loop_sup):
    started = subagents.task(tasks=["alpha"], agent_id="do", background=True, context=ctx)
    job = _job(_handle(started), ctx)
    assert str(job.result_path) in started
    workers.release.set()
    result_of(job)
    assert job.result_path.read_text(encoding="utf-8") == "result of alpha"


def test_kill_cancels_the_workers(workers, ctx, loop_sup):
    handle = _handle(subagents.task(tasks=["alpha"], agent_id="do", background=True, context=ctx))
    assert workers.started.wait(5)
    killed = subagents.task(action="kill", handle=handle, context=ctx)
    assert handle in killed and not _says_running(killed, handle)
    assert workers.cancelled.wait(5)
    assert _job(handle, ctx).cancelled()
    assert _notes(ctx) == []


def test_poll_defaults_to_the_newest_running_task_and_rejects_malformed_handles(workers, ctx, loop_sup):
    handle = _handle(subagents.task(tasks=["alpha"], agent_id="do", background=True, context=ctx))
    assert _says_running(subagents.task(action="poll", context=ctx), handle)
    assert subagents.task(action="poll", handle="nope", context=ctx).startswith("ERROR")
    assert subagents.task(action="dance", context=ctx).startswith("ERROR")


def test_a_finished_unread_task_is_named_in_the_next_user_message(workers, ctx, monkeypatch, tmp_path, loop_sup):
    started = subagents.task(tasks=["alpha"], agent_id="do", background=True, context=ctx)
    job = _job(_handle(started), ctx)
    workers.release.set()
    result_of(job)

    text, again = _sent(monkeypatch, tmp_path, "next", "again")
    assert text.startswith("next")
    note = re.search(r"<js-reminder>(.*?)</js-reminder>", text, re.S).group(1)
    assert job.id in note and str(job.result_path) in note
    # Only once.
    assert "<js-reminder>" not in again


def test_finished_tasks_share_the_repl_models_remaining_room(workers, ctx, monkeypatch, tmp_path, loop_sup):
    monkeypatch.setattr(context_window, "resolve_context_window", lambda *a, **k: 8192)
    jobs = [
        _job(_handle(subagents.task(tasks=[letter * 40000], agent_id="do", background=True, context=ctx)), ctx)
        for letter in ("界", "語")
    ]
    workers.release.set()
    for job in jobs:
        result_of(job)

    [sent] = _sent(monkeypatch, tmp_path, "next")
    cfg = offline_config(tmp_path)
    room = context_window.attachment_room(cfg, "sys", [{"role": "user", "content": "next"}]).bytes
    sizes = [sent.count(letter) * len(letter.encode()) for letter in ("界", "語")]
    assert all(sizes) and sum(sizes) <= room
    assert all(str(job.result_path) in sent for job in jobs)


def test_a_result_already_read_gets_no_reminder(workers, ctx, loop_sup):
    handle = _handle(subagents.task(tasks=["alpha"], agent_id="do", background=True, context=ctx))
    workers.release.set()
    result_of(_job(handle, ctx))
    assert "result of alpha" in subagents.task(action="poll", handle=handle, context=ctx)
    assert _notes(ctx) == []


def test_a_subagents_own_background_task_is_not_reminded_to_the_operator(workers, ctx, loop_sup):
    child = _subagent_ctx()
    handle = _handle(subagents.task(tasks=["alpha"], agent_id="do", background=True, context=child))
    workers.release.set()
    result_of(_job(handle, child))
    assert _notes(ctx) == []
    assert _notes(child) == []


def test_each_context_sees_only_its_own_tasks(workers, ctx, loop_sup):
    handle = _handle(subagents.task(tasks=["alpha"], agent_id="do", background=True, context=ctx))
    child = _subagent_ctx()
    # The subagent cannot reach the main agent's task, by handle or by default.
    unavailable = subagents.task(action="poll", handle="t999999999", context=child)
    assert not unavailable.startswith("ERROR")
    assert subagents.task(action="poll", handle=handle, context=child) == unavailable.replace("t999999999", handle)
    assert subagents.task(action="poll", context=child).startswith("ERROR")
    assert subagents.task(action="kill", handle=handle, context=child).startswith("ERROR")
    own = _handle(subagents.task(tasks=["beta"], agent_id="do", background=True, context=child))
    # Without a handle the main agent gets its own task, not the newer one.
    assert _says_running(subagents.task(action="poll", context=ctx), handle)
    assert task_jobs.find(own, ctx.task_owner) is None

    workers.release.set()
    result_of(_job(handle, ctx))
    result_of(_job(own, child))
    notes = _notes(ctx)
    assert len(notes) == 1 and handle in notes[0]


@pytest.mark.parametrize("finished_before_new", [False, True])
def test_new_drops_the_reminder_and_preserves_control(workers, ctx, monkeypatch, tmp_path, finished_before_new, loop_sup):
    """In a session that is not saved, /new clears the chat and the REPL goes on."""
    handle = _handle(subagents.task(tasks=["alpha"], agent_id="do", background=True, context=ctx))
    job = _job(handle, ctx)
    if finished_before_new:
        workers.release.set()
        result_of(job)
    [sent] = _sent(monkeypatch, tmp_path, "/new", "next", saved=False)
    assert "<js-reminder>" not in sent
    if not finished_before_new:
        assert _says_running(subagents.task(action="poll", handle=handle, context=ctx), handle)
        workers.release.set()
        result_of(job)
    assert _notes(ctx) == []
    assert "result of alpha" in subagents.task(action="poll", handle=handle, context=ctx)


def test_finished_subagent_tasks_do_not_pile_up(workers, ctx, loop_sup):
    workers.release.set()
    child = _subagent_ctx()
    child.subagent_tree_max = 0  # no cap on how many it starts
    for _ in range(task_jobs.KEEP_FINISHED_JOBS + 4):
        handle = _handle(subagents.task(tasks=["alpha"], agent_id="do", background=True, context=child))
        result_of(_job(handle, child))
    time.sleep(0.05)
    assert len(task_jobs.jobs(child.task_owner)) <= task_jobs.KEEP_FINISHED_JOBS + 1


def test_new_retains_the_latest_completion_per_owner(ctx, loop_sup, monkeypatch, tmp_path):
    loop, _sup = loop_sup
    cfg = replace(offline_config(tmp_path), session_file=Path(os.devnull))
    registry = ToolRegistry(subagents.tools(), {})
    other = _subagent_ctx()

    async def exercise():
        release = asyncio.Event()

        async def worker(idx, total, item, *args, **kwargs):
            if item == "old":
                await release.wait()
            return f"result of {item}"

        monkeypatch.setattr(subagents, "_run_one_task_async", worker)

        async def start(item, owner=ctx):
            reply = await subagents.task_async(tasks=[item], agent_id="do", background=True, context=owner)
            return _job(_handle(reply), owner)

        old = await start("old")
        other_job = await start("other", other)
        await task_jobs.wait_async(other_job, 5)
        newer = []
        for i in range(task_jobs.KEEP_FINISHED_JOBS):
            job = await start(f"newer {i}")
            await task_jobs.wait_async(job, 5)
            newer.append(job)

        state = types.SimpleNamespace(messages=[{"role": "user", "content": "before /new"}])
        repl_session_commands._cmd_new("", state, cfg)
        assert state.messages == []
        assert _job(old.id, ctx).running()
        release.set()
        await task_jobs.wait_async(old, 5)
        assert _notes(ctx) == []

        batches = [
            [(str(i), "task", json.dumps({"action": "poll", "handle": handle}))]
            for i, handle in enumerate([old.id, f"{old.id}.1", newer[0].id, f"{newer[0].id}.1", f"{old.id}.2"])
        ]
        turn = await run_turn_async(tmp_path, monkeypatch, registry, batches, context=ctx)
        results = turn.results()
        assert "result of old" in results["0"]
        assert old.workers[0].name in results["1"]
        assert old.workers[0].state == "done"
        assert task_jobs.find(newer[0].id, ctx.task_owner) is None
        assert _job(other_job.id, other) is other_job
        assert len(results) == len(batches)
        for key in ("2", "3", "4"):
            assert not results[key].startswith("ERROR")

    _on_loop(loop, exercise())


def test_poll_misses_do_not_use_the_tool_retry_budget(ctx, loop_sup, monkeypatch, tmp_path):
    loop, _sup = loop_sup
    registry = ToolRegistry(subagents.tools(), {})
    calls = [
        (str(i), "task", json.dumps({"action": action, "handle": handle}))
        for i, (action, handle) in enumerate(
            [("poll", "t999.1")] * 4 + [("poll", "t999.x"), ("kill", "t999")]
        )
    ]
    # Counted, the four identical misses would steer the model off at two.
    cfg = turn_config(tmp_path, settings={"TOOL_ERRORS_MAX": 2})
    turn = _on_loop(loop, run_turn_async(tmp_path, monkeypatch, registry, [[call] for call in calls], cfg=cfg,
                                         context=ctx))
    results = turn.results()
    assert len(results) == len(calls)
    for key in ("0", "1", "2", "3"):
        assert "t999.1" in results[key]
    for key in ("4", "5"):
        assert results[key].startswith("ERROR")
    assert not any(message.get("steered") for message in turn.messages)


def test_explicit_blank_handles_do_not_target_the_default(workers, ctx, loop_sup, monkeypatch, tmp_path):
    loop, _sup = loop_sup
    registry = ToolRegistry(subagents.tools(), {})
    handle = _handle(subagents.task(tasks=["alpha"], agent_id="do", background=True, context=ctx))
    job = _job(handle, ctx)
    args = [
        {"action": "poll", "handle": ""},
        {"action": "kill", "handle": " \t\n"},
        {"action": "poll"},
    ]
    batches = [[(str(i), "task", json.dumps(arg))] for i, arg in enumerate(args)]
    try:
        results = _on_loop(loop, run_turn_async(tmp_path, monkeypatch, registry, batches, context=ctx)).results()
        assert results["0"].startswith("ERROR")
        assert results["1"].startswith("ERROR")
        assert _says_running(results["2"], handle)
    finally:
        workers.release.set()
        result_of(job)


def _coder_in(root) -> None:
    """The agent `do` among the agents a turn's offline config reaches."""
    (root / "subagents" / "do").mkdir(parents=True)
    (root / "subagents" / "do" / "01-prompt.md").write_text("WORKER\n", encoding="utf-8")


def test_pruning_reclaims_dead_owners_and_preserves_live_results(ctx, loop_sup, monkeypatch, tmp_path):
    loop, _sup = loop_sup
    _coder_in(tmp_path)
    registry = ToolRegistry(subagents.tools(), {})

    async def worker(idx, total, item, *args, **kwargs):
        return f"result of {item}"

    monkeypatch.setattr(subagents, "_run_one_task_async", worker)

    sync_owner = _ctx()
    sync_owner_ref = weakref.ref(sync_owner)
    sync_handle = _handle(subagents.task(tasks=["sync"], agent_id="do", background=True, context=sync_owner))
    result_of(_job(sync_handle, sync_owner))
    sync_job = weakref.ref(_job(sync_handle, sync_owner))
    del sync_owner

    async def dispatch(context, **args):
        turn = await run_turn_async(tmp_path, monkeypatch, registry, [[("call", "task", json.dumps(args))]],
                                    context=context)
        return turn.results()["call"]

    async def exercise():
        async def finish(owner, item):
            reply = await dispatch(owner, tasks=[item], agent_id="do", background=True)
            job = _job(_handle(reply), owner)
            await task_jobs.wait_async(job, 5)
            assert not job.running()
            return job.id

        recent = await finish(ctx, "recent")
        assert "result of recent" in await dispatch(ctx, action="poll", handle=recent)
        pending = await finish(ctx, "pending")

        retired = _ctx()
        owner_ref = weakref.ref(retired)
        orphaned = weakref.ref(_job(await finish(retired, "orphaned"), retired))
        assert orphaned() is not None
        del retired
        gc.collect()
        assert owner_ref() is None and sync_owner_ref() is None
        assert orphaned() is None and sync_job() is None

        await finish(_subagent_ctx(), "unrelated")
        assert "result of recent" in await dispatch(ctx, action="poll", handle=recent)
        assert pending in {job.id for job in task_jobs.outstanding(ctx.task_owner)}
        assert any("result of pending" in note for note in _notes(ctx))

    _on_loop(loop, exercise())


def test_foreground_task_still_returns_the_result(workers):
    workers.release.set()
    assert subagents.task(tasks=["alpha"], agent_id="do", background=False, context=_ctx()) == "result of alpha"


def test_the_main_agent_never_waits_on_its_tasks(workers, ctx, loop_sup):
    # A main agent parked in a wait cannot hear the operator: background=false
    # still returns a handle, and wait is refused while the task runs on.
    started = subagents.task(tasks=["alpha"], agent_id="do", background=False, context=ctx)
    job = _job(_handle(started), ctx)
    try:
        assert 'action="wait"' not in started
        assert subagents.task(action="wait", handle=job.id, timeout=10, context=ctx).startswith("ERROR")
        assert job.running()
    finally:
        workers.release.set()
        result_of(job)


def test_an_idle_main_agent_is_told_how_its_result_reaches_it(ctx):
    # With SUBAGENT_WAKE off no turn of its own starts: the result rides the next line.
    wake_on = subagents._when_idle(ctx)
    ctx.config.settings = {"SUBAGENT_WAKE": False}
    assert subagents._when_idle(ctx) != wake_on


def test_the_main_agent_never_waits_under_the_supervisor(workers, ctx, loop_sup):
    loop, _sup = loop_sup

    async def call(**kwargs) -> str:
        return await subagents.task_async(context=ctx, **kwargs)

    started = asyncio.run_coroutine_threadsafe(
        call(tasks=["alpha"], agent_id="do", background=False), loop).result(timeout=5)
    job = _job(_handle(started), ctx)
    try:
        refused = asyncio.run_coroutine_threadsafe(call(action="wait", handle=job.id), loop).result(timeout=5)
        assert refused.startswith("ERROR")
        assert job.running()
    finally:
        workers.release.set()
        result_of(job)


def test_under_the_supervisor_the_task_outlives_the_turn_that_started_it(workers, loop_sup):
    loop, sup = loop_sup
    ctx = _ctx()  # waits on its tasks

    async def turn() -> str:
        return await subagents.task_async(tasks=["alpha"], agent_id="do", background=True, context=ctx)

    started = asyncio.run_coroutine_threadsafe(turn(), loop).result(timeout=5)
    handle = _handle(started)
    assert workers.started.wait(5)
    assert [job.kind for job in sup.jobs()] == ["subagent"]

    async def wait() -> str:
        return await subagents.task_async(action="wait", handle=handle, timeout=10, context=ctx)

    threading.Timer(0.2, workers.release.set).start()
    finished = asyncio.run_coroutine_threadsafe(wait(), loop).result(timeout=15)
    assert "result of alpha" in finished


def test_a_sync_call_under_the_supervisor_runs_the_task_on_the_repl_loop(workers, loop_sup):
    _loop, sup = loop_sup
    ctx = _ctx()  # waits on its tasks
    # A dispatch thread calls the sync tool while the REPL loop is live.
    started = subagents.task(tasks=["alpha"], agent_id="do", background=True, context=ctx)
    handle = _handle(started)
    assert workers.started.wait(5)
    deadline = time.monotonic() + 5
    while not sup.jobs() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert [job.kind for job in sup.jobs()] == ["subagent"]
    assert _says_running(subagents.task(action="poll", handle=handle, context=ctx), handle)
    threading.Timer(0.2, workers.release.set).start()
    assert "result of alpha" in subagents.task(action="wait", handle=handle, timeout=10, context=ctx)


def test_kill_of_a_sync_started_task_under_the_supervisor_cancels_it(workers, ctx, loop_sup):
    handle = _handle(subagents.task(tasks=["alpha"], agent_id="do", background=True, context=ctx))
    assert workers.started.wait(5)
    subagents.task(action="kill", handle=handle, context=ctx)
    assert workers.cancelled.wait(5)
    assert _job(handle, ctx).cancelled()


def test_the_runtime_dispatch_passes_background_and_handle_through(workers, loop_sup, tmp_path, monkeypatch):
    loop, _sup = loop_sup
    _coder_in(tmp_path)
    ctx = _ctx()  # waits on its tasks
    registry = ToolRegistry(subagents.tools(), {})

    def dispatch(call_id: str, args: str) -> str:
        turn = run_turn_async(tmp_path, monkeypatch, registry, [[(call_id, "task", args)]], context=ctx)
        return asyncio.run_coroutine_threadsafe(turn, loop).result(timeout=10).results()[call_id]

    started = dispatch("c1", '{"tasks": ["alpha"], "agent_id": "do", "background": true}')
    handle = _handle(started)
    assert workers.started.wait(5)
    assert _says_running(dispatch("c2", json.dumps({"action": "poll", "handle": handle})), handle)
    threading.Timer(0.2, workers.release.set).start()
    finished = dispatch("c3", json.dumps({"action": "wait", "handle": handle, "timeout": 10}))
    assert "result of alpha" in finished


def test_kill_under_the_supervisor_does_not_block_the_loop(workers, ctx, loop_sup):
    loop, _sup = loop_sup

    async def call(**kwargs) -> str:
        return await subagents.task_async(context=ctx, **kwargs)

    started = asyncio.run_coroutine_threadsafe(
        call(tasks=["alpha"], agent_id="do", background=True), loop).result(timeout=5)
    assert workers.started.wait(5)
    began = time.monotonic()
    handle = _handle(started)
    killed = asyncio.run_coroutine_threadsafe(call(action="kill", handle=handle), loop).result(timeout=10)
    assert handle in killed and not _says_running(killed, handle)
    assert time.monotonic() - began < task_jobs.KILL_GRACE_S
    assert workers.cancelled.wait(5)


class SlowToStop:
    """Child turns that run until cancelled, then take a while to wind down,
    as a subagent closing its tools does."""

    def __init__(self, wind_down: float) -> None:
        self.wind_down = wind_down
        self.stopping = 0

    async def run(self, idx, total, item, context, parent_cfg, full_registry, agent_id, session_id, model=""):
        try:
            while True:
                await asyncio.sleep(0.01)
        except asyncio.CancelledError:
            self.stopping += 1
            await asyncio.shield(asyncio.sleep(self.wind_down))
            raise


def test_a_turn_cancelled_while_its_kills_wait_keeps_what_each_kill_did(ctx, loop_sup, monkeypatch, tmp_path):
    # The operator cancels the turn while a batch of kills waits for the
    # killed workers to wind down: each kill is done, and says so.
    loop, sup = loop_sup
    slow = SlowToStop(wind_down=0.5)
    monkeypatch.setattr(subagents, "_run_one_task_async", slow.run)

    async def start() -> str:
        return await subagents.task_async(tasks=["alpha"], agent_id="do", background=True, context=ctx)

    handles = [_handle(_on_loop(loop, start())) for _ in range(3)]
    calls = [(f"kill-{handle}", "task", json.dumps({"action": "kill", "handle": handle})) for handle in handles]
    turn = turn_script(tmp_path, monkeypatch, [calls])
    registry = ToolRegistry(subagents.tools(), {})

    async def cancelled_turn() -> asyncio.Task:
        job = sup.spawn(runtime.run_turn_async(
            turn_config(tmp_path), "SYS", turn.messages, turn.telemetry,
            trace=False, tool_registry=registry, tool_context=ctx, suppress_output=True), kind="turn")
        while slow.stopping < len(handles):
            await asyncio.sleep(0.01)
        job.task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await job.task
        return job.task

    task = _on_loop(loop, cancelled_turn())
    assert task.cancelled()
    results = turn.results()
    assert sorted(results) == sorted(call_id for call_id, _name, _args in calls)
    for handle in handles:
        assert results[f"kill-{handle}"].startswith(f"killed task {handle}")
        job = _job(handle, ctx)
        _until(lambda job=job: not job.running(), "the killed task to end")
        assert job.cancelled()
    # Each result was read with the kill: no reminder repeats it.
    assert _notes(ctx) == []


def test_a_waiter_cancelled_as_its_job_ends_cancelled_is_cancelled(workers, ctx, loop_sup):
    # The caller's own cancellation is not taken for the job's.
    loop, _sup = loop_sup
    handle = _handle(subagents.task(tasks=["alpha"], agent_id="do", background=True, context=ctx))
    job = _job(handle, ctx)
    assert workers.started.wait(5)

    async def waiter_and_kill() -> bool:
        waiter = asyncio.ensure_future(task_jobs.wait_async(job, None))
        await asyncio.sleep(0.05)
        job.task.add_done_callback(lambda _done: waiter.cancel())
        job.kill()
        with contextlib.suppress(asyncio.CancelledError):
            await waiter
        return waiter.cancelled()

    assert _on_loop(loop, waiter_and_kill())


def test_an_idle_repl_wakes_the_agent_with_a_finished_result(workers, ctx, monkeypatch, tmp_path):
    cfg = offline_config(tmp_path)
    cfg.prompts_dir.mkdir(parents=True, exist_ok=True)
    (cfg.prompts_dir / "01-prompt.md").write_text("sys\n", encoding="utf-8")
    turns = record_turns(monkeypatch)

    async def lines(_on_line) -> None:
        await subagents.task_async(tasks=["alpha"], agent_id="do", background=True, context=ctx)
        workers.release.set()
        deadline = time.monotonic() + 10
        while not turns and time.monotonic() < deadline:
            await asyncio.sleep(0.01)

    run_repl(monkeypatch, cfg, lines)
    [turn] = turns
    sent = str(turn.messages[-1]["content"])
    assert "result of alpha" in sent


def test_an_idle_repl_with_subagent_wake_off_waits_for_the_next_line(workers, ctx, monkeypatch, tmp_path):
    cfg = offline_config(tmp_path)
    cfg.prompts_dir.mkdir(parents=True, exist_ok=True)
    (cfg.prompts_dir / "01-prompt.md").write_text("sys\n", encoding="utf-8")
    turns = record_turns(monkeypatch)

    async def lines(on_line) -> None:
        await on_line("/set SUBAGENT_WAKE off")
        started = await subagents.task_async(tasks=["alpha"], agent_id="do", background=True, context=ctx)
        workers.release.set()
        await task_jobs.wait_async(_job(_handle(started), ctx), 5)
        await asyncio.sleep(0.2)
        assert turns == []
        await on_line("next")

    run_repl(monkeypatch, cfg, lines)
    [turn] = turns
    sent = str(turn.messages[-1]["content"])
    assert sent.startswith("next") and "result of alpha" in sent


def _prompt_turns(monkeypatch, first) -> list[str]:
    """What each turn of a `-p` run is sent. ``first`` runs in the first turn, with its keywords."""
    sent: list[str] = []

    async def turn(cfg, system, messages, telemetry, **kwargs):
        sent.append(str(messages[-1]["content"]))
        messages.append({"role": "assistant", "content": "done"})
        if len(sent) == 1:
            await first(cfg=cfg, system=system, messages=messages, **kwargs)

    monkeypatch.setattr(runtime, "run_turn_async", turn)
    return sent


def test_a_prompt_run_gives_the_agent_each_background_result_before_it_ends(workers, monkeypatch, tmp_path):
    _prompt_agent(tmp_path, monkeypatch, {})

    async def start(tool_context, **_kwargs):
        await subagents.task_async(tasks=["alpha"], agent_id="do", background=True, context=tool_context)
        threading.Timer(0.2, workers.release.set).start()

    sent = _prompt_turns(monkeypatch, start)
    assert js(monkeypatch, "-n", "-p", "look") == 0
    [first, second] = sent
    assert first == "look" and "result of alpha" in second
    assert task_jobs.outstanding(runtime.T.STOCK_CONTEXT.task_owner) == []


def test_a_prompt_run_can_pick_up_explicit_background_work_mid_turn_with_wake_off(workers, monkeypatch, tmp_path):
    _prompt_agent(tmp_path, monkeypatch, {})
    monkeypatch.setattr(context_window, "resolve_context_window", lambda *a, **k: 100_000)
    turns = []

    async def turn(cfg, system, messages, telemetry, *, tool_context, steer, **kwargs):
        turns.append(messages[-1]["content"])
        assert not tool_context.delivers_task_results
        started = await subagents.task_async(
            tasks=["alpha"], agent_id="do", background=True, context=tool_context)
        job = _job(_handle(started), tool_context)
        workers.release.set()
        await task_jobs.wait_async(job, 5)
        assert "result of alpha" in steer()["content"]
        assert steer() is None
        messages.append({"role": "assistant", "content": "done"})

    monkeypatch.setattr(runtime, "run_turn_async", turn)
    assert js(monkeypatch, "-n", "--extra", "SUBAGENT_WAKE=off", "-p", "look") == 0
    assert turns == ["look"]


@pytest.mark.parametrize("sent", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP], ids=["int", "term", "hup"])
@pytest.mark.parametrize("waiting", [False, True], ids=["in-turn", "waiting-on-tasks"])
def test_a_stopped_prompt_run_ends_its_subagents_first(monkeypatch, tmp_path, sent, waiting):
    _prompt_agent(tmp_path, monkeypatch, {})
    monkeypatch.setattr(context_window, "resolve_context_window", lambda *a, **k: 100_000)
    ended: list[str] = []
    jobs: list[task_jobs.TaskJob] = []
    signal.signal(signal.SIGHUP, signal.SIG_DFL)  # `nohup` has it ignored
    monkeypatch.setattr(console, "end_within_limit", lambda: None)

    async def worker(idx, total, item, *args, **kwargs):
        if len(jobs[0].workers) == idx:
            asyncio.get_running_loop().call_later(0.05, os.kill, os.getpid(), sent)
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0.05)  # it closes its tools
            ended.append(item)

    async def turn(cfg, system, messages, telemetry, *, tool_context, **kwargs):
        assert signal.getsignal(sent) is not signal.SIG_DFL
        started = await subagents.task_async(tasks=["alpha", "beta"], agent_id="do", context=tool_context)
        jobs.append(_job(_handle(started), tool_context))
        if not waiting:
            await asyncio.Event().wait()
        messages.append({"role": "assistant", "content": "started them"})

    monkeypatch.setattr(subagents, "_run_one_task_async", worker)
    monkeypatch.setattr(runtime, "run_turn_async", turn)
    assert js(monkeypatch, "-n", "-p", "look") == 130
    assert sorted(ended) == ["alpha", "beta"]
    assert jobs[0].cancelled() and {w.state for w in jobs[0].workers} == {"stopped"}


@pytest.mark.parametrize("has_room", [True, False], ids=["room", "full"])
def test_a_prompt_run_limits_background_results_to_the_models_remaining_room(workers, monkeypatch, tmp_path, has_room):
    _prompt_agent(tmp_path, monkeypatch, {})
    monkeypatch.setattr(context_window, "resolve_context_window", lambda *a, **k: 8192)
    seen = {}

    async def start(cfg, system, messages, tool_context, **_kwargs):
        seen["room"] = context_window.attachment_room(cfg, system, messages, context=tool_context).bytes
        job = seen["job"] = _job(_handle(await subagents.task_async(
            tasks=["界" * 40000], agent_id="do", background=True, context=tool_context)), tool_context)
        workers.release.set()
        await task_jobs.wait_async(job, 5)

    sent = _prompt_turns(monkeypatch, start)
    js(monkeypatch, "-n", "-p", "previous prompt " * (1 if has_room else 1050))

    [_first, second] = sent
    size = second.count("界") * len("界".encode())
    assert size <= seen["room"]
    assert bool(size) == has_room
    assert str(seen["job"].result_path) in second



class Chatty:
    """Child turns that read what is sent to them: each keeps a transcript in
    its worker, answers a sent "finish" by ending, and a resumed session
    answers its message at once."""

    def __init__(self, tmp_path) -> None:
        self.tmp_path = tmp_path
        self.heard: list[str] = []
        self.cancelled: list[int] = []

    async def run(self, idx, total, item, context, parent_cfg, full_registry, agent_id, session_id, model=""):
        if session_id:
            return f"resumed {session_id}: {item}"
        worker = task_jobs.CURRENT_WORKER.get()
        worker.session_file = session_store.session_file_of(self.tmp_path / f"worker-{idx}")
        worker.messages = [{"role": "user", "content": item},
                           {"role": "assistant", "content": f"working on {item}",
                            "tool_calls": [{"function": {"name": "read"}}]}]
        try:
            while True:
                sent = worker.take_inbox()
                if sent is not None:
                    self.heard.append(_plain(sent["content"]))
                    if "finish" in sent["content"]:
                        return f"result of {item}"
                await asyncio.sleep(0.01)
        except asyncio.CancelledError:
            self.cancelled.append(idx)
            raise


@pytest.fixture
def chatty(monkeypatch, tmp_path):
    fake = Chatty(tmp_path)
    monkeypatch.setattr(subagents, "_run_one_task_async", fake.run)
    return fake


def test_the_main_agent_gets_a_handle_at_once_by_default(workers, ctx, loop_sup):
    started = subagents.task(tasks=["alpha", "beta"], agent_id="do", context=ctx)
    job = _job(_handle(started), ctx)
    assert job.running()
    assert [w.handle for w in job.workers] == [f"{job.id}.1", f"{job.id}.2"]


def test_a_context_nothing_hands_results_to_waits_by_default(workers, ctx):
    workers.release.set()
    assert subagents.task(tasks=["alpha"], agent_id="do", context=_ctx()) == "result of alpha"


def test_a_subagent_waits_for_its_own_subagents_by_default(workers, ctx):
    workers.release.set()
    assert subagents.task(tasks=["alpha"], agent_id="do", context=_subagent_ctx()) == "result of alpha"


def test_poll_shows_each_subagent_at_work(chatty, ctx, loop_sup):
    job = _job(_handle(subagents.task(tasks=["alpha", "beta"], agent_id="do", context=ctx)), ctx)
    _until(lambda: all(w.messages for w in job.workers), "workers started")
    polled = subagents.task(action="poll", handle=job.id, context=ctx)
    assert all(worker.handle in polled for worker in job.workers)
    detailed = subagents.task(action="poll", handle=job.id, detail=True, context=ctx)
    for worker in job.workers:
        assert worker.handle in detailed and str(worker.session_file) in detailed
    assert "working on beta" in detailed and "read" in detailed
    one = subagents.task(action="poll", handle=f"{job.id}.2", context=ctx)
    assert "working on beta" in one and "working on alpha" not in one
    listed = subagents.task(action="list", context=ctx)
    assert job.id in listed and f"{job.id}.1" in listed


def test_send_reaches_a_running_subagent(chatty, ctx, loop_sup):
    job = _job(_handle(subagents.task(tasks=["alpha"], agent_id="do", context=ctx)), ctx)
    _until(lambda: job.workers[0].messages, "worker started")
    assert not subagents.task(action="send", handle=job.id, message="please finish", context=ctx).startswith("ERROR")
    assert result_of(job) == "result of alpha"
    assert chatty.heard == ["please finish"]


def test_send_to_one_of_several_reaches_only_it_and_to_the_task_reaches_each(chatty, ctx, loop_sup):
    job = _job(_handle(subagents.task(tasks=["alpha", "beta"], agent_id="do", context=ctx)), ctx)
    subagents.task(action="send", handle=f"{job.id}.2", message="finish", context=ctx)
    _until(lambda: job.workers[1].state == "done", "second worker done")
    assert job.workers[0].running()
    # The task's handle reaches each of its subagents still running.
    assert not subagents.task(action="send", handle=job.id, message="all finish", context=ctx).startswith("ERROR")
    assert result_of(job)
    assert chatty.heard == ["finish", "all finish"]
    # With none running, a send to the task has no one to read it.
    assert subagents.task(action="send", handle=job.id, message="hi", context=ctx).startswith("ERROR")


def test_send_to_a_finished_subagent_continues_its_session(chatty, ctx, loop_sup):
    job = _job(_handle(subagents.task(tasks=["alpha"], agent_id="do", context=ctx)), ctx)
    _until(lambda: job.workers[0].messages, "worker started")
    subagents.task(action="send", handle=job.id, message="finish", context=ctx)
    result_of(job)
    again = _job(_handle(subagents.task(action="send", handle=f"{job.id}.1", message="and the tests?",
                                        context=ctx)), ctx)
    assert again.id != job.id
    assert result_of(again) == f"resumed {chatty.tmp_path / "worker-1"}: and the tests?"


@pytest.mark.parametrize("depth", [0, 1])
def test_a_resumed_subagent_keeps_the_model_and_effort_it_ran_on(chatty, ctx, monkeypatch, depth, loop_sup):
    seen: dict = {}
    first = chatty.run

    async def run(idx, total, item, context, parent_cfg, full_registry, agent_id, session_id, model="",
                  reasoning=""):
        if session_id:
            seen.update(model=model, reasoning=reasoning, resumed=subagents._CALL.get().resumed)
        return await first(idx, total, item, context, parent_cfg, full_registry, agent_id, session_id, model)

    monkeypatch.setattr(subagents, "_run_one_task_async", run)
    caller = ctx if depth == 0 else _subagent_ctx()
    job = _job(_handle(subagents.task(tasks=["alpha"], agent_id="do", background=True, context=caller)), caller)
    _until(lambda: job.workers[0].messages, "worker started")
    [worker] = job.workers
    # What its start chose, which its agent.yaml or the caller would not choose again.
    worker.model, worker.effort = "cpa/the-model-it-ran-on", "xhigh"
    subagents.task(action="send", handle=job.id, message="finish", context=caller)
    result_of(job)
    again = _job(_handle(subagents.task(action="send", handle=worker.handle, message="and the tests?",
                                        context=caller)), caller)
    result_of(again)
    assert seen == {"model": "cpa/the-model-it-ran-on", "reasoning": "xhigh", "resumed": True}


@pytest.mark.parametrize(("named", "told"), [
    ({}, False), ({"model": "cpa/one", "reasoning": "xhigh"}, False),
    ({"reasoning": "medium"}, True), ({"model": "cpa/two"}, True),
])
def test_a_send_that_moves_a_finished_worker_to_another_model_or_effort_says_the_cache_is_lost(
        chatty, ctx, loop_sup, named, told):
    job = _job(_handle(subagents.task(tasks=["alpha"], agent_id="do", background=True, context=ctx)), ctx)
    _until(lambda: job.workers[0].messages, "worker started")
    [worker] = job.workers
    worker.model, worker.effort = "cpa/one", "xhigh"
    subagents.task(action="send", handle=job.id, message="finish", context=ctx)
    result_of(job)

    def reply(**named) -> str:
        """What the send answers, without what names the new task."""
        text = subagents.task(action="send", handle=worker.handle, message="and the tests?", context=ctx, **named)
        again = _job(_handle(text), ctx)
        result_of(again)
        return text.replace(str(again.result_path), "").replace(again.id, "")

    # It says something else than when the worker goes on as it ran.
    assert (reply(**named) != reply()) is told


def test_kill_of_one_subagent_leaves_the_others_running(chatty, ctx, loop_sup):
    job = _job(_handle(subagents.task(tasks=["alpha", "beta"], agent_id="do", context=ctx)), ctx)
    _until(lambda: all(w.messages for w in job.workers), "workers started")
    stopped = subagents.task(action="kill", handle=f"{job.id}.1", context=ctx)
    assert not stopped.startswith("ERROR")
    _until(lambda: job.workers[0].state == "stopped", "first worker stopped")
    assert job.workers[1].running() and job.running()
    subagents.task(action="send", handle=f"{job.id}.2", message="finish", context=ctx)
    result = result_of(job)
    assert "result of beta" in result and job.workers[0].handle in result
    assert chatty.cancelled == [1]


def _agent(tmp_path, name: str = "do") -> None:
    agent = tmp_path / ".js" / "etc" / "agents" / "subagents" / name
    agent.mkdir(parents=True)
    (agent / "agent.yaml").write_text("tools: []\n", encoding="utf-8")
    (agent / "01-prompt.md").write_text("WORKER\n", encoding="utf-8")


def _real_turns(monkeypatch, tmp_path, turn) -> ToolContext:
    """A main agent's context whose subagents run their own turns through
    ``turn``, in place of the model."""
    from js.config import from_env

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("JS_DEFAULT_AGENT", raising=False)
    monkeypatch.delenv("JS_SESSION", raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(runtime, "run_turn_async", turn)
    _agent(tmp_path)
    main = ToolContext(cwd=tmp_path)
    main.config = from_env()
    main.delivers_task_results = True
    return main


def test_a_subagent_that_launches_its_own_stays_the_one_its_handle_reaches(monkeypatch, tmp_path, loop_sup):
    loop, _sup = loop_sup
    release = asyncio.Event()
    inner_ended = threading.Event()

    async def turn(cfg, system, messages, telemetry, *, tool_context=None, **kwargs):
        if messages[-1]["content"] == "outer":
            inner = await subagents.task_async(tasks=["inner"], agent_id="do", context=tool_context)
            inner_ended.set()
            await release.wait()
            messages.append({"role": "assistant", "content": f"outer saw {inner}"})
        else:
            messages.append({"role": "assistant", "content": "inner answer"})

    main = _real_turns(monkeypatch, tmp_path, turn)

    async def launch() -> str:
        return await subagents.task_async(tasks=["outer"], agent_id="do", context=main)

    handle = _handle(asyncio.run_coroutine_threadsafe(launch(), loop).result(timeout=10))
    [worker] = _job(handle, main).workers
    assert inner_ended.wait(10)

    # The inner subagent has come and gone: the handle still shows the outer one.
    assert [m["content"] for m in worker.messages if m["role"] == "user"] == ["outer"]
    outer_session = worker.session_file
    loop.call_soon_threadsafe(release.set)
    assert without_digest(result_of(_job(handle, main))) == "outer saw inner answer"
    assert worker.session_file == outer_session


def test_a_message_sent_after_a_subagents_last_tool_call_is_its_next_turn(monkeypatch, tmp_path, loop_sup):
    loop, _sup = loop_sup
    answering = threading.Event()
    release = asyncio.Event()

    async def turn(cfg, system, messages, telemetry, **kwargs):
        # No tool call, so no tool boundary reads what is sent meanwhile.
        if len([m for m in messages if m["role"] == "user"]) == 1:
            answering.set()
            await release.wait()
        if "fail" in messages[-1]["content"]:
            raise RuntimeError("provider down")
        messages.append({"role": "assistant", "content": f"answer to {_plain(messages[-1]['content'])}"})

    main = _real_turns(monkeypatch, tmp_path, turn)

    async def launch() -> str:
        return await subagents.task_async(tasks=["alpha"], agent_id="do", context=main)

    handle = _handle(asyncio.run_coroutine_threadsafe(launch(), loop).result(timeout=10))
    assert answering.wait(10)
    assert not subagents.task(action="send", handle=handle, message="and beta", context=main).startswith("ERROR")
    loop.call_soon_threadsafe(release.set)

    # Its first answer is still in the result, ahead of the one to the message.
    result = without_digest(result_of(_job(handle, main)))
    assert result.startswith("answer to alpha") and result.endswith("answer to and beta")
    [worker] = _job(handle, main).workers
    assert not worker.send("too late")

    # A further turn that fails is a failed task, which keeps the answer before it.
    answering.clear()
    loop.call_soon_threadsafe(release.clear)
    handle = _handle(asyncio.run_coroutine_threadsafe(launch(), loop).result(timeout=10))
    assert answering.wait(10)
    assert not subagents.task(action="send", handle=handle, message="now fail", context=main).startswith("ERROR")
    loop.call_soon_threadsafe(release.set)
    result = result_of(_job(handle, main))
    assert result.startswith("ERROR RuntimeError") and without_digest(result).endswith("answer to alpha")
    [worker] = _job(handle, main).workers
    assert worker.state == "error"

    # That result is held to the subagent's share of the result budget, as
    # any is, and what the cap keeps is the error.
    main.max_tool_result_bytes, main.subagent_result_share = 10, True
    answering.clear()
    loop.call_soon_threadsafe(release.clear)
    handle = _handle(asyncio.run_coroutine_threadsafe(launch(), loop).result(timeout=10))
    assert answering.wait(10)
    assert not subagents.task(action="send", handle=handle, message="now fail", context=main).startswith("ERROR")
    loop.call_soon_threadsafe(release.set)
    result = result_of(_job(handle, main))
    assert len(result.encode()) <= 10 and result.startswith("ERROR")
    [worker] = _job(handle, main).workers
    assert worker.state == "error"

    # A capped result keeps the answer to the message, and what room that
    # leaves goes to the answer before it.
    main.max_tool_result_bytes = 30
    answering.clear()
    loop.call_soon_threadsafe(release.clear)
    handle = _handle(asyncio.run_coroutine_threadsafe(launch(), loop).result(timeout=10))
    assert answering.wait(10)
    assert not subagents.task(action="send", handle=handle, message="and beta", context=main).startswith("ERROR")
    loop.call_soon_threadsafe(release.set)
    result = result_of(_job(handle, main))
    assert len(result.encode()) <= 30 and result.endswith("answer to and beta") and result.startswith("answer to")


@pytest.mark.parametrize(("senders", "author"), [
    (["main"], "main"),                # its caller's `task` send
    ([board.OWNER], None),             # the user's own words: `/agents`, `js say`
    (["main", board.OWNER], None),     # his among them
    (["main", "reviewer"], "js"),      # js hands it what several agents wrote
])
@pytest.mark.parametrize("ends", [False, True], ids=["at a tool boundary", "after its answer"])
def test_a_message_to_a_subagent_names_its_author_unless_the_user_wrote_it(monkeypatch, tmp_path, loop_sup, senders,
                                                                           author, ends):
    loop, _sup = loop_sup
    working = threading.Event()
    release = asyncio.Event()
    seen: list[dict] = []

    async def turn(cfg, system, messages, telemetry, *, steer=None, **kwargs):
        if not working.is_set():
            working.set()
            await release.wait()
            if not ends:
                messages.append(await steer())
        seen[:] = [dict(message) for message in messages if message["role"] == "user"]
        messages.append({"role": "assistant", "content": "done"})

    main = _real_turns(monkeypatch, tmp_path, turn)
    job = _job(_handle(subagents.task(tasks=["alpha"], agent_id="do", context=main)), main)
    assert working.wait(10)
    for sender in senders:
        assert job.workers[0].send(f"from {sender}", sender)
    loop.call_soon_threadsafe(release.set)
    result_of(job)

    prompt, came = seen
    # The task it was started on is no message of an agent's: it opens the chat.
    assert (prompt["content"], history_record.author(prompt)) == ("alpha", None)
    assert all(f"from {sender}" in came["content"] for sender in senders)
    assert history_record.author(came) == author
    # Only what joins a running turn is steered; after its answer it opens one.
    assert came.get("steered", False) is not ends


def test_a_task_result_a_subagent_reads_is_js_speaking(monkeypatch, tmp_path, loop_sup):
    inner_runs = threading.Event()
    release = asyncio.Event()
    seen: list[dict] = []

    async def turn(cfg, system, messages, telemetry, *, tool_context=None, steer=None, **kwargs):
        prompt = messages[-1]["content"]
        if prompt == "inner":
            inner_runs.set()
            await release.wait()
        elif prompt == "outer":
            # Word from above cuts its wait short: the result comes in a turn of its own.
            await subagents.task_async(tasks=["inner"], agent_id="do", context=tool_context)
            messages.append(await steer())
            release.set()
        else:
            seen.append(dict(messages[-1]))
        messages.append({"role": "assistant", "content": f"answer to {prompt}"})

    main = _real_turns(monkeypatch, tmp_path, turn)
    job = _job(_handle(subagents.task(tasks=["outer"], agent_id="do", context=main)), main)
    assert inner_runs.wait(10)
    assert job.workers[0].send("hurry", "main")
    result_of(job)

    [came] = seen
    assert "answer to inner" in came["content"]
    assert history_record.author(came) == "js"


def test_a_message_read_at_a_tool_boundary_stays_in_the_running_turn(monkeypatch, tmp_path, loop_sup):
    loop, _sup = loop_sup
    working = threading.Event()
    release = asyncio.Event()
    seen: list[tuple[str, str]] = []

    async def turn(cfg, system, messages, telemetry, *, steer=None, **kwargs):
        working.set()
        await release.wait()
        messages.append(await steer())
        opening = messages[turn_budget.last_user_message_index(messages)]
        seen.append((opening["content"], messages[-1]["content"]))
        messages.append({"role": "assistant", "content": "done"})

    main = _real_turns(monkeypatch, tmp_path, turn)
    handle = _handle(subagents.task(tasks=["alpha"], agent_id="do", context=main))
    assert working.wait(10)
    assert not subagents.task(action="send", handle=handle, message="also this", context=main).startswith("ERROR")
    loop.call_soon_threadsafe(release.set)
    result_of(_job(handle, main))

    [(opening, came)] = seen
    assert opening == "alpha"
    assert "also this" in came


@pytest.mark.parametrize("budget", [88, 256])
def test_failed_followup_after_empty_reply_keeps_its_status(monkeypatch, tmp_path, loop_sup, budget):
    loop, _sup = loop_sup
    answering = threading.Event()
    release = asyncio.Event()

    async def turn(cfg, system, messages, telemetry, **kwargs):
        prompt = messages[-1]["content"]
        if prompt == "alpha":
            answering.set()
            await release.wait()
            messages.append({"role": "assistant", "content": "", "reasoning": "thinking"})
        elif _plain(prompt) == "follow up":
            raise RuntimeError("provider down " * 40)
        else:
            messages.append({"role": "assistant", "content": "ERROR in sibling data"})

    main = _real_turns(monkeypatch, tmp_path, turn)
    main.max_tool_result_bytes, main.subagent_result_share = budget, True

    async def launch():
        return await subagents.task_async(tasks=["alpha", "beta"], agent_id="do", context=main)

    handle = _handle(asyncio.run_coroutine_threadsafe(launch(), loop).result(timeout=10))
    job = _job(handle, main)
    assert answering.wait(10)
    assert job.workers[0].send("follow up")
    loop.call_soon_threadsafe(release.set)
    assert "ERROR in sibling data" in result_of(job)
    assert job.workers[0].state == "error"
    assert job.workers[1].state == "done"
    if budget == 256:
        [note] = task_jobs.completion_notes(job.owner, result_max=budget)
        assert "ERROR RuntimeError" in note
        assert "ERROR in sibling data" in note


def test_a_result_due_with_a_typed_line_that_cannot_be_sent_still_reaches_the_model(workers, ctx, monkeypatch, tmp_path):
    from js import attach

    cfg = offline_config(tmp_path)
    cfg.prompts_dir.mkdir(parents=True, exist_ok=True)
    (cfg.prompts_dir / "01-prompt.md").write_text("sys\n", encoding="utf-8")
    steered: list = []
    entered, release = asyncio.Event(), asyncio.Event()

    async def turn(cfg, system, messages, telemetry, *, steer=None, **kwargs):
        if not entered.is_set():
            entered.set()
            await release.wait()
            steered.append(await steer())

    build = attach.build_user_message

    def refusing(text, *args, **kwargs):
        if "broken" in text:
            raise ValueError("no such attachment")
        return build(text, *args, **kwargs)

    monkeypatch.setattr(runtime, "run_turn_async", turn)
    monkeypatch.setattr(attach, "build_user_message", refusing)

    async def lines(on_line) -> None:
        await on_line("first")
        await asyncio.wait_for(entered.wait(), 10)
        job = _job(_handle(await subagents.task_async(tasks=["alpha"], agent_id="do", background=True, context=ctx)), ctx)
        workers.release.set()
        while job.running():
            await asyncio.sleep(0.01)
        await on_line("a broken line")
        release.set()

    run_repl(monkeypatch, cfg, lines)

    [message] = steered
    assert "result of alpha" in message["content"]


def test_a_steer_cancelled_while_its_line_is_built_leaves_a_due_result_untaken(workers, ctx, monkeypatch, tmp_path):
    from js import attach

    cfg = offline_config(tmp_path)
    cfg.prompts_dir.mkdir(parents=True, exist_ok=True)
    (cfg.prompts_dir / "01-prompt.md").write_text("sys\n", encoding="utf-8")
    entered, release = asyncio.Event(), asyncio.Event()
    building, built = threading.Event(), threading.Event()
    jobs: list = []
    taken: list = []

    async def turn(cfg, system, messages, telemetry, *, steer=None, **kwargs):
        if not entered.is_set():
            entered.set()
            await release.wait()
            taking = asyncio.ensure_future(steer())
            while not building.is_set():
                await asyncio.sleep(0.01)
            taking.cancel()
            await asyncio.gather(taking, return_exceptions=True)
            taken.append(jobs[0].delivered)
            built.set()

    build = attach.build_user_message

    def slow(text, *args, **kwargs):
        if "slow" in text:
            building.set()
            built.wait(10)
        return build(text, *args, **kwargs)

    monkeypatch.setattr(runtime, "run_turn_async", turn)
    monkeypatch.setattr(attach, "build_user_message", slow)

    async def lines(on_line) -> None:
        await on_line("first")
        await asyncio.wait_for(entered.wait(), 10)
        job = _job(_handle(await subagents.task_async(tasks=["alpha"], agent_id="do", background=True, context=ctx)), ctx)
        jobs.append(job)
        workers.release.set()
        while job.running():
            await asyncio.sleep(0.01)
        await on_line("a slow line")
        release.set()

    run_repl(monkeypatch, cfg, lines)

    # The cancelled steer took nothing: the result is still due.
    assert taken == [False]


def test_a_prompt_run_with_no_prompt_of_its_own_hands_back_what_its_exchanges_started(workers, monkeypatch, tmp_path):
    _prompt_agent(tmp_path, monkeypatch, {"1-user.md": "start it"})

    async def start(tool_context, **_kwargs):
        await subagents.task_async(tasks=["alpha"], agent_id="do", background=True, context=tool_context)
        threading.Timer(0.2, workers.release.set).start()

    sent = _prompt_turns(monkeypatch, start)
    assert js(monkeypatch, "-n") == 0
    [first, second] = sent
    assert first == "start it" and "result of alpha" in second


def test_cancel_takes_a_tasks_handle(workers, ctx, monkeypatch, tmp_path, capsys):
    cfg = offline_config(tmp_path)
    cfg.prompts_dir.mkdir(parents=True, exist_ok=True)
    (cfg.prompts_dir / "01-prompt.md").write_text("sys\n", encoding="utf-8")
    record_turns(monkeypatch)

    async def lines(enter) -> None:
        started = await subagents.task_async(tasks=["alpha"], agent_id="do", background=True, context=ctx)
        assert await asyncio.to_thread(workers.started.wait, 5)
        await enter(f"/cancel {_handle(started)}")
        assert await asyncio.to_thread(workers.cancelled.wait, 5)

    run_repl(monkeypatch, cfg, lines)
