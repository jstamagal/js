from __future__ import annotations

import asyncio
import json
import re
from dataclasses import replace
from pathlib import Path

import ai
import pytest
from task_results import without_digest
from tool_loading import after_loading, callable_names

from js import context_window, history_record, model_metadata, runtime, snippets
from js.config import Config
from js.mcp_config import resolve as resolve_mcp
from js.memory import load_replay_messages
from js.model_client import ModelStreamResult, ModelToolCall
from js.toolkit import ToolContext, discovery, file_search, fs, task_jobs
from js.toolkit.bus_tools import BOARD_TOOLS
from js.toolkit.registry import build_default_registry
from js.toolkit.subagents import task, task_async


@pytest.fixture(autouse=True)
def offline_model_metadata(monkeypatch):
    monkeypatch.setattr(model_metadata, "accepts_image_input", lambda *a, **k: False)
    monkeypatch.setattr(context_window, "resolve_context_window", lambda *a, **k: 1_000_000)
    monkeypatch.setattr(model_metadata, "resolve_max_output", lambda *a, **k: 4096)


def _fake_stream_result(text: str = "ok"):
    return ModelStreamResult(
        text=text,
        tool_calls=[],
        reasoning="",
        usage=ai.types.usage.Usage(input_tokens=0, output_tokens=len(text)),
        finish_reason="stop",
        assistant_message=ai.assistant_message(text),
    )


def _fake_tool_result(name: str, args: str, call_id: str = "call_test"):
    tool_calls = [ModelToolCall(id=call_id, name=name, arguments=args)]
    return ModelStreamResult(
        text="",
        tool_calls=tool_calls,
        reasoning="",
        usage=ai.types.usage.Usage(input_tokens=0, output_tokens=len(args)),
        finish_reason="tool_calls",
        assistant_message=ai.assistant_message(""),
    )


def make_cfg(tmp_path: Path, agent: str, prompts: Path) -> Config:
    return Config(
        agent_id=agent,
        agent_dir=tmp_path / ".js" / "var" / "sessions" / agent,
        model="offline-test-model",
        provider_id=None,
        provider_base_url=None,
        provider_api_key=None,
        reasoning_effort=None,
        max_output_tokens=None,
        max_bash_output_bytes=65536,
        max_tool_result_bytes=65536,
        fetch_timeout_s=5,
        history_file=tmp_path / ".js" / "var" / "sessions" / agent / ".history",
        sessions_dir=tmp_path / ".js" / "var" / "sessions" / agent,
        session_file=tmp_path / ".js" / "var" / "sessions" / agent / "auto" / "session.jsonl",
        prompts_dir=prompts,
    )


def prompt_dir(tmp_path: Path, agent: str, manifest: str = "tools: []\n", body: str = "WORKER\n") -> Path:
    prompts = tmp_path / "prompts" / "subagents" / agent
    prompts.mkdir(parents=True)
    (prompts / "agent.yaml").write_text(manifest, encoding="utf-8")
    (prompts / "01-prompt.md").write_text(body, encoding="utf-8")
    return prompts


def patch_from_env(monkeypatch, tmp_path: Path, prompt_root: Path, **fields):
    """``fields`` replace fields of the Config a child builds."""
    def from_env_stub(*, save_session: bool = True, **_kwargs):
        agent = "defaultagent"
        prompts = prompt_root / agent
        cfg = replace(make_cfg(tmp_path, agent, prompts), **fields)
        cfg.session_file.parent.mkdir(parents=True, exist_ok=True)
        if save_session and not cfg.session_file.exists():
            cfg.session_file.write_text("", encoding="utf-8")
        return cfg

    import js.config as config

    # subagents looks up config.from_env when the task runs, so patching it on
    # js.config reaches the task tool.
    monkeypatch.setattr(config, "from_env", from_env_stub)


def test_subagent_prompt_roots_use_project_global_repo_precedence(monkeypatch, tmp_path):
    repo = tmp_path / "repo" / "prompts"
    glob = tmp_path / "home" / ".js" / "etc" / "agents"
    proj = tmp_path / "project" / ".js" / "etc" / "agents"
    for root, body, tool in (
        (repo, "REPO SYSTEM\n", "shell"),
        (glob, "GLOBAL SYSTEM\n", "skill"),
        (proj, "PROJECT SYSTEM\n", "jev"),
    ):
        worker = root / "subagents" / "worker"
        worker.mkdir(parents=True)
        (worker / "agent.yaml").write_text(f"tools:\n  - {tool}:lazy\n", encoding="utf-8")
        (worker / "01-prompt.md").write_text(body, encoding="utf-8")

    def from_env_stub(*, save_session: bool = True, **_kwargs):
        agent = "defaultagent"
        cfg = make_cfg(tmp_path, agent, repo / agent)
        cfg = replace(cfg, prompt_roots=(repo, glob, proj))
        cfg.session_file.parent.mkdir(parents=True, exist_ok=True)
        if save_session and not cfg.session_file.exists():
            cfg.session_file.write_text("", encoding="utf-8")
        return cfg

    import js.config as config

    monkeypatch.setattr(config, "from_env", from_env_stub)
    seen: dict[str, object] = {}

    def completion_stub(**kwargs):
        seen["system"] = kwargs["messages"][0].parts[0].text
        seen["tools"] = sorted(callable_names(kwargs))
        return _fake_stream_result("SHADOW_OK")

    monkeypatch.setattr(runtime.model_client, "stream_model_async", after_loading(completion_stub, "jev", expected_native={"jev"}))

    actual = task(["use the most specific prompt"], agent_id="worker", context=ToolContext(cwd=tmp_path))

    assert "SHADOW_OK" in actual
    assert "PROJECT SYSTEM" in str(seen["system"])
    assert "GLOBAL SYSTEM" not in str(seen["system"])
    assert "REPO SYSTEM" not in str(seen["system"])
    assert set(seen["tools"]) == {"jev", "tool_discovery", *BOARD_TOOLS}


