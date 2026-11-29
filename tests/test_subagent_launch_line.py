"""A subagent's launch and end: one subagent_start and one subagent_end event
carrying the child's own model, effort, tools and session, drawn as one line
each in the REPL's scrollback and on -p's stderr."""

from __future__ import annotations

import asyncio
import io
from dataclasses import replace

import pytest

from js import agent_messages, console, logins, memory, output, runtime
from js.config import from_env
from js.logins import Login
from js.toolkit import ToolContext, subagents, task_jobs


class _Events:
    def __init__(self) -> None:
        self.seen: list[output.OutputEvent] = []

    def emit(self, event: output.OutputEvent) -> None:
        self.seen.append(event)

    def named(self, name: str) -> list[dict]:
        return [dict(event.fields) for event in self.seen if event.name == name]


def _agents(tmp_path, worker_yaml: str):
    root = tmp_path / "agents"
    for name, yaml in (("parent", "tools: []\n"), ("worker", worker_yaml)):
        (root / name).mkdir(parents=True)
        (root / name / "agent.yaml").write_text(yaml, encoding="utf-8")
        (root / name / "01-prompt.md").write_text("SYSTEM\n", encoding="utf-8")
    return root


@pytest.fixture
def parent_cfg(monkeypatch, tmp_path):
    for name in ("JS_MODEL", "JS_PROVIDER", "JS_BASE_URL", "JS_API_KEY", "JS_EFFORT"):
        monkeypatch.delenv(name, raising=False)
    logins.save_login(Login(provider_id="testes", sdk_provider_id="openai", provider_base_url="http://127.0.0.1:9",
                            provider_api_key="x"))
    monkeypatch.setenv("JS_MODEL", "testes/parent-model")

    def build(worker_yaml: str):
        root = _agents(tmp_path, worker_yaml)
        return replace(from_env(cwd=tmp_path, save_session=False), prompts_dir=root / "parent",
                       prompt_roots=(root,), session_file=tmp_path / "parent" / "session.jsonl", reasoning_effort="low")
    return build


@pytest.fixture
def child_turn(monkeypatch):
    seen: dict = {}

    async def turn(child_cfg, system, messages, telemetry, **kwargs):
        seen["cfg"] = child_cfg
        # Each child's cfg by the task it was given.
        seen[messages[-1]["content"]] = child_cfg
        kwargs["call_stats"].append({"prompt_tokens": 1200, "output_tokens": 34})
        messages.append({"role": "assistant", "content": "done"})

    async def no_init(*args, **kwargs):
        return None

    monkeypatch.setattr(runtime, "run_turn_async", turn)
    monkeypatch.setattr(agent_messages, "initialize", no_init)
    monkeypatch.setattr(memory, "persist_messages", lambda *a, **k: None)
    return seen


def _run(cfg, tmp_path, *, total=1, idx=1, labels=None, tasks=None, opener=None):
    """`total` worker subagents run through the task tool: its result, and
    the events of the subagent numbered `idx` (all of them when `idx` is
    None). `opener` stands in for the screen's windows."""
    events = _Events()
    context = ToolContext(cwd=tmp_path)
    context.config = cfg

    async def go():
        token = subagents.window_opener.set(opener)
        try:
            with output.using_sink(events):
                given = tasks or (["work"] if total == 1 else [f"work {n}" for n in range(1, total + 1)])
                return await subagents.task_async(tasks=given, agent_id="worker", context=context, labels=labels)
        finally:
            subagents.window_opener.reset(token)

    result = asyncio.run(go())
    if idx is not None:
        events.seen = [event for event in events.seen if dict(event.fields).get("index", idx) == idx]
    return result, events


