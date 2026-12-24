"""The defaults that decide what a subagent is: which agent a task call runs,
which model and effort it runs on and why, and how many subagents one tree
of them may start."""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import replace
from pathlib import Path

import pytest
from task_loop import result_of

from js import agent_messages, cli, login_defaults, logins, memory, output, paths, persona, runtime
from js.config import from_env
from js.logins import Login
from js.toolkit import ToolContext, subagent_budget, subagents, task_jobs, task_tree
from js.toolkit.registry import build_default_registry

# --------------------------------------------------------------------------
# Fixtures: a layered parent Config on a logged-in test provider, and child
# turns that record what they ran with instead of calling a model.
# --------------------------------------------------------------------------


def _agents(root: Path, worker_yaml: str) -> Path:
    for name, yaml in (("parent", "tools: []\n"), ("subagents/worker", worker_yaml)):
        (root / name).mkdir(parents=True, exist_ok=True)
        (root / name / "agent.yaml").write_text(yaml, encoding="utf-8")
        (root / name / "01-prompt.md").write_text(f"{name.upper()} PROMPT\n", encoding="utf-8")
    return root


@pytest.fixture
def parent_cfg(monkeypatch, tmp_path):
    for name in ("JS_MODEL", "JS_PROVIDER", "JS_BASE_URL", "JS_API_KEY", "JS_EFFORT"):
        monkeypatch.delenv(name, raising=False)
    logins.save_login(Login(provider_id="testes", sdk_provider_id="openai", provider_base_url="http://127.0.0.1:9",
                            provider_api_key="x"))
    monkeypatch.setenv("JS_MODEL", "testes/parent-model")

    def build(worker_yaml: str = "tools: []\n", **changes):
        root = _agents(tmp_path / "agents", worker_yaml)
        cfg = replace(from_env(cwd=tmp_path, save_session=False), prompts_dir=root / "parent",
                      prompt_roots=(root,), session_file=tmp_path / "parent" / "session.jsonl",
                      reasoning_effort="low")
        return replace(cfg, **changes)
    return build


@pytest.fixture
def child_turns(monkeypatch):
    """Each child turn's Config, system prompt and tool names, in start order."""
    seen: list[dict] = []

    async def turn(child_cfg, system, messages, telemetry, **kwargs):
        registry = kwargs.get("tool_registry")
        seen.append({"cfg": child_cfg, "system": system, "task": messages[-1]["content"],
                     "tools": {tool.name for tool in getattr(registry, "tools", ())}})
        messages.append({"role": "assistant", "content": "done"})

    async def no_init(*args, **kwargs):
        return None

    monkeypatch.setattr(runtime, "run_turn_async", turn)
    monkeypatch.setattr(agent_messages, "initialize", no_init)
    monkeypatch.setattr(memory, "persist_messages", lambda *a, **k: None)
    return seen


class _Events:
    def __init__(self) -> None:
        self.seen: list[output.OutputEvent] = []

    def emit(self, event: output.OutputEvent) -> None:
        self.seen.append(event)

    def named(self, name: str) -> list[dict]:
        return [dict(event.fields) for event in self.seen if event.name == name]


def _run(cfg, tmp_path, tasks=("work",), *, depth: int = 0, **call):
    """The task tool's answer to ``tasks`` from a context at ``depth`` on
    ``cfg``, and the output events of the call."""
    events = _Events()
    context = ToolContext(cwd=tmp_path)
    context.config = cfg
    context.agent_id = "parent"
    context.task_depth = depth

    async def go():
        with output.using_sink(events):
            return await subagents.task_async(tasks=list(tasks), agent_id="worker", context=context, **call)

    return asyncio.run(go()), events


def _first_record(session_file: Path) -> dict:
    with Path(session_file).open(encoding="utf-8") as stream:
        return json.loads(stream.readline())


# --------------------------------------------------------------------------
# Which agent
# --------------------------------------------------------------------------


def test_every_stock_subagent_is_described_and_starts_only_leaves():
    # The task tool names no default agent: each call picks one of these by
    # its description. A stock subagent that starts subagents names them in
    # `subagents:`, and each of those starts none, so no stock tree grows
    # past two levels by its own lists.
    root = paths.stock_agents_dir()
    names = subagents.callable_names((root,))
    assert names

    def surface(name):
        spec = persona.load_agent_prompt_spec(f"subagents/{name}", (root,))
        return spec, build_default_registry().select(spec.tool_selectors, subagents=spec.subagents)

    for name in names:
        spec, tools = surface(name)
        assert spec.description, name
        if not any(subagents.is_fan_out_handler(tool.handler) for tool in tools.tools):
            continue
        assert spec.subagents, name
        for child in (c for c in names if subagents.may_start(c, spec.subagents)):
            assert not any(subagents.is_fan_out_handler(t.handler) for t in surface(child)[1].tools), (name, child)