def _words(text: str) -> set[str]:
    return set(re.findall(r"[\w/-]+", text))


@pytest.mark.parametrize("agent_id", ["", None])
def test_a_task_that_names_no_agent_is_refused_with_the_agents_it_may_name(monkeypatch, tmp_path, agent_id):
    prompts = prompt_dir(tmp_path, "helper", body="HELPER SYSTEM\n")
    prompt_dir(tmp_path, "do", body="DO SYSTEM\n")
    context = ToolContext(cwd=tmp_path)
    context.config = make_cfg(tmp_path, "parent", prompts.parent.parent / "parent")
    calls = []
    monkeypatch.setattr(runtime.model_client, "stream_model_async", lambda **kw: calls.append(kw))

    refused = task(["work"], **({} if agent_id is None else {"agent_id": agent_id}), context=context)

    assert refused.startswith("ERROR") and {"agent_id", "do", "helper"} <= _words(refused)
    assert calls == []


@pytest.mark.parametrize("outcome", ["success", "error", "cancel"])
def test_child_terminal_sessions_close_when_turn_exits(monkeypatch, tmp_path, outcome):
    from js.toolkit.terminal import close_terminal_sessions, terminal_session

    prompts = prompt_dir(tmp_path, "worker")
    cfg = make_cfg(tmp_path, "parent", prompts.parent.parent / "parent")
    parent = ToolContext(cwd=tmp_path)
    parent.config = cfg
    children = []
    processes = []

    async def turn(cfg, system, messages, telemetry, *, tool_context, **kwargs):
        children.append(tool_context)
        terminal_session(action="start", session="owned", command="sleep 300", wait_ms=0, context=tool_context)
        process = tool_context.terminal_sessions["owned"]
        processes.append(process)
        assert process.process.poll() is None
        if outcome == "error":
            raise ValueError("failed turn")
        if outcome == "cancel":
            raise asyncio.CancelledError()
        messages.append({"role": "assistant", "content": "done"})

    monkeypatch.setattr(runtime, "run_turn_async", turn)
    try:
        result = task(["work"], agent_id="worker", context=parent)
        assert {"success": "done", "error": "failed turn", "cancel": "ERROR"}[outcome] in result
        [job] = task_jobs.jobs(parent.task_owner)
        assert job.workers[0].state == {"success": "done", "error": "error", "cancel": "stopped"}[outcome]
        assert len(processes) == 1
        assert processes[0].process.poll() is not None
        assert processes[0].process.stdin.closed
        assert children[0].terminal_sessions == {}
        assert parent.terminal_sessions == {}
    finally:
        for child in children:
            close_terminal_sessions(child)


def test_child_turn_is_on_disk_before_it_ends(monkeypatch, tmp_path):

    prompts = prompt_dir(tmp_path, "worker")
    cfg = make_cfg(tmp_path, "parent", prompts.parent.parent / "parent")
    on_disk: list[list[str]] = []

    async def turn(cfg, system, messages, telemetry, *, checkpoint, **kwargs):
        messages.append({"role": "assistant", "content": "", "tool_calls": [{
            "id": "read-1", "type": "function", "function": {"name": "read", "arguments": "{}"}}]})
        messages.append({"role": "tool", "tool_call_id": "read-1", "name": "read", "content": "found"})
        checkpoint()
        # What a kill here would leave behind.
        on_disk.append([m["role"] for m in load_replay_messages(cfg.session_file)])
        messages.append({"role": "assistant", "content": "done"})

    monkeypatch.setattr(runtime, "run_turn_async", turn)
    context = ToolContext(cwd=tmp_path)
    context.config = cfg
    result = task(["work"], agent_id="worker", context=context)
    assert "done" in result
    assert on_disk == [["user", "assistant", "tool"]]


@pytest.mark.parametrize("parent_cap", [None, 777])
def test_child_expands_configured_persona_once_and_applies_token_cap(monkeypatch, tmp_path, parent_cap):
    prompts = prompt_dir(tmp_path, "worker", "tools: []\nmax_tokens: 123\n",
                         "VALUE={{CHILD_VALUE}}\nINJECT={{CHILD_INJECT}}\n")
    included = tmp_path / "included.txt"
    included.write_text("included {{CHILD_VALUE}}")
    rules = tmp_path / "AGENTS.md"
    rules.write_text("RULE={{CHILD_VALUE}}\n" + f"!{{file {included}}}\n")
    cfg = replace(make_cfg(tmp_path, "parent", prompts.parent.parent / "parent"),
                  agents_files=(rules,), max_output_tokens=parent_cap)
    context = ToolContext(cwd=tmp_path)
    context.config = cfg
    monkeypatch.setenv("CHILD_VALUE", "expanded")
    monkeypatch.setenv("CHILD_INJECT", "{{CHILD_VALUE}}")
    monkeypatch.setattr(context_window, "resolve_context_window", lambda *a, **k: 1_000_000)
    seen = []

    async def stream(**kwargs):
        seen.append(kwargs)
        return _fake_stream_result("ok")

    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream)
    assert "ok" in task(["work"], agent_id="worker", context=context)
    assert len(seen) == 1
    system = seen[0]["messages"][0].parts[0].text
    assert "VALUE=expanded" in system
    assert "RULE=expanded" in system
    assert "INJECT={{CHILD_VALUE}}" in system
    assert "included {{CHILD_VALUE}}" in system
    assert seen[0]["max_output_tokens"] == (123 if parent_cap is None else parent_cap)