def test_the_start_event_carries_the_childs_own_model_effort_and_tools(parent_cfg, child_turn, tmp_path):
    cfg = parent_cfg("model: testes/child-model\nreasoning: high\ntools:\n  - read:eager\n  - shell:eager\n")

    result, events = _run(cfg, tmp_path, idx=2, total=3)
    child_cfg = child_turn["work 2"]

    assert "2. done" in result
    (start,) = events.named("subagent_start")
    assert start["agent"] == "worker"
    assert (start["index"], start["total"]) == (2, 3)
    assert start["model"] == child_cfg.model == "child-model"
    assert start["provider"] == "testes"
    assert start["route"] == "testes/child-model"
    assert start["effort"] == "high"
    assert start["tools"] == 2
    assert start["session_file"] == str(child_cfg.session_file)
    assert start["session"] == child_cfg.session_file.parent.name
    assert child_cfg.session_file.parent.parent == tmp_path / "parent" / "agents"


def test_a_child_without_its_own_model_shows_the_parents(parent_cfg, child_turn, tmp_path):
    cfg = parent_cfg("tools: []\n")

    _result, events = _run(cfg, tmp_path)

    (start,) = events.named("subagent_start")
    assert start["route"] == "testes/parent-model"
    assert start["effort"] == "low"
    assert start["tools"] == 0


def test_the_end_event_says_ok_and_sums_the_childs_tokens(parent_cfg, child_turn, tmp_path):
    _result, events = _run(parent_cfg("tools: []\n"), tmp_path)

    (end,) = events.named("subagent_end")
    assert end["outcome"] == "ok"
    assert (end["prompt_tokens"], end["output_tokens"], end["calls"]) == (1200, 34, 1)
    assert end["elapsed_s"] >= 0


def test_a_child_turn_that_raises_ends_as_an_error(parent_cfg, monkeypatch, tmp_path):
    async def failing(*args, **kwargs):
        raise RuntimeError("boom")

    async def no_init(*args, **kwargs):
        return None

    monkeypatch.setattr(runtime, "run_turn_async", failing)
    monkeypatch.setattr(agent_messages, "initialize", no_init)
    monkeypatch.setattr(memory, "persist_messages", lambda *a, **k: None)

    result, events = _run(parent_cfg("tools: []\n"), tmp_path)

    assert result.startswith("ERROR")
    (end,) = events.named("subagent_end")
    assert end["outcome"] == "error"


@pytest.mark.parametrize(("handler", "kind"), [("task", "task"), ("named", "agent"), ("background", "background")])
def test_the_launch_kind_names_how_the_subagent_was_started(monkeypatch, handler, kind):
    from js.toolkit import task_jobs

    kinds = []

    async def probe(idx, total, item, context, parent_cfg, full_registry, agent_id, session_id, model=""):
        kinds.append(subagents._LAUNCH.get().kind)
        return "ok"

    monkeypatch.setattr(subagents, "_run_one_task_async", probe)
    monkeypatch.setattr(task_jobs, "_JOBS", {})
    context = ToolContext()
    context.config = from_env(save_session=False)

    async def go():
        if handler == "named":
            tool = subagents.named_agent_tool("worker")
            return await subagents.dispatch_fan_out_async(tool, {"tasks": ["t"]}, context)
        if handler == "background":
            text = await subagents.task_async(tasks=["t"], agent_id="worker", background=True, context=context)
            for _ in range(50):
                if kinds:
                    break
                await asyncio.sleep(0.01)
            return text
        return await subagents.task_async(tasks=["t"], agent_id="worker", context=context)

    asyncio.run(go())
    assert kinds == [kind]