def test_agent_id_is_required_by_the_task_schema():
    assert build_default_registry().resolve("task").openai_spec()["function"]["parameters"]["required"] == ["agent_id"]


def test_the_task_tool_lists_the_agents_under_subagents_and_their_descriptions(tmp_path):
    for name, yaml in (("subagents/diff-reader", "description: Reviews a diff.\ntools: []\n"),
                       ("subagents/bare-agent", "tools: []\n"), ("chat-agent", "description: Talks.\ntools: []\n")):
        (tmp_path / name).mkdir(parents=True)
        (tmp_path / name / "agent.yaml").write_text(yaml, encoding="utf-8")
        (tmp_path / name / "01-prompt.md").write_text("PROMPT\n", encoding="utf-8")

    description = build_default_registry(tmp_path).resolve("task").description

    assert "diff-reader" in description and "Reviews a diff." in description
    assert "bare-agent" in description
    assert "chat-agent" not in description and "Talks." not in description


def test_an_agent_description_that_is_not_text_fails_its_load(tmp_path):
    (tmp_path / "agent.yaml").write_text("description: [one, two]\ntools: []\n", encoding="utf-8")
    (tmp_path / "01-prompt.md").write_text("PROMPT\n", encoding="utf-8")

    with pytest.raises(ValueError, match="description"):
        persona.load_prompt_spec(tmp_path)