def test_worker_system_prompt_ends_with_the_agent_own_prompt(monkeypatch, tmp_path):
    """The agent's prompt is the last word on its own delivery shape.

    An agent that declares "reply with one line: the path" is telling the truth
    about itself. Harness text appended after that prompt wins on recency and
    contradicts it, so the worker's system prompt must end where the agent's
    prompt ends.
    """
    delivery = "DELIVERY: reply with one line, the path only."
    prompts = prompt_dir(tmp_path, "worker", "tools: []\n", f"WORKER\n{delivery}\n")
    cfg = make_cfg(tmp_path, "parent", prompts.parent.parent / "parent")
    context = ToolContext(cwd=tmp_path)
    context.config = cfg
    seen = []

    async def stream(**kwargs):
        seen.append(kwargs)
        return _fake_stream_result("ok")

    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream)
    assert "ok" in task(["work"], agent_id="worker", context=context)

    system = seen[0]["messages"][0].parts[0].text
    assert system.rstrip().endswith(delivery)


@pytest.mark.parametrize(("reasoning", "expected"), [("", "high"), ("low", "low")])
def test_a_child_of_a_config_without_layers_runs_its_agent_yaml_reasoning(monkeypatch, tmp_path, reasoning, expected):
    prompts = prompt_dir(tmp_path, "worker", "reasoning: high\ntools: []\n")
    context = ToolContext(cwd=tmp_path)
    context.config = make_cfg(tmp_path, "parent", prompts.parent.parent / "parent")
    seen = []

    async def stream(**kwargs):
        seen.append(kwargs["reasoning_effort"])
        return _fake_stream_result("ok")

    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream)
    assert "ok" in task(["work"], agent_id="worker", context=context, reasoning=reasoning)

    assert seen == [expected]


@pytest.mark.parametrize("async_dispatch", [False, True])
@pytest.mark.parametrize("session_id", [None, "existing"])
def test_missing_agent_fails_without_worker_or_session_changes(monkeypatch, tmp_path, async_dispatch, session_id):

    cfg = make_cfg(tmp_path, "parent", tmp_path / "prompts" / "parent")
    context = ToolContext(cwd=tmp_path)
    context.config = cfg
    agent_dir = cfg.agent_dir.parent / "misspelled-worker"
    agent_dir.mkdir(parents=True)
    (agent_dir / "existing.jsonl").write_text("existing session\n")
    (agent_dir / "latest.json").write_text('{"session_file":"existing.jsonl"}')
    before = {p: p.read_bytes() for p in agent_dir.iterdir()}
    calls = []

    def stream_stub(**kwargs):
        calls.append(kwargs)
        return _fake_stream_result("SHOULD_NOT_RUN")

    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream_stub)
    kwargs = dict(tasks=["work"], agent_id="misspelled-worker", session_id=session_id, context=context)
    actual = asyncio.run(task_async(**kwargs)) if async_dispatch else task(**kwargs)

    assert actual.startswith("ERROR") and "misspelled-worker" in actual
    assert calls == []
    assert {p: p.read_bytes() for p in agent_dir.iterdir()} == before


