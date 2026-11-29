"""The defaults that decide what a subagent is: which agent a task call runs,
which model and effort it runs on and why, and how many subagents one tree
of them may start."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from pathlib import Path

import pytest

from js import agent_messages, cli, logins, memory, output, paths, persona, runtime, settings
from js.config import from_env
from js.logins import Login
from js.toolkit import ToolContext, subagent_budget, subagents, task_jobs
from js.toolkit.registry import _agent_tools, build_default_registry

# --------------------------------------------------------------------------
# Fixtures: a layered parent Config on a logged-in test provider, and child
# turns that record what they ran with instead of calling a model.
# --------------------------------------------------------------------------


def _agents(root: Path, worker_yaml: str) -> Path:
    for name, yaml in (("parent", "tools: []\n"), ("worker", worker_yaml)):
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


def test_the_stock_subagent_agent_is_a_described_leaf_worker():
    # A call that names no agent runs `worker`: described for delegated work,
    # and without the tools that start subagents, so the stock tree is one level.
    name = settings.default_value("SUBAGENT_AGENT")
    spec = persona.load_agent_prompt_spec(name, (paths.defaults_dir() / "agents",))
    surface = build_default_registry().select(spec.tool_selectors)

    assert name == "worker"
    assert spec.description
    assert {"read", "shell", "patch"} <= {tool.name for tool in surface.tools}
    assert not any(subagents.is_fan_out_handler(tool.handler) for tool in surface.tools)


def test_the_task_tool_lists_the_agents_that_describe_themselves(tmp_path):
    for name, yaml in (("described", "description: Reviews a diff.\ntools: []\n"), ("plain", "tools: []\n")):
        (tmp_path / name).mkdir()
        (tmp_path / name / "agent.yaml").write_text(yaml, encoding="utf-8")
        (tmp_path / name / "01-prompt.md").write_text("PROMPT\n", encoding="utf-8")

    description = build_default_registry(tmp_path).resolve("task").description

    assert "`described`: Reviews a diff." in description
    assert "`plain`" not in description


def test_an_agent_description_that_is_not_text_fails_its_load(tmp_path):
    (tmp_path / "agent.yaml").write_text("description: [one, two]\ntools: []\n", encoding="utf-8")
    (tmp_path / "01-prompt.md").write_text("PROMPT\n", encoding="utf-8")

    with pytest.raises(ValueError, match="description"):
        persona.load_prompt_spec(tmp_path)


def test_list_agents_text_shows_a_description_and_json_stays_names(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    agent = tmp_path / ".js" / "etc" / "agents" / "reviewer"
    agent.mkdir(parents=True)
    (agent / "agent.yaml").write_text("description: Reviews a diff.\n", encoding="utf-8")
    (agent / "01-prompt.md").write_text("PROMPT\n", encoding="utf-8")

    assert cli.main(["--list-agents"]) == 0
    line = next(line for line in capsys.readouterr().out.splitlines() if line.startswith("reviewer"))
    assert line.split(None, 1) == ["reviewer", "Reviews a diff."]
    assert cli.main(["--list-agents", "--json"]) == 0
    assert "reviewer" in json.loads(capsys.readouterr().out)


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


def test_the_operators_set_effort_beats_agent_yaml_and_the_task_call_beats_both(parent_cfg, child_turns, tmp_path):
    cfg = parent_cfg("reasoning: high\ntools: []\n", layer_set={"EFFORT": "minimal"})

    _result, events = _run(cfg, tmp_path)
    (start,) = events.named("subagent_start")
    assert (start["effort"], start["effort_from"]) == ("minimal", "set")

    _result, events = _run(cfg, tmp_path, reasoning="max")
    (start,) = events.named("subagent_start")
    assert (start["effort"], start["effort_from"]) == ("max", "task")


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
    assert not list((tmp_path / "parent" / "agents").glob("worker-*"))


def test_agent_tools_offer_a_model_only_with_the_model_override_flag(tmp_path):
    _agents(tmp_path, "tools: []\n")

    def properties(flags):
        tool = next(tool for tool in _agent_tools(tmp_path, set(), flags) if tool.name == "worker")
        return set(tool.openai_spec()["function"]["parameters"]["properties"])

    assert {"model", "reasoning"} <= properties(("model_override",))
    assert not {"model", "reasoning"} & properties(())


# --------------------------------------------------------------------------
# How many: the tree budget, the per-subagent cap, the depth
# --------------------------------------------------------------------------


def _context(depth: int, *, tree_max: int = 12, children_max: int = 2, place=None) -> ToolContext:
    context = ToolContext()
    context.task_depth = depth
    context.subagent_tree_max = tree_max
    context.subagent_children_max = children_max
    context.subagent_place = place
    return context


def test_the_main_agents_call_is_never_refused_and_its_workers_count():
    tree, place, refused = subagent_budget.reserve(_context(0, tree_max=3), 5)

    assert (refused, place) == (None, None)
    assert (tree.started, tree.left()) == (5, 0)


def test_a_subagent_is_held_to_its_own_cap_and_its_trees():
    tree = subagent_budget.Tree(limit=6, started=3)
    first, second = (subagent_budget.Place(tree, depth=1) for _ in range(2))

    assert subagent_budget.reserve(_context(1, place=first), 3)[2] is not None  # over its own 2
    assert subagent_budget.reserve(_context(1, place=first), 2)[2] is None
    assert subagent_budget.reserve(_context(1, place=second), 2)[2] is not None  # the tree has 1 left
    assert subagent_budget.reserve(_context(1, place=second), 1)[2] is None
    assert (tree.started, first.started, second.started) == (6, 2, 1)
    assert subagent_budget.reserve(_context(1, tree_max=0, children_max=0,
                                            place=subagent_budget.Place(subagent_budget.Tree(0), 1)), 50)[2] is None


def test_a_tree_of_eager_workers_stops_at_the_tree_budget():
    # Five workers each try to start three helpers, then two, then one: no
    # worker starts more than SUBAGENT_CHILDREN_MAX, and the tree holds
    # SUBAGENT_TREE_MAX in all.
    helpers: list[int] = []

    async def worker(idx, total, item, context, *args, **kwargs):
        child = _context(context.task_depth + 1, place=subagent_budget.PLACE.get())
        child.subagent_assembly = context.subagent_assembly
        child.config = context.config
        if child.task_depth == 1:
            for width in (3, 2, 1):
                await subagents.task_async(tasks=["help"] * width, agent_id="worker", context=child)
            helpers.append(child.subagent_place.started)
        return "done"

    main = _context(0)
    main.config = type("Cfg", (), {"lock_subagent_model": False, "prompt_roots": None})()
    main.subagent_assembly = subagents.SubagentAssembly(worker=worker)
    asyncio.run(subagents.task_async(tasks=["job"] * 5, agent_id="worker", context=main))

    assert len(helpers) == 5
    assert max(helpers) <= 2
    assert 5 + sum(helpers) == 12


@pytest.mark.parametrize(("depth_max", "has_task"), [(1, False), (2, True)])
def test_a_subagent_at_the_deepest_level_has_no_tools_to_start_subagents(parent_cfg, child_turns, tmp_path,
                                                                         depth_max, has_task):
    cfg = parent_cfg("tools:\n  - task:eager\n  - read:eager\n")
    context = ToolContext(cwd=tmp_path)
    context.config = cfg
    context.task_max_depth = depth_max
    asyncio.run(subagents.task_async(tasks=["work"], agent_id="worker", context=context))

    (child,) = child_turns
    assert ("task" in child["tools"]) is has_task
    assert "read" in child["tools"]
    # Only a subagent that can start subagents is told its budget.
    assert ("SUBAGENT_CHILDREN_MAX" in child["system"]) is has_task
    assert child["system"].rstrip().endswith("WORKER PROMPT")
    assert child["task"] == "work"


def test_the_parent_hears_what_its_workers_started():
    tree = subagent_budget.Tree(limit=12, started=4)
    busy, idle = subagent_budget.Place(tree, depth=1), subagent_budget.Place(tree, depth=1)
    helper = subagent_budget.Place(tree, depth=2, parent=busy)
    busy.count(1)
    helper.count(1)  # a helper's own helper counts below the worker too

    assert task_jobs.fan_out_line({"t1.1": idle.below}, tree) == ""
    line = task_jobs.fan_out_line({"t1.1": busy.below, "t1.2": idle.below}, tree)
    assert "t1.1 2" in line and "t1.2" not in line
    assert "4 of 12" in line


def test_a_background_jobs_report_carries_what_its_workers_started():
    async def worker(idx, total, item, context, *args, **kwargs):
        child = _context(context.task_depth + 1, place=subagent_budget.PLACE.get())
        child.subagent_assembly = context.subagent_assembly
        child.config = context.config
        if child.task_depth == 1:
            await subagents.task_async(tasks=["help", "help"], agent_id="worker", context=child)
        return "done"

    main = _context(0)
    main.config = type("Cfg", (), {"lock_subagent_model": False, "prompt_roots": None})()
    main.subagent_assembly = subagents.SubagentAssembly(worker=worker)
    started = subagents.task(tasks=["job"], agent_id="worker", background=True, context=main)
    job = task_jobs.find(started.rsplit("HANDLE ", 1)[1].split()[0], main.task_owner)
    task_jobs.wait(job, 10)

    assert job.places[1].below == 2
    assert job.fan_out() and job.fan_out() in task_jobs.report(job, "wait")