def test_list_agents_shows_a_description_in_text_and_json(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    agent = tmp_path / ".js" / "etc" / "agents" / "reviewer"
    agent.mkdir(parents=True)
    (agent / "agent.yaml").write_text("description: Reviews a diff.\n", encoding="utf-8")
    (agent / "01-prompt.md").write_text("PROMPT\n", encoding="utf-8")

    assert cli.main(["--list-agents"]) == 0
    listed = capsys.readouterr().out
    assert "reviewer" in listed and "Reviews a diff." in listed
    assert cli.main(["--list-agents", "--json"]) == 0
    entry = next(e for e in json.loads(capsys.readouterr().out)["agents"] if e["name"] == "reviewer")
    assert entry["description"] == "Reviews a diff."


def test_the_task_tool_lists_by_directory_not_by_kind(tmp_path):
    for name, kind in (("helper", "subagent"), ("subagents/persona", "chat"), ("subagents/inside", ""),
                       ("outside", "subagent")):
        (tmp_path / name).mkdir(parents=True)
        yaml = f"description: The {name} agent.\n" + (f"kind: {kind}\n" if kind else "") + "tools: []\n"
        (tmp_path / name / "agent.yaml").write_text(yaml, encoding="utf-8")
        (tmp_path / name / "01-prompt.md").write_text("PROMPT\n", encoding="utf-8")

    description = build_default_registry(tmp_path).resolve("task").description

    assert "The subagents/persona agent." in description and "The subagents/inside agent." in description
    assert "The helper agent." not in description and "The outside agent." not in description


# --------------------------------------------------------------------------
# Which model and effort, and the record of why
# --------------------------------------------------------------------------


@pytest.mark.parametrize(("task_model", "agent_model", "inherit", "expected"), [
    ("", "", False, ("parent-model", "parent")),
    ("", "agent-model", False, ("agent-model", "agent.yaml")),
    ("", "agent-model", True, ("parent-model", "parent")),
    ("task-model", "agent-model", False, ("task-model", "task")),
    ("task-model", "agent-model", True, ("task-model", "task")),
])
def test_a_subagent_model_is_the_task_calls_then_its_agents_then_its_parents(task_model, agent_model, inherit,
                                                                             expected):
    parent = type("Cfg", (), {"model": "parent-model", "prefer_inherit": inherit})()
    spec = persona.PromptSpec(system="", tool_selectors=(), model=agent_model)

    assert subagents.choose_model(parent, spec, task_model) == expected


def test_each_start_records_where_its_model_and_effort_came_from(parent_cfg, child_turns, tmp_path):
    cfg = parent_cfg("reasoning: high\ntools: []\n")

    _result, events = _run(cfg, tmp_path)

    child = child_turns[0]["cfg"]
    record = _first_record(child.session_file)
    assert (record["model"], record["provider"]) == ("parent-model", "testes")
    assert record["subagent"]["depth"] == 1
    assert record["subagent"]["model_from"] == "parent"
    assert (record["subagent"]["effort"], record["subagent"]["effort_from"]) == ("high", "agent.yaml")
    (start,) = events.named("subagent_start")
    assert (start["model_from"], start["effort_from"], start["depth"]) == ("parent", "agent.yaml", 1)


def test_a_subagent_without_its_own_runs_on_its_parents_model_and_effort_at_any_depth(parent_cfg, child_turns,
                                                                                       tmp_path):
    # The parent here is itself a subagent whose start chose `mid-model` at
    # xhigh: what its own subagents run on, though the jsrc says otherwise.
    cfg = parent_cfg(model="mid-model", reasoning_effort="xhigh", layer_jsrc={"EFFORT": "medium"})

    _result, events = _run(cfg, tmp_path, depth=1)

    (start,) = events.named("subagent_start")
    assert (start["model"], start["effort"]) == ("mid-model", "xhigh")
    assert (start["model_from"], start["effort_from"], start["depth"]) == ("parent", "parent", 2)


@pytest.mark.parametrize("layer", ["layer_env", "layer_flag", "layer_set"])
def test_agent_yaml_effort_beats_the_operators_and_the_task_call_beats_both(parent_cfg, child_turns, tmp_path,
                                                                            layer):
    cfg = parent_cfg("reasoning: high\ntools: []\n", **{layer: {"EFFORT": "minimal"}})

    _result, events = _run(cfg, tmp_path)
    (start,) = events.named("subagent_start")
    assert (start["effort"], start["effort_from"]) == ("high", "agent.yaml")
    # Every turn resolves its effort again from the layers; it stays agent.yaml's.
    assert login_defaults.for_turn(child_turns[0]["cfg"]).reasoning_effort == "high"

    _result, events = _run(cfg, tmp_path, reasoning="max")
    (start,) = events.named("subagent_start")
    assert (start["effort"], start["effort_from"]) == ("max", "task")


def test_the_operators_effort_beats_the_parents_when_agent_yaml_names_none(parent_cfg, child_turns, tmp_path):
    cfg = parent_cfg("tools: []\n", layer_set={"EFFORT": "minimal"})

    _result, events = _run(cfg, tmp_path)
    (start,) = events.named("subagent_start")
    assert (start["effort"], start["effort_from"]) == ("minimal", "set")


@pytest.mark.parametrize(("depth", "locked"), [(1, False), (0, True)])
def test_only_the_main_agent_unlocked_names_a_subagent_model(parent_cfg, child_turns, tmp_path, depth, locked):
    cfg = parent_cfg(lock_subagent_model=locked)

    result, _events = _run(cfg, tmp_path, depth=depth, model="testes/other-model")

    assert result.startswith("ERROR")
    assert child_turns == []


def test_a_model_that_does_not_route_starts_no_session(parent_cfg, child_turns, tmp_path, monkeypatch):
    # A known provider nobody logged in to, as `anthropic/...` was in a chat
    # whose subagents' chats were left empty.
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    result, _events = _run(parent_cfg(), tmp_path, model="anthropic/some-model")

    assert result.startswith("ERROR")
    assert child_turns == []
    assert not list((tmp_path / "parent" / "agents").glob("subagents__worker-*"))


# --------------------------------------------------------------------------
# How many: the tree budget, the depth
# --------------------------------------------------------------------------


def _context(depth: int, *, tree_max: int = 12, worker=None) -> ToolContext:
    context = ToolContext()
    context.task_depth = depth
    context.subagent_tree_max = tree_max
    context.task_worker = worker
    return context


def _open(context: ToolContext, n: int, tmp_path) -> task_jobs.TaskJob | str:
    """A job of ``n`` subagents opened from ``context`` in its tree, as a
    task call opens one; the refusal's text when the budget refuses it."""
    try:
        return task_jobs.open_job(context, [(i, "work") for i in range(1, n + 1)], agent_id="worker",
                                  background=False)
    except task_jobs.Refused as refused:
        return str(refused)


def test_the_main_agents_call_is_never_refused_and_its_workers_count(tmp_path):
    root = _open(_context(0, tree_max=3), 5, tmp_path)

    assert isinstance(root, task_jobs.TaskJob)
    first = root.workers[0]
    assert subagent_budget.held(first, 3) == (5, 3)
    assert subagent_budget.left(_context(1, worker=first)) == 0


def test_a_subagent_is_held_to_its_tree_only(tmp_path):
    root = _open(_context(0, tree_max=6), 3, tmp_path)
    first, second = root.workers[:2]

    # The tree has 3 left; however many a subagent started before, that is all.
    refused = _open(_context(1, worker=first), 4, tmp_path)
    assert isinstance(refused, str) and refused.startswith("ERROR")
    assert {"3", "6"} <= set(re.findall(r"\d+", refused))
    assert isinstance(_open(_context(1, worker=first), 3, tmp_path), task_jobs.TaskJob)
    assert isinstance(_open(_context(1, worker=second), 1, tmp_path), str)  # the tree is full
    # The tree's own nodes are what it counts.
    assert (len(root.nodes()), len(first.descendants()), len(second.descendants())) == (6, 3, 0)
    uncapped = _open(_context(0, tree_max=0), 1, tmp_path)
    assert isinstance(_open(_context(1, tree_max=0, worker=uncapped.workers[0]), 50, tmp_path),
                      task_jobs.TaskJob)


def test_a_tree_of_eager_workers_stops_at_the_tree_budget(tmp_path):
    # Five workers each try to start three helpers, then two, then one: the
    # tree holds SUBAGENT_TREE_MAX in all.
    helpers: list[int] = []
    roots: list[task_jobs.TaskJob] = []

    async def worker(idx, total, item, context, *args, **kwargs):
        child = _context(context.task_depth + 1, worker=task_jobs.CURRENT_WORKER.get())
        child.subagent_worker = context.subagent_worker
        child.config = context.config
        if child.task_depth == 1:
            roots.append(child.task_worker.job.root())
            for width in (3, 2, 1):
                await subagents.task_async(tasks=["help"] * width, agent_id="worker", context=child)
            helpers.append(len(child.task_worker.descendants()))
        return "done"

    main = _context(0)
    agents = _agents(tmp_path / "agents", "tools: []\n")
    main.config = type("Cfg", (), {"lock_subagent_model": False, "prompt_roots": (agents,)})()
    main.subagent_worker = worker
    asyncio.run(subagents.task_async(tasks=["job"] * 5, agent_id="worker", context=main))

    assert len(helpers) == 5
    assert 5 + sum(helpers) == 12
    assert len(roots[0].nodes()) == 12


@pytest.mark.parametrize(("depth_max", "has_task"), [(1, False), (2, True)])
def test_a_subagent_at_the_deepest_level_has_no_tools_to_start_subagents(parent_cfg, child_turns, tmp_path,
                                                                         depth_max, has_task):
    cfg = parent_cfg("tools:\n  - task:eager\n  - read:eager\n")
    context = ToolContext(cwd=tmp_path)
    context.config = cfg
    context.task_max_depth = depth_max
    context.subagent_tree_max = 5743
    asyncio.run(subagents.task_async(tasks=["work"], agent_id="worker", context=context))

    (child,) = child_turns
    assert ("task" in child["tools"]) is has_task
    assert "read" in child["tools"]
    # Only a subagent that can start subagents is told its budget.
    assert ("5743" in child["system"]) is has_task
    assert "WORKER PROMPT" in child["system"]
    assert child["task"] == "work"


def test_the_parent_hears_what_its_workers_started(tmp_path):
    root = _open(_context(0, tree_max=12), 3, tmp_path)
    busy, other, idle = root.workers
    before = task_tree.summary_line(root)
    helper = _open(_context(1, worker=busy), 1, tmp_path).workers[0]
    _open(_context(2, worker=helper), 1, tmp_path)  # a helper's own helper counts below the worker too
    _open(_context(1, worker=other), 1, tmp_path)

    line = task_tree.summary_line(root)
    # How full the tree is.
    held = task_tree.tree_held_line(root)
    assert held in line and {"6", "12"} <= set(re.findall(r"\d+", held))
    # Each one that started some, and how many: 2 and 1, 3 in all.
    assert line.count(busy.handle) > before.count(busy.handle)
    assert line.count(other.handle) > before.count(other.handle)
    assert line.count(idle.handle) == before.count(idle.handle)
    for worker in root.nodes():
        line = line.replace(worker.handle, "")
    assert {"1", "2", "3"} <= set(re.findall(r"\d+", line))


def test_a_background_jobs_report_carries_what_its_workers_started(loop_sup, tmp_path):
    async def worker(idx, total, item, context, *args, **kwargs):
        child = _context(context.task_depth + 1, worker=task_jobs.CURRENT_WORKER.get())
        child.subagent_worker = context.subagent_worker
        child.config = context.config
        if child.task_depth == 1:
            await subagents.task_async(tasks=["help", "help"], agent_id="worker", context=child)
        return "done"

    main = _context(0)
    agents = _agents(tmp_path / "agents", "tools: []\n")
    main.config = type("Cfg", (), {"lock_subagent_model": False, "prompt_roots": (agents,)})()
    main.subagent_worker = worker
    started = subagents.task(tasks=["job"], agent_id="worker", background=True, context=main)
    [job] = task_jobs.jobs(main.task_owner)
    assert job.id in started
    result_of(job)

    assert len(job.workers[0].descendants()) == 2
    assert task_tree.summary_line(job) in task_jobs.report(job, "wait")
