"""Manual compaction in the REPL summarizes the chat in the focused window."""

import asyncio
import json

import pytest
from repl_driver import run_async
from test_subagent_windows import _until, _worker

from js import compaction_summary, memory, runtime, supervisor
from js.config import from_env
from js.toolkit import task_jobs


def _setup(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("JS_MODEL", "main-model")
    monkeypatch.setenv("JS_COMPACTION_MIN_SAVINGS_TOKENS", "1")
    monkeypatch.setenv("JS_COMPACTION_KEEP_RECENT_TOKENS", "1")
    monkeypatch.setattr(task_jobs, "_JOBS", {})
    _worker(tmp_path)
    agent = tmp_path / ".js/etc/agents/subagents/worker/agent.yaml"
    agent.write_text("tools: []\nmodel: worker-model\nreasoning: high\n", encoding="utf-8")
    return from_env(save_session=True)


def _contents(path):
    return [m.get("content") for m in memory.load_replay_messages(path)]


@pytest.mark.parametrize(("command", "summary_model", "focus", "forced"), [
    ("/compact keep the decision", "worker-model", "keep the decision", False),
    ("/compact -m summarizer keep the API", "summarizer", "keep the API", False),
    ("/summarize --model summarizer up to here", "summarizer", "", True),
])
def test_idle_worker_compacts_and_resumes_while_main_is_busy(monkeypatch, tmp_path, command, summary_model, focus, forced):
    cfg = _setup(monkeypatch, tmp_path)
    main_old, worker_old, disk_only = ((word * 100).strip() for word in ("main history ", "worker history ", "saved later "))
    release_main, release_summary = asyncio.Event(), asyncio.Event()
    calls, resumed = [], []

    async def turn(active, system, messages, telemetry, **kwargs):
        if messages[-1]["content"] == main_old:
            await release_main.wait()
        if messages[-1]["content"] == "next worker turn":
            resumed.append((active.model, [m["content"] for m in messages]))
        messages.append({"role": "assistant", "content": "answer"})

    async def summarize(active, model, messages, focus, guidance, *, history, **kwargs):
        calls.append((active, model, focus, [m["content"] for m in messages]))
        if active.agent_id == "subagents/worker":
            await release_summary.wait()
        return "short summary"

    async def script(on_line):
        sup = supervisor.get_current()
        windows = screen_parts["windows"]
        await on_line("/alias summarize /compact $*")
        await on_line(main_old)
        await _until(sup.turn_active)
        await on_line("/window new agent subagents/worker")
        worker = windows.view().owner
        await on_line(worker_old)
        await _until(lambda: worker.ended_here())
        path = worker.context.config.session_file
        # Simulate another continuation resetting the saved chat while this window was idle.
        memory.append_mark(path, "session_reset")
        memory.append_message(path, {"role": "user", "content": disk_only})
        memory.append_message(path, {"role": "assistant", "content": "saved tail"})
        before = cfg.session_file.read_bytes()
        await on_line("/set COMPACTION_EXTERNAL_MODEL main-summarizer")
        try:
            # A line sent right behind /compact queues until the mark is saved.
            await on_line(command)
            await on_line("next worker turn")
            await _until(lambda: bool(calls))
            assert sup.turn_active()
            [(active, model, sent_focus, prefix)] = calls
            assert active is worker.context.config
            assert active.model == "worker-model" and active.reasoning_effort == "high"
            assert (model, sent_focus, prefix) == (summary_model, focus, [disk_only])
            assert not resumed
            await on_line("/compact up to here")  # an in-progress compaction also owns the window
            release_summary.set()
            await _until(lambda: bool(resumed) and worker.ended_here())
            summary = memory.compaction_summary_message("short summary")["content"]
            assert resumed == [("worker-model", [summary, "saved tail", "next worker turn"])]
            assert _contents(path) == [summary, "saved tail", "next worker turn", "answer"]
            journal = path.read_bytes()
            markers = (json.loads(line).get("marker", "") for line in journal.splitlines())
            [mark] = [json.loads(marker.removeprefix("compaction:")) for marker in markers
                      if marker.startswith("compaction:")]
            assert mark["forced"] is forced
            assert worker_old.encode() in journal
            assert cfg.session_file.read_bytes() == before

            windows.switch(1)
            await on_line("/compact up to here")
            assert len(calls) == 1  # window 1 still refuses while the main turn runs
            release_main.set()
            await _until(lambda: not sup.turn_active())
            await on_line("/compact up to here")
            assert calls[1][0].session_file == cfg.session_file
            assert calls[1][0].model == "main-model"
            assert calls[1][1:] == ("main-summarizer", "", [main_old])
            assert _contents(cfg.session_file) == [summary, "answer"]
            assert path.read_bytes() == journal
        finally:
            release_main.set()
            release_summary.set()

    screen_parts = {}
    monkeypatch.setattr(runtime, "run_turn_async", turn)
    monkeypatch.setattr(compaction_summary, "summarize", summarize)
    run_async(monkeypatch, cfg, script, screen_parts=screen_parts)


def test_busy_worker_refuses_compaction_even_though_main_is_idle(monkeypatch, tmp_path):
    cfg = _setup(monkeypatch, tmp_path)
    release = asyncio.Event()
    calls = []

    async def turn(active, system, messages, telemetry, **kwargs):
        if active.agent_id == "subagents/worker" and messages[-1]["content"] == "busy worker turn":
            await release.wait()
        messages.append({"role": "assistant", "content": "answer"})

    async def summarize(*args, **kwargs):
        calls.append(args)
        return "short summary"

    async def script(on_line):
        sup = supervisor.get_current()
        await on_line("main history " * 100)
        await _until(lambda: not sup.turn_active() and _contents(cfg.session_file)[-1:] == ["answer"])
        await on_line("/window new agent subagents/worker")
        worker = screen_parts["windows"].view().owner
        main_before = cfg.session_file.read_bytes()
        await on_line("/compact up to here")  # no saved worker chat yet
        assert calls == [] and cfg.session_file.read_bytes() == main_before
        await on_line("worker history " * 100)
        await _until(lambda: worker.ended_here())
        path = worker.context.config.session_file
        worker_before = path.read_bytes()
        try:
            await on_line("busy worker turn")
            assert not sup.turn_active() and worker.busy()
            await on_line("/compact up to here")
            assert calls == []
            assert cfg.session_file.read_bytes() == main_before
            assert path.read_bytes() == worker_before
        finally:
            release.set()
        await _until(lambda: worker.ended_here())

    screen_parts = {}
    monkeypatch.setattr(runtime, "run_turn_async", turn)
    monkeypatch.setattr(compaction_summary, "summarize", summarize)
    run_async(monkeypatch, cfg, script, screen_parts=screen_parts)