def test_the_console_draws_one_line_for_each_naming_who_started_it_and_what_for(monkeypatch):
    err = io.StringIO()
    monkeypatch.setattr("sys.stderr", err)
    sink = console.ConsoleSink(None)
    launch = {"agent": "coder", "kind": "task", "label": "audit the read tool",
              "handle": "defaultagent-02/coder-01", "index": 1, "total": 2, "model": "m", "provider": "p",
              "route": "p/m", "effort": "high", "tools": 7, "session": "coder-01",
              "session_file": "/x/agents/defaultagent-02/agents/coder-01/session.jsonl", "window": 4}

    sink.emit(output.event("subagent_start", **launch))
    sink.emit(output.event("subagent_end", **launch, outcome="ok", elapsed_s=3.2,
                           prompt_tokens=10, output_tokens=5, calls=1))

    started, ended = err.getvalue().splitlines()
    for value in ("defaultagent-02/coder-01", "audit the read tool", "m", "high", "4"):
        assert value in started
    for value in ("defaultagent-02/coder-01", "audit the read tool"):
        assert value in ended


def test_each_subagent_carries_the_label_its_caller_gave(parent_cfg, child_turn, tmp_path):
    _result, events = _run(parent_cfg("tools: []\n"), tmp_path, total=3, idx=None,
                           labels=["read the parser", "", "check the tests"])

    labels = {start["index"]: start["label"] for start in events.named("subagent_start")}
    ends = {end["index"]: end["label"] for end in events.named("subagent_end")}
    # The one given none is labelled from its task.
    assert labels == ends == {1: "read the parser", 2: "work 2", 3: "check the tests"}


def test_a_label_stays_with_its_task_when_an_empty_task_is_dropped(parent_cfg, child_turn, tmp_path):
    _result, events = _run(parent_cfg("tools: []\n"), tmp_path, idx=None, tasks=["  ", "real work"],
                           labels=["for the empty one", "for the real one"])

    (start,) = events.named("subagent_start")
    assert start["label"] == "for the real one"


def test_a_task_label_is_its_first_line_cleaned_and_cut_at_a_word():
    long = "RESEARCH ONLY, change no files. Read the whole of the transcript and report"

    assert task_jobs.task_label("\n\n  Fix   the \x1b[31mparser\x1b[0m\nmore detail") == "Fix the parser"
    label = task_jobs.task_label(long)
    assert len(label) <= task_jobs.LABEL_COLUMNS
    assert long.startswith(label.rstrip("…"))
    assert label.endswith("…")
    assert not label.rstrip("…").endswith(" ")


def test_the_path_is_the_runs_path_naming_the_subagent_that_started_it(tmp_path):
    from js import session_store

    chat = tmp_path / "repl-2026-11-29-11-19"
    nested = chat / "agents" / "defaultagent-02" / "agents" / "coder-01" / "session.jsonl"

    assert session_store.run_path(nested) == "defaultagent-02/coder-01"
    assert session_store.run_path(chat / "agents" / "defaultagent-02" / "session.jsonl") == "defaultagent-02"
    assert session_store.run_path(chat / "session.jsonl") == chat.name


def test_a_saved_subagents_event_names_its_run(parent_cfg, child_turn, tmp_path):
    _result, events = _run(parent_cfg("tools: []\n"), tmp_path)

    (start,) = events.named("subagent_start")
    assert start["path"] == child_turn["cfg"].session_file.parent.name


def test_only_the_first_of_a_fan_out_with_no_window_free_says_why(parent_cfg, child_turn, tmp_path, monkeypatch):
    err = io.StringIO()
    monkeypatch.setattr("sys.stderr", err)

    cfg = parent_cfg("tools: []\n")
    _result, events = _run(cfg, tmp_path, total=3, idx=None, opener=lambda launch: None)
    for event in events.seen:
        console.ConsoleSink(None).emit(event)

    starts = events.named("subagent_start")
    assert [start["window"] for start in starts] == [0, 0, 0]
    assert sorted(start["no_window_reason"] for start in starts) == [False, False, True]
    reason = console.msgs.SUBAGENT_NO_WINDOW.words(max=console.Windows.limit()).strip()
    assert err.getvalue().count(reason) == 1

    # A second task call is a fan-out of its own and says it again.
    _result, again = _run(cfg, tmp_path, idx=None, opener=lambda launch: None)
    assert [start["no_window_reason"] for start in again.named("subagent_start")] == [True]