@pytest.mark.parametrize("stale_context", [False, True])
def test_parent_dispatch_passes_effective_config_and_shared_instructions(monkeypatch, tmp_path, stale_context):
    import js.config as config

    prompts = prompt_dir(tmp_path, "worker", "tools: [jev:lazy]\n", "WORKER RULES\n")
    rules = tmp_path / "AGENTS.md"
    rules.write_text("SHARED RULES\n")
    cfg = replace(
        make_cfg(tmp_path, "parent", prompts.parent.parent / "parent"),
        agents_files=(rules,), prompt_roots=(prompts.parent.parent,),
        lock_subagent_model=True, prefer_inherit=True, max_read_bytes=12345,
    )
    context = ToolContext(cwd=tmp_path)
    if stale_context:
        context.config = replace(cfg, model="stale-context-model")
    env_calls = []

    def forbidden_env(**kwargs):
        env_calls.append(kwargs)
        raise AssertionError("task must not reload environment config")

    monkeypatch.setattr(config, "from_env", forbidden_env)
    real_run = runtime.run_turn_async
    children = []

    async def capture_child(child_cfg, system, messages, telemetry, **kwargs):
        children.append((child_cfg, system, kwargs["tool_registry"]))
        messages.append({"role": "assistant", "content": "CHILD_OK"})

    monkeypatch.setattr(runtime, "run_turn_async", capture_child)
    calls = 0

    def stream_stub(**kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            return _fake_tool_result("task", '{"tasks":["work"],"agent_id":"worker"}')
        return _fake_stream_result("PARENT_OK")

    monkeypatch.setattr(runtime.model_client, "stream_model_async", after_loading(stream_stub, "task"))
    asyncio.run(real_run(
        replace(cfg, model="effective-model", provider_id="openai",
                provider_base_url="https://offline.invalid/v1", provider_api_key="test-key"),
        "PARENT", [{"role": "user", "content": "delegate"}], runtime.Telemetry(),
        tool_context=context, tool_registry=build_default_registry().select(["task:lazy"]),
        reasoning_effort_override="low", max_output_override=321, suppress_output=True,
    ))

    assert env_calls == []
    assert len(children) == 1
    child, system, registry = children[0]
    for field in ("agents_files", "prompt_roots", "lock_subagent_model", "prefer_inherit", "max_read_bytes"):
        assert getattr(child, field) == getattr(cfg, field)
    assert child.model == "effective-model"
    assert child.provider_id == "openai"
    assert child.provider_base_url == "https://offline.invalid/v1"
    assert child.provider_api_key == "test-key"
    assert child.reasoning_effort == "low"
    assert child.max_output_tokens == 321
    assert "SHARED RULES" in system and "WORKER RULES" in system
    assert registry.resolve("jev") is not None
    assert child.agent_id == "subagents/worker"
    assert child.session_file != cfg.session_file
    assert cfg.model == "offline-test-model"


def test_task_rejects_non_string_task_items(tmp_path):
    actual = task([{"task": "old compatibility shape"}], agent_id="worker", context=ToolContext(cwd=tmp_path))

    assert actual.startswith("ERROR") and "tasks" in _words(actual)


def test_subagent_boolean_task_max_depth_falls_back_to_default(monkeypatch, tmp_path):
    prompts = prompt_dir(tmp_path, "worker", "tools: []\n", "WORKER\n")
    patch_from_env(monkeypatch, tmp_path, prompts.parent.parent)
    parent = ToolContext(cwd=tmp_path)
    parent.task_depth = 1
    parent.task_max_depth = True

    monkeypatch.setattr(runtime.model_client, "stream_model_async", lambda **kwargs: _fake_stream_result("BOOL_DEPTH_DONE"))

    actual = task(["work"], agent_id="worker", context=parent)

    assert "BOOL_DEPTH_DONE" in actual

def test_subagent_does_not_inherit_parent_read_set(monkeypatch, tmp_path):
    prompts = prompt_dir(tmp_path, "worker", "tools:\n  - write:lazy\n")
    patch_from_env(monkeypatch, tmp_path, prompts.parent.parent, file_require_read=True)
    target = tmp_path / "guard.txt"
    target.write_text("old\n", encoding="utf-8")
    parent = ToolContext(cwd=tmp_path, file_require_read=True)
    fs.fs_read("guard.txt", context=parent)
    tool_results: list[str] = []
    calls = 0

    def completion_stub(**kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            return _fake_tool_result("write", '{"file_path":"guard.txt","content":"new\\n","overwrite":true}')
        tool_results.append(kwargs["messages"][-1].parts[0].get_model_input())
        return _fake_stream_result("WRITE_TEST_DONE")

    monkeypatch.setattr(runtime.model_client, "stream_model_async", after_loading(completion_stub, "write"))

    actual = task(["try overwrite"], agent_id="worker", context=parent)

    assert "WRITE_TEST_DONE" in actual
    # Refused as it is to one that never read the file.
    unread = ToolContext(cwd=tmp_path, file_require_read=True)
    assert tool_results[0] == fs.write("guard.txt", "new\n", overwrite=True, context=unread)
    assert tool_results[0].startswith("ERROR") and str(target) in tool_results[0]
    assert target.read_text(encoding="utf-8") == "old\n"


def test_subagent_search_cache_is_fresh(monkeypatch, tmp_path):
    prompts = prompt_dir(tmp_path, "worker", "tools:\n  - fs_search:lazy\n")
    patch_from_env(monkeypatch, tmp_path, prompts.parent.parent)
    (tmp_path / "needle.txt").write_text("needle\n", encoding="utf-8")
    parent = ToolContext(cwd=tmp_path)
    first = file_search.fs_search("needle", path="needle.txt", context=parent)
    assert parent.search_cache
    parent.search_cache.update(dict.fromkeys(parent.search_cache, "THE PARENT'S"))
    tool_results: list[str] = []
    calls = 0

    def completion_stub(**kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            return _fake_tool_result("fs_search", '{"pattern":"needle","path":"needle.txt"}')
        tool_results.append(kwargs["messages"][-1].parts[0].get_model_input())
        return _fake_stream_result("STATE_TEST_DONE")

    monkeypatch.setattr(runtime.model_client, "stream_model_async", after_loading(completion_stub, "fs_search"))

    actual = task(["mutate child state"], agent_id="worker", context=parent)

    assert "STATE_TEST_DONE" in actual
    assert tool_results[0] == first


def test_task_return_clears_the_parent_search_cache(monkeypatch, tmp_path):
    prompts = prompt_dir(tmp_path, "worker", "tools: []\n")
    patch_from_env(monkeypatch, tmp_path, prompts.parent.parent)
    (tmp_path / "needle.txt").write_text("needle\n", encoding="utf-8")
    parent = ToolContext(cwd=tmp_path)
    file_search.fs_search("needle", path="needle.txt", context=parent)
    assert parent.search_cache

    monkeypatch.setattr(runtime.model_client, "stream_model_async", lambda **kwargs: _fake_stream_result("CACHE_TEST_DONE"))

    actual = task(["work"], agent_id="worker", context=parent)

    assert "CACHE_TEST_DONE" in actual
    assert parent.search_cache == {}


def test_agent_id_loads_real_persona_tools_and_creates_session(monkeypatch, tmp_path):
    prompts = prompt_dir(tmp_path, "workerx", "tools:\n  - jev:lazy\n", "WORKERX SYSTEM\n")
    patch_from_env(monkeypatch, tmp_path, prompts.parent.parent)
    seen: dict[str, object] = {}

    def completion_stub(**kwargs):
        seen["system"] = kwargs["messages"][0].parts[0].text
        seen["tools"] = sorted(callable_names(kwargs))
        return _fake_stream_result("AGENTX_DONE")

    monkeypatch.setattr(runtime.model_client, "stream_model_async", after_loading(completion_stub, "jev", expected_native={"jev"}))

    actual = task(["hello"], agent_id="workerx", session_id="child-session", context=ToolContext(cwd=tmp_path))

    # A subagent run is filed in its parent chat's agents/, by the name it was given.
    session_file = tmp_path / ".js" / "var" / "sessions" / "defaultagent" / "auto" / "agents" / "child-session" / "session.jsonl"
    assert "AGENTX_DONE" in actual
    assert set(seen["tools"]) == {"jev", "tool_discovery", *BOARD_TOOLS}
    assert "WORKERX SYSTEM" in str(seen["system"])
    assert session_file.exists()
    history = load_replay_messages(session_file)
    # The catalog search and the load, then the loaded tool's definition.
    assert [m["role"] for m in history] == ["user", "assistant", "tool", "assistant", "tool", "user", "assistant"]
    assert "jev" in discovery.told_definitions(history[5:6])
    assert history[1]["tool_calls"][0]["function"]["name"] == "tool_discovery"
    assert history[2]["tool_call_id"] == history[1]["tool_calls"][0]["id"]


def test_task_session_id_resumes_a_subagent_conversation(monkeypatch, tmp_path):
    prompts = prompt_dir(tmp_path, "worker", "tools:\n  - jev:lazy\n")
    patch_from_env(monkeypatch, tmp_path, prompts.parent.parent)
    seen_tools: list[list[str]] = []
    seen_message_counts: list[int] = []

    def completion_stub(**kwargs):
        seen_tools.append(sorted(callable_names(kwargs)))
        seen_message_counts.append(len(kwargs["messages"]))
        return _fake_stream_result(f"TURN_{len(seen_tools)}")

    monkeypatch.setattr(runtime.model_client, "stream_model_async", after_loading(completion_stub, "jev"))

    first = task(["first"], agent_id="worker", session_id="resume-me", context=ToolContext(cwd=tmp_path))
    second = task(["second"], agent_id="worker", session_id="resume-me", context=ToolContext(cwd=tmp_path))

    session_file = tmp_path / ".js" / "var" / "sessions" / "defaultagent" / "auto" / "agents" / "resume-me" / "session.jsonl"
    assert "TURN_1" in first
    assert "TURN_2" in second
    assert len(seen_tools) == 2
    assert all(set(names) == {"jev", "tool_discovery", *BOARD_TOOLS} for names in seen_tools)
    assert seen_message_counts[1] > seen_message_counts[0]
    history = load_replay_messages(session_file)
    # The load and the loaded tool's definition, then the resumed turn.
    assert [m["role"] for m in history] == ["user", "assistant", "tool", "user", "assistant", "user", "assistant"]
    # The first turn loads the child tool; resume retains it without reloading.
    assert sum(m.get("name") == "tool_discovery" and m["role"] == "tool" for m in history) == 1


def test_a_resumed_subagent_sends_the_prompt_and_tools_it_started_with(monkeypatch, tmp_path):
    """A resumed subagent's system prompt is rebuilt from its files: its ENV
    output, its place note and edits to its files would change the bytes the
    provider cached. It sends the prompt and tool list it started with, and
    an edit of its files is told in one message."""
    clock = tmp_path / "clock"
    clock.write_text("1", encoding="utf-8")
    prompts = prompt_dir(tmp_path, "worker", "tools:\n  - jev:eager\n",
                         body=f"WORKER\n\n```!sh\ncat {clock}\n```\n")
    patch_from_env(monkeypatch, tmp_path, prompts.parent.parent)
    sent: list[tuple[str, str]] = []

    def completion_stub(**kwargs):
        tools = json.dumps([tool.model_dump(mode="json") for tool in kwargs.get("tools") or ()], sort_keys=True)
        sent.append((kwargs["messages"][0].parts[0].text, tools))
        return _fake_stream_result(f"TURN_{len(sent)}")

    monkeypatch.setattr(runtime.model_client, "stream_model_async", completion_stub)
    task(["first"], agent_id="worker", session_id="resume-me", context=ToolContext(cwd=tmp_path))
    clock.write_text("2", encoding="utf-8")
    (prompts / "01-prompt.md").write_text("WORKER, EDITED\n", encoding="utf-8")
    second = task(["second"], agent_id="worker", session_id="resume-me", context=ToolContext(cwd=tmp_path))

    assert "TURN_2" in second
    assert "WORKER" in sent[0][0] and "1" in sent[0][0]
    assert sent[1] == sent[0]
    session_file = tmp_path / ".js" / "var" / "sessions" / "defaultagent" / "auto" / "agents" / "resume-me" / "session.jsonl"
    users = [m["content"] for m in load_replay_messages(session_file) if m["role"] == "user"]
    assert users == ["first", snippets.render("prompt-changed"), "second"]


def test_an_answer_the_output_cap_cut_short_comes_back_whole(monkeypatch, tmp_path):
    """Its caller has nothing but the result: the reply the cap cut and the
    ones that resumed it are one answer."""
    prompts = prompt_dir(tmp_path, "worker")
    patch_from_env(monkeypatch, tmp_path, prompts.parent.parent, max_output_tokens=1000,
                   settings={"OUTPUT_TOKENS_RETRY_MAX": 0})
    cut = {"finish_reason": "incomplete:max_output_tokens", "incomplete_reason": "max_output_tokens"}
    left = iter([replace(_fake_stream_result("1 2 3 "), **cut), replace(_fake_stream_result("4 5 6 "), **cut),
                 _fake_stream_result("7 8")])
    monkeypatch.setattr(runtime.model_client, "stream_model_async", lambda **kwargs: next(left))

    assert "1 2 3 4 5 6 7 8" in task(["count"], agent_id="worker", context=ToolContext(cwd=tmp_path))


def test_a_changed_prompt_is_told_once_though_the_run_it_was_for_is_stopped(monkeypatch, tmp_path):
    prompts = prompt_dir(tmp_path, "worker")
    patch_from_env(monkeypatch, tmp_path, prompts.parent.parent)
    sent: list[str] = []

    async def run(text: str, stop: bool = False) -> None:
        async def turn(cfg, system, messages, telemetry, **kwargs):
            if stop:
                raise asyncio.CancelledError
            sent.append("\n".join(str(m["content"]) for m in messages))
            messages.append({"role": "assistant", "content": f"did {text}"})

        monkeypatch.setattr(runtime, "run_turn_async", turn)
        await task_async(tasks=[text], agent_id="worker", session_id="resume-me", context=ToolContext(cwd=tmp_path))

    asyncio.run(run("first"))
    (prompts / "01-prompt.md").write_text("WORKER, EDITED\n", encoding="utf-8")
    asyncio.run(run("second", stop=True))
    asyncio.run(run("third"))
    asyncio.run(run("fourth"))

    told = snippets.render("prompt-changed")
    assert [text.count(told) for text in sent] == [0, 1, 1]
    [chat] = tmp_path.rglob("resume-me/session.jsonl")
    [note] = [message for message in load_replay_messages(chat) if message["content"] == told]
    assert history_record.author(note) == "js"


def test_task_workers_run_in_parallel_not_serially(monkeypatch, tmp_path):
    prompts = prompt_dir(tmp_path, "worker")
    patch_from_env(monkeypatch, tmp_path, prompts.parent.parent)

    # Each model call waits, on the shared loop, until all three are in flight:
    # gathered turns get there at once, serial ones never do and time out. A
    # wall-clock bound measured the machine's load as much as the overlap.
    in_flight = 0
    all_in = asyncio.Event()

    async def completion_stub(**kwargs):
        nonlocal in_flight
        in_flight += 1
        if in_flight == 3:
            all_in.set()
        try:
            await asyncio.wait_for(all_in.wait(), timeout=10)
        except TimeoutError:
            return _fake_stream_result("SERIAL")
        return _fake_stream_result(kwargs["messages"][-1].parts[0].text.upper())

    monkeypatch.setattr(runtime.model_client, "stream_model_async", completion_stub)

    actual = task(["alpha", "beta", "gamma"], agent_id="worker", context=ToolContext(cwd=tmp_path))

    assert re.findall("ALPHA|BETA|GAMMA", actual) == ["ALPHA", "BETA", "GAMMA"]


def test_one_failing_parallel_worker_does_not_sink_siblings(monkeypatch, tmp_path):
    prompts = prompt_dir(tmp_path, "worker")
    patch_from_env(monkeypatch, tmp_path, prompts.parent.parent)

    def completion_stub(**kwargs):
        prompt = kwargs["messages"][-1].parts[0].text
        if prompt == "fail":
            raise RuntimeError("boom")
        return _fake_stream_result(prompt.upper())

    monkeypatch.setattr(runtime.model_client, "stream_model_async", completion_stub)

    actual = task(["first", "fail", "last"], agent_id="worker", context=ToolContext(cwd=tmp_path))

    assert re.findall("FIRST|ERROR|boom|LAST", actual) == ["FIRST", "ERROR", "boom", "LAST"]


def test_subagent_of_a_no_mcp_run_has_no_mcp_server(monkeypatch, tmp_path):
    from js.cli_options import RunOptions, invocation

    prompts = prompt_dir(tmp_path, "worker", "tools:\n  - read\n  - mcp:lazy\n")
    settings = {"MCP_SERVERS": {"files": {"command": "never-started"}}}

    def from_env_stub(*, save_session: bool = True, **_kwargs):
        # --no-mcp: the run's own config carries no server.
        cfg = replace(make_cfg(tmp_path, "parent", prompts.parent.parent / "parent"), settings=settings, mcp=None)
        cfg.session_file.parent.mkdir(parents=True, exist_ok=True)
        if save_session and not cfg.session_file.exists():
            cfg.session_file.write_text("", encoding="utf-8")
        return cfg

    import js.config as config

    monkeypatch.setattr(config, "from_env", from_env_stub)
    seen: dict[str, object] = {}
    real_run_turn_async = runtime.run_turn_async

    async def run_turn_stub(cfg, *args, **kwargs):
        seen["mcp"] = cfg.mcp
        return await real_run_turn_async(cfg, *args, **kwargs)

    def completion_stub(**kwargs):
        seen["tools"] = [spec.name for spec in (kwargs.get("tools") or [])]
        return _fake_stream_result("NO_MCP_OK")

    monkeypatch.setattr(runtime, "run_turn_async", run_turn_stub)
    monkeypatch.setattr(runtime.model_client, "stream_model_async", completion_stub)
    with invocation(RunOptions(no_mcp=True)):
        actual = task(["check MCP"], agent_id="worker", context=ToolContext(cwd=tmp_path))

    assert "NO_MCP_OK" in actual
    assert seen["mcp"] is None
    assert set(seen["tools"]) == {"read", *BOARD_TOOLS}


def test_subagent_s_own_tool_list_keeps_a_parent_server_away(monkeypatch, tmp_path):
    prompts = prompt_dir(tmp_path, "worker", "tools:\n  - shell:ban\n  - parent-only:ban\n")
    settings = {"MCP_SERVERS": {"parent-only": {"command": "never-started", "load": "eager"}}}

    def from_env_stub(*, save_session: bool = True, **_kwargs):
        cfg = make_cfg(tmp_path, "parent", prompts.parent.parent / "parent")
        cfg = replace(cfg, settings=settings, mcp=resolve_mcp(settings))
        cfg.session_file.parent.mkdir(parents=True, exist_ok=True)
        if save_session and not cfg.session_file.exists():
            cfg.session_file.write_text("", encoding="utf-8")
        return cfg

    import js.config as config

    monkeypatch.setattr(config, "from_env", from_env_stub)
    seen: dict[str, object] = {}
    real_run_turn_async = runtime.run_turn_async

    async def run_turn_stub(cfg, *args, **kwargs):
        seen["mcp"] = cfg.mcp
        return await real_run_turn_async(cfg, *args, **kwargs)

    def completion_stub(**kwargs):
        seen["tools"] = [spec.name for spec in (kwargs.get("tools") or [])]
        return _fake_stream_result("MCP_POLICY_OK")

    monkeypatch.setattr(runtime, "run_turn_async", run_turn_stub)
    monkeypatch.setattr(runtime.model_client, "stream_model_async", completion_stub)
    actual = task(["check MCP"], agent_id="worker", context=ToolContext(cwd=tmp_path))

    assert "MCP_POLICY_OK" in actual
    # The server is configured, eager even, but the worker's list bans it:
    # nothing of it, and no tool_discovery for it, reaches the worker.
    assert [server.name for server in seen["mcp"].servers] == ["parent-only"]
    # The banned server offers it nothing; its board is all it has.
    assert set(seen["tools"]) == set(BOARD_TOOLS)


def test_subagent_does_not_inherit_parent_selected_tool_surface(monkeypatch, tmp_path):
    prompts = prompt_dir(tmp_path, "worker", "tools:\n  - jev:lazy\n")
    patch_from_env(monkeypatch, tmp_path, prompts.parent.parent)
    parent = ToolContext(cwd=tmp_path)
    parent.tool_registry = build_default_registry().select(["shell:lazy", "write:lazy"])
    seen: dict[str, list[str]] = {}

    def completion_stub(**kwargs):
        seen["tools"] = sorted(callable_names(kwargs))
        return _fake_stream_result("SURFACE_OK")

    monkeypatch.setattr(runtime.model_client, "stream_model_async", after_loading(completion_stub, "jev", expected_native={"jev"}))

    actual = task(["check tools"], agent_id="worker", context=parent)

    assert "SURFACE_OK" in actual
    assert set(seen["tools"]) == {"jev", "tool_discovery", *BOARD_TOOLS}


@pytest.mark.parametrize("body", ["X", "é", "😀"])
def test_subagent_final_is_capped_per_child_with_visible_marker(monkeypatch, tmp_path, body):
    prompts = prompt_dir(tmp_path, "worker", "tools:\n  - jev:lazy\n")
    patch_from_env(monkeypatch, tmp_path, prompts.parent.parent)
    parent = ToolContext(cwd=tmp_path, max_tool_result_bytes=64)

    def completion_stub(**kwargs):
        return _fake_stream_result(body * 500)

    monkeypatch.setattr(runtime.model_client, "stream_model_async", completion_stub)

    actual = task(["talk too much"], agent_id="worker", context=parent)

    # Single child: fair share == full budget (64 // 1), marker still fires.
    assert {"TOOL_RESULT_MAX", "64"} <= _words(actual)
    assert "X" * 65 not in actual
    assert len(actual.encode("utf-8")) <= 64
    assert "�" not in actual


def test_one_fat_sibling_does_not_starve_the_others(monkeypatch, tmp_path):
    # The adversary's repro: with a single per-child budget equal to the whole
    # aggregate budget, one fat child fills it and the aggregate re-clip slices
    # the short siblings away. Fair-share (budget//N) must keep them all visible.
    prompts = prompt_dir(tmp_path, "worker", "tools:\n  - jev:lazy\n")
    patch_from_env(monkeypatch, tmp_path, prompts.parent.parent)
    parent = ToolContext(cwd=tmp_path, max_tool_result_bytes=400)

    def completion_stub(**kwargs):
        prompt = kwargs["messages"][-1].parts[0].text
        if prompt == "fat":
            return _fake_stream_result("X" * 5000)
        return _fake_stream_result(prompt.upper())

    monkeypatch.setattr(runtime.model_client, "stream_model_async", completion_stub)

    actual = task(["fat", "keep-me-two", "keep-me-three"], agent_id="worker", context=parent)

    # Short siblings survive intact — the fat one is bounded to its 1/N slice.
    assert "KEEP-ME-TWO" in actual
    assert "KEEP-ME-THREE" in actual
    assert {"TOOL_RESULT_MAX", "133"} <= _words(actual)  # 400 // 3
    assert "X" * 200 not in actual


def test_one_task_returns_the_worker_text_verbatim(monkeypatch, tmp_path):
    """An agent whose contract is 'reply with exactly one line' has to survive
    the round trip: no header, no ordinal, nothing appended."""
    prompts = prompt_dir(tmp_path, "worker")
    patch_from_env(monkeypatch, tmp_path, prompts.parent.parent)
    monkeypatch.setattr(
        runtime.model_client, "stream_model_async",
        lambda **kwargs: _fake_stream_result("/tmp/out/summary.md"),
    )

    actual = task(["summarize it"], agent_id="worker", context=ToolContext(cwd=tmp_path))

    assert without_digest(actual) == "/tmp/out/summary.md"


def test_registered_setting_can_disable_child_reply_share(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from js import turn_settings

    prompts = prompt_dir(tmp_path, "worker", "tools:\n  - jev:lazy\n")
    patch_from_env(monkeypatch, tmp_path, prompts.parent.parent)
    parent = ToolContext(cwd=tmp_path, max_tool_result_bytes=64)
    turn_settings.install(parent, SimpleNamespace(**turn_settings.project({"SUBAGENT_RESULT_SHARE": False})))
    parent.max_tool_result_bytes = 64
    monkeypatch.setattr(runtime.model_client, "stream_model_async", lambda **kwargs: _fake_stream_result("X" * 500))
    assert without_digest(task(["reply"], agent_id="worker", context=parent)) == "X" * 500


def test_what_fails_in_a_child_is_recorded_in_its_own_chat(monkeypatch, tmp_path):

    prompts = prompt_dir(tmp_path, "worker")
    cfg = make_cfg(tmp_path, "parent", prompts.parent.parent / "parent")

    async def turn(cfg, system, messages, telemetry, **kwargs):
        telemetry.event("fatal_error", error="worker_probe")
        messages.append({"role": "assistant", "content": "done"})

    monkeypatch.setattr(runtime, "run_turn_async", turn)
    context = ToolContext(cwd=tmp_path)
    context.config = cfg
    result = task(["work"], agent_id="worker", context=context)

    assert "done" in result
    child, = (cfg.session_file.parent / "agents").rglob("session.jsonl")
    assert "worker_probe" in child.read_text()
    assert not cfg.session_file.exists() or "worker_probe" not in cfg.session_file.read_text()


def _layered_roots(tmp_path: Path) -> tuple[Path, Path]:
    """A stock-like root and a home-like root, each with agents in and out of subagents/."""
    stock, home = tmp_path / "stock", tmp_path / "home" / ".js" / "etc" / "agents"
    for root, names in ((stock, ("defaultagent", "slim", "util/cleanup", "util/commit", "media/h3-image",
                                 "subagents/do")),
                        (home, ("persona", "benchmarks/web-art", "subagents/mine"))):
        for name in names:
            directory = root / name
            directory.mkdir(parents=True)
            (directory / "agent.yaml").write_text("tools: []\n", encoding="utf-8")
            (directory / "01-prompt.md").write_text(f"{name.upper()} SYSTEM\n", encoding="utf-8")
    return stock, home


@pytest.mark.parametrize("agent_id", ["defaultagent", "slim", "util/cleanup", "util/commit", "media/h3-image",
                                      "persona", "benchmarks/web-art", "subagents/missing", "../defaultagent",
                                      "subagents/../defaultagent"])
@pytest.mark.parametrize("async_dispatch", [False, True])
def test_a_task_naming_an_agent_outside_subagents_is_refused(monkeypatch, tmp_path, agent_id, async_dispatch):

    stock, home = _layered_roots(tmp_path)
    context = ToolContext(cwd=tmp_path)
    context.config = replace(make_cfg(tmp_path, "parent", stock / "defaultagent"), prompt_roots=(stock, home))
    calls = []
    monkeypatch.setattr(runtime.model_client, "stream_model_async", lambda **kw: calls.append(kw))
    kwargs = dict(tasks=["work"], agent_id=agent_id, context=context)

    actual = asyncio.run(task_async(**kwargs)) if async_dispatch else task(**kwargs)

    assert actual.startswith("ERROR"), actual
    offered = _words(actual.replace(repr(agent_id), ""))
    assert offered & {"do", "mine", "defaultagent", "slim", "persona", "util/cleanup",
                      "util/commit", "media/h3-image", "benchmarks/web-art"} == {"do", "mine"}, actual
    assert calls == []
    assert not (context.config.session_file.parent / "agents").exists()


@pytest.mark.parametrize(("agent_id", "system"), [("do", "SUBAGENTS/DO"), ("subagents/do", "SUBAGENTS/DO"),
                                                  ("mine", "SUBAGENTS/MINE")])
def test_a_task_runs_an_agent_under_subagents_by_its_name_or_its_full_id(monkeypatch, tmp_path, agent_id, system):
    stock, home = _layered_roots(tmp_path)
    context = ToolContext(cwd=tmp_path)
    context.config = replace(make_cfg(tmp_path, "parent", stock / "defaultagent"), prompt_roots=(stock, home))
    seen = []

    async def stream(**kwargs):
        seen.append(kwargs["messages"][0].parts[0].text)
        return _fake_stream_result("ran")

    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream)

    assert without_digest(task(["work"], agent_id=agent_id, context=context)) == "ran"
    assert f"{system} SYSTEM" in seen[0]


def test_an_agent_that_does_not_load_starts_nothing_and_leaves_no_chat(tmp_path):
    prompts = prompt_dir(tmp_path, "worker", "tools: 3\n")
    context = ToolContext(cwd=tmp_path)
    context.config = cfg = make_cfg(tmp_path, "parent", prompts.parent.parent / "parent")

    result = task(["work", "more work"], agent_id="worker", context=context)

    assert result.count("ERROR") == 2 and "worker" in result
    assert not (cfg.session_file.parent / "agents").exists()
