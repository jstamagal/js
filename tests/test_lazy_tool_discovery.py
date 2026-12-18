from __future__ import annotations

import asyncio
import json
from pathlib import Path

import ai
import ai.types.messages
import ai.types.usage
from tool_loading import callable_names
from turn_driver import one_turn, run

from js import context_budget, runtime, skills as skills_mod
from js.config import Config
from js.mcp.host import MCPHost
from js.mcp_config import MCPConfiguration, MCPServer
from js.model_client import ModelStreamResult, ModelToolCall
from js.toolkit import ToolContext, discovery
from js.toolkit.registry import build_default_registry


def _without_builtin_skills(monkeypatch, tmp_path):
    """Leave only the test's own skills in the catalog."""
    monkeypatch.setattr(skills_mod, "BUILTIN_SKILLS_DIR", tmp_path / "no-builtin-skills")


def _skill_file(root, name):
    path = root / name / "SKILL.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path

def _names(surface) -> list[str]:
    return [tool.name for tool in surface.tools]


def _spec_names(specs: list[dict]) -> list[str]:
    return [spec["function"]["name"] for spec in specs]


def _result(*calls: tuple[str, str, str], text: str = "") -> ModelStreamResult:
    tool_calls = [ModelToolCall(id=call_id, name=name, arguments=args) for call_id, name, args in calls]
    parts: list = [
        ai.types.messages.ToolCallPart(tool_call_id=call.id, tool_name=call.name, tool_args=call.arguments)
        for call in tool_calls
    ]
    if text or not parts:
        parts.append(ai.types.messages.TextPart(text=text))
    return ModelStreamResult(
        text=text,
        tool_calls=tool_calls,
        reasoning="",
        usage=ai.types.usage.Usage(input_tokens=100, output_tokens=1),
        finish_reason="tool_calls" if tool_calls else "stop",
        assistant_message=ai.messages.Message(role="assistant", parts=parts),
    )


def _cfg(tmp_path: Path, settings: dict | None = None) -> Config:
    return Config(
        agent_id="lazy-test",
        agent_dir=tmp_path / ".js" / "var" / "sessions" / "lazy-test",
        model="offline-test",
        provider_id=None,
        provider_base_url=None,
        provider_api_key=None,
        reasoning_effort=None,
        max_output_tokens=None,
        max_bash_output_bytes=65536,
        max_tool_result_bytes=65536,
        fetch_timeout_s=5,
        debug_log=None,
        trace=False,
        history_file=tmp_path / ".history",
        sessions_dir=tmp_path / ".js" / "var" / "sessions" / "lazy-test",
        session_file=tmp_path / ".js" / "var" / "sessions" / "lazy-test" / "session.jsonl",
        prompts_dir=tmp_path / "prompts",
        settings=settings or {},
    )


def test_catalog_search_is_stable_and_respects_selected_policy(tmp_path, monkeypatch):
    allowed = build_default_registry().select(["browser_probe:lazy", "terminal_session:lazy", "read:lazy"])
    surface = allowed.lazy_surface(tmp_path)

    assert "tool_discovery" in _names(surface)
    results = json.loads(surface.discover(kind="native"))["results"]
    ids = [item["id"] for item in results]
    assert ids == sorted(ids)
    assert {"native:browser_probe", "native:terminal_session"} <= set(ids)
    assert {item["name"] for item in results} | (set(_names(surface)) - {"tool_discovery"}) == set(allowed.by_name)
    assert all(item["loadable"] for item in results)
    assert json.loads(surface.discover(source="browser"))["results"][0]["name"] == "browser_probe"
    assert json.loads(surface.discover(query="terminal session"))["results"][0]["source"] == "terminal"
    assert surface.discover(load="native:wiki_search").startswith("ERROR: no allowed catalog entry")

    turn = run(tmp_path, monkeypatch, allowed, [[("probe", "browser_probe", "{}")]])
    rejected = turn.results()["probe"]
    assert "native:browser_probe" in rejected
    assert "<retry>" not in rejected


def test_an_agent_directory_is_no_catalog_entry(tmp_path):
    for name in ("tool_discovery", "helper_agent"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "10-system.md").write_text("Help with the request.\n", encoding="utf-8")

    registry = build_default_registry(prompts_root=tmp_path)

    assert registry.resolve("tool_discovery") is None and registry.resolve("helper_agent") is None
    surface = registry.select(["*:lazy"]).lazy_surface(tmp_path)
    assert _spec_names(surface.openai_specs()).count("tool_discovery") == 1
    assert "native:helper_agent" not in [item["id"] for item in json.loads(surface.discover(kind="native"))["results"]]


def test_discovery_name_cannot_be_taken_by_an_alias(tmp_path):
    allowed = build_default_registry().select(["read:lazy", "browser_probe:lazy"])
    surface = allowed.aliased({"read": "tool_discovery"}).lazy_surface(tmp_path)

    assert _spec_names(surface.openai_specs()) == _spec_names(allowed.lazy_surface(tmp_path).openai_specs())
    assert surface.resolve("tool_discovery").name == "tool_discovery"
    assert surface.dispatch_registry().resolve("tool_discovery").name == "tool_discovery"


def test_loading_native_tool_changes_only_current_surface(tmp_path):
    allowed = build_default_registry().select(["browser_probe:lazy", "read:lazy"])
    first = allowed.lazy_surface(tmp_path)

    assert "browser_probe" not in _spec_names(first.openai_specs())
    assert json.loads(first.discover(load="native:browser_probe"))["loaded"] == ["browser_probe"]
    assert "browser_probe" in _spec_names(first.openai_specs())
    assert first.resolve("browser_probe") is not None

    later_turn = allowed.lazy_surface(tmp_path)
    assert "browser_probe" not in _spec_names(later_turn.openai_specs())
    assert later_turn.resolve("browser_probe") is None


def test_skill_load_returns_instructions_and_activates_allowed_requirements(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    _without_builtin_skills(monkeypatch, tmp_path)
    skills = tmp_path / ".js" / "lib" / "skills"
    skills.mkdir(parents=True)
    _skill_file(skills, "inspect").write_text(
        "---\ndescription: Inspect a rendered page\ntools:\n  - browser_probe\n---\n"
        "Open the page and report visual defects.\n",
        encoding="utf-8",
    )
    allowed = build_default_registry().select(["skill:lazy", "browser_probe:lazy"])
    surface = allowed.lazy_surface(tmp_path)

    skills_found = json.loads(surface.discover(kind="skill"))["results"]
    assert [item["id"] for item in skills_found] == ["skill:inspect"]
    assert skills_found[0]["loadable"] is True
    loaded = surface.discover(load="skill:inspect")
    assert loaded.startswith('<skill_content name="inspect">\n')
    assert "Open the page and report visual defects." in loaded
    assert "browser_probe" in loaded
    assert surface.resolve("browser_probe") is not None

    forbidden = build_default_registry().select(["skill:lazy"]).lazy_surface(tmp_path)
    denied = forbidden.discover(load="skill:inspect")
    assert "\nOpen the page and report visual defects.\n" in denied
    assert "policy-denied: browser_probe" in denied
    assert forbidden.resolve("browser_probe") is None


def test_turn_and_skill_tool_use_supplied_catalog(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    instructions = "Inspect the assembly's own files.\n"
    _skill_file(tmp_path / "assembly-skills", "inspect").write_text(
        "---\ndescription: Inspect assembly files\ntools: [read]\n---\n" + instructions,
    )
    catalog = skills_mod.SkillCatalog.discover(
        project, builtin_dir=tmp_path / "builtin-skills",
        global_dir=tmp_path / "assembly-skills",
    )
    registry = build_default_registry().select(["skill:eager", "read:lazy"])
    context = ToolContext(cwd=project)
    calls = []

    def stream(**kwargs):
        assert context.skill_catalog is catalog
        found = json.loads(context.tool_registry.discover(kind="skill"))["results"]
        assert [item["id"] for item in found] == ["skill:inspect"]
        calls.append(kwargs)
        if len(calls) == 1:
            return _result(("load-skill", "skill", json.dumps({"name": "inspect"})))
        assert "read" in callable_names(kwargs)
        return _result(text="done")

    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream)
    messages = [{"role": "user", "content": "Inspect the assembly"}]
    one_turn(
        _cfg(tmp_path), "system", messages, runtime.Telemetry(None),
        tool_registry=registry, tool_context=context, skill_catalog=catalog,
        suppress_output=True,
    )
    [content] = [m["content"] for m in messages if m["role"] == "tool"]
    assert content.startswith('<skill_content name="inspect">\n')
    assert instructions in content
    assert len(calls) == 2


def test_user_only_skill_is_absent_from_catalog_and_not_loadable(tmp_path):
    skills = tmp_path / ".js" / "lib" / "skills"
    _skill_file(skills, "secret").write_text(
        "---\ndescription: private\ndisable-model-invocation: true\n---\nuser-only body\n"
    )
    surface = build_default_registry().select(["skill:lazy"]).lazy_surface(tmp_path)

    found = json.loads(surface.discover(kind="skill"))["results"]
    assert "skill:secret" not in [item["id"] for item in found]
    loaded = surface.discover(load="skill:secret")
    assert loaded.startswith("ERROR:")
    assert "user-only body" not in loaded


def test_skill_load_distinguishes_denied_and_missing_requirements(tmp_path):
    skills = tmp_path / ".js" / "lib" / "skills"
    skills.mkdir(parents=True)
    _skill_file(skills, "inspect").write_text(
        "---\ndescription: Inspect with unavailable tools\ntools:\n"
        "  - browser_probe\n  - tool_that_does_not_exist\n---\n"
        "Inspect the target.\n",
        encoding="utf-8",
    )
    surface = build_default_registry().select(["skill:lazy"]).lazy_surface(tmp_path)

    loaded = surface.discover(load="skill:inspect")

    assert "Tools loaded for this skill" not in loaded
    assert "policy-denied: browser_probe" in loaded
    assert "unknown: tool_that_does_not_exist" in loaded


def test_skill_catalog_is_metadata_only_and_instructions_load_from_disk(tmp_path):
    skills = tmp_path / ".js" / "lib" / "skills"
    skills.mkdir(parents=True)
    path = _skill_file(skills, "notes")
    path.write_text("---\ndescription: Take notes\n---\nOriginal body.\n", encoding="utf-8")
    surface = build_default_registry().select(["skill:lazy"]).lazy_surface(tmp_path)
    path.write_text("---\ndescription: Take notes\n---\nUpdated body.\n", encoding="utf-8")
    loaded = surface.discover(load="skill:notes")
    assert "\nUpdated body.\n" in loaded, "instructions must load from disk on demand"


def test_explicit_skill_kind_is_not_hijacked_by_mcp_query_word(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    _without_builtin_skills(monkeypatch, tmp_path)
    skills = tmp_path / ".js" / "lib" / "skills"
    skills.mkdir(parents=True)
    _skill_file(skills, "mcp").write_text(
        "---\ndescription: Work with MCP-related project notes\n---\nInstructions.\n",
        encoding="utf-8",
    )
    host = MCPHost(MCPConfiguration(()))
    surface = build_default_registry().select(["skill:lazy"]).lazy_surface(tmp_path, mcp_host=host)

    results = json.loads(
        asyncio.run(surface.discover_async(kind="skill", query="mcp"))
    )["results"]

    assert [item["id"] for item in results] == ["skill:mcp"]
    assert {item["kind"] for item in results} == {"skill"}


def test_discovery_loaded_state_is_kind_aware_for_native_skill_and_mcp(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    _without_builtin_skills(monkeypatch, tmp_path)
    skills = tmp_path / ".js" / "lib" / "skills"
    skills.mkdir(parents=True)
    _skill_file(skills, "terminal_session").write_text(
        "---\ndescription: Skill sharing a native name\n---\nInstructions.\n",
        encoding="utf-8",
    )
    host = MCPHost(MCPConfiguration((MCPServer("files", "files", "stdio", command="unused"),)))
    surface = build_default_registry().select(
        ["skill:lazy", "terminal_session:lazy"]
    ).lazy_surface(tmp_path, mcp_host=host)

    surface.discover(load="native:terminal_session")
    by_id = {
        item["id"]: item
        for item in json.loads(surface.discover(query="terminal_session"))["results"]
    }
    assert by_id["native:terminal_session"]["loaded"] is True
    assert by_id["skill:terminal_session"]["loaded"] is False

    surface.discover(load="skill:terminal_session")
    skill = json.loads(surface.discover(kind="skill"))["results"][0]
    assert skill["id"] == "skill:terminal_session"
    assert skill["loaded"] is True

    surface.discover(load="mcp:mcp_resource_list")
    control = json.loads(surface.discover(query="mcp_resource_list"))["results"][0]
    assert control["id"] == "mcp:mcp_resource_list"
    assert control["loaded"] is True


def test_repeated_skill_requirements_warn_without_breaking_valid_discovery(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    _without_builtin_skills(monkeypatch, tmp_path)
    skills = tmp_path / ".js" / "lib" / "skills"
    skills.mkdir(parents=True)
    _skill_file(skills, "inspect").write_text(
        "---\ndescription: Inspect files and pages\ntools:\n  - read\n  - read\n  - browser_probe\n---\n"
        "Inspect the requested target.\n",
        encoding="utf-8",
    )
    _skill_file(skills, "valid").write_text(
        "---\ndescription: Valid neighboring skill\n---\nUse valid instructions.\n",
        encoding="utf-8",
    )

    surface = build_default_registry().select(
        ["skill:lazy", "read:lazy", "browser_probe:lazy"]
    ).lazy_surface(tmp_path)

    results = json.loads(surface.discover(kind="skill"))["results"]
    assert [item["id"] for item in results] == ["skill:valid"]
    warning = capsys.readouterr().err
    assert str(skills / "inspect" / "SKILL.md") in warning
    assert "read" in warning.replace(str(skills), "")


def test_discovery_cannot_authorize_another_call_from_same_response(monkeypatch, tmp_path):
    calls: list[set[str]] = []
    results = iter(
        [
            _result(
                ("discover", "tool_discovery", '{"load":"native:browser_probe"}'),
                ("probe", "browser_probe", "{}"),
            ),
            _result(text="done"),
        ]
    )

    def stream_stub(**kwargs):
        # The request's messages list grows after the call: read it now.
        calls.append(callable_names(kwargs))
        return next(results)

    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream_stub)
    messages = [{"role": "user", "content": "inspect"}]
    one_turn(
        _cfg(tmp_path),
        "system",
        messages,
        runtime.Telemetry(None),
        tool_registry=build_default_registry().select(["browser_probe:lazy", "read:lazy"]),
        tool_context=ToolContext(cwd=tmp_path),
    )

    tool_results = [message["content"] for message in messages if message.get("role") == "tool"]
    assert json.loads(tool_results[0])["loaded"] == ["browser_probe"]
    assert "native:browser_probe" in tool_results[1]
    assert "same response" in tool_results[1]
    assert "<retry>" not in tool_results[1]
    assert "browser_probe" not in calls[0]
    assert "browser_probe" in calls[1]


def test_runtime_ignores_configured_alias_that_uses_discovery_name(monkeypatch, tmp_path):
    calls: list[list[dict]] = []
    results = iter(
        [
            _result(("discover", "tool_discovery", '{"kind":"native"}')),
            _result(text="done"),
        ]
    )

    def stream_stub(**kwargs):
        calls.append(kwargs["tools"] or [])
        return next(results)

    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream_stub)
    cfg = _cfg(
        tmp_path,
        {"TOOL_ALIASES": [{"match": ["offline"], "aliases": {"read": "tool_discovery"}}]},
    )
    messages = [{"role": "user", "content": "find tools"}]
    one_turn(
        cfg,
        "system",
        messages,
        runtime.Telemetry(None),
        tool_registry=build_default_registry().select(["read:lazy", "browser_probe:lazy"]),
        tool_context=ToolContext(cwd=tmp_path),
    )

    assert [tool.name for tool in calls[0]] == ["tool_discovery"]
    assert "read" not in [tool.name for tool in calls[0]]
    result = next(message["content"] for message in messages if message.get("role") == "tool")
    assert json.loads(result)["results"][0]["id"] == "native:browser_probe"


def test_runtime_regenerates_schemas_preserves_alias_history_and_keeps_next_turn(monkeypatch, tmp_path):
    calls: list[set[str]] = []
    results = iter(
        [
            _result(("discover", "tool_discovery", '{"load":"native:browser_probe"}')),
            _result(("probe", "Probe", "{}")),
            _result(text="done"),
            _result(text="later"),
        ]
    )

    def stream_stub(**kwargs):
        # The request's messages list grows after the call: read it now.
        calls.append(callable_names(kwargs))
        return next(results)

    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream_stub)
    registry = build_default_registry().select(["browser_probe:lazy", "read:lazy"])
    cfg = _cfg(
        tmp_path,
        {"TOOL_ALIASES": [{"match": ["offline"], "aliases": {"browser_probe": "Probe"}}]},
    )
    messages = [{"role": "user", "content": "inspect"}]
    context = ToolContext(cwd=tmp_path)

    one_turn(cfg, "system", messages, runtime.Telemetry(None), tool_registry=registry, tool_context=context)

    assert "Probe" not in calls[0]
    assert "Probe" in calls[1]
    assert "Probe" in calls[2]
    persisted_names = [
        call["function"]["name"]
        for message in messages
        for call in message.get("tool_calls", [])
    ]
    assert persisted_names == ["tool_discovery", "browser_probe"]
    assert [message["name"] for message in messages if message.get("role") == "tool"] == [
        "tool_discovery",
        "browser_probe",
    ]

    later_messages = [{"role": "user", "content": "again"}]
    one_turn(cfg, "system", later_messages, runtime.Telemetry(None), tool_registry=registry, tool_context=context)
    assert "Probe" in calls[3]


def test_context_budget_tool_tokens_track_the_emitted_schema_set(monkeypatch, tmp_path):
    emitted: list[list] = []
    estimates: list[int] = []
    results = iter(
        [
            _result(("discover", "tool_discovery", '{"load":"native:browser_probe"}')),
            _result(text="done"),
        ]
    )

    def stream_stub(**kwargs):
        tools = kwargs["tools"] or []
        emitted.append(tools)
        estimates.append(context_budget.estimate_tools_tokens(tools))
        return next(results)

    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream_stub)
    context = ToolContext(cwd=tmp_path)
    one_turn(
        _cfg(tmp_path),
        "system",
        [{"role": "user", "content": "inspect"}],
        runtime.Telemetry(None),
        tool_registry=build_default_registry().select(["browser_probe:lazy", "read:lazy"]),
        tool_context=context,
    )

    # A load leaves the tool list as it was sent: the loaded tool's
    # definition is in the messages, counted with them.
    assert estimates[1] == estimates[0]
    assert context.context_budget_state.anchor.tool_tokens == estimates[1]


def test_persisted_call_names_canonicalize_even_for_unloaded_lazy_tools(tmp_path):
    from js.tool_calls import canonical_tool_call_name

    allowed = build_default_registry().select(["read:lazy", "browser_probe:lazy"])
    surface = allowed.aliased({"browser_probe": "Probe"}).lazy_surface(tmp_path)
    batch = surface.dispatch_registry()
    # browser_probe is lazy and unloaded: no Tool object in this batch,
    # but history must still record the canonical name for its alias.
    assert batch.resolve("Probe") is None
    assert canonical_tool_call_name("Probe", batch) == "browser_probe"
    assert canonical_tool_call_name("unknown_thing", batch) == "unknown_thing"


def _request_bytes(kwargs) -> tuple[str, list[str]]:
    """One request as the wire sends it: its tool list, and each message."""
    tools = json.dumps([tool.model_dump(mode="json") for tool in kwargs.get("tools") or ()], sort_keys=True)
    return tools, [json.dumps(message.model_dump(mode="json"), sort_keys=True) for message in kwargs["messages"]]


def test_loading_a_tool_keeps_the_request_prefix_byte_identical(monkeypatch, tmp_path):
    """A load, a skill that brings a tool, and calls to the loaded tools,
    direct and through tool_discovery, never change the tool list or any
    message an earlier request sent: the provider's cached prefix holds."""
    skills = tmp_path / "skills"
    _skill_file(skills, "inspect").write_text("---\ndescription: Inspect files\ntools: [read]\n---\nRead it.\n")
    catalog = skills_mod.SkillCatalog.discover(tmp_path, builtin_dir=tmp_path / "none", global_dir=skills)
    (tmp_path / "note.txt").write_text("hello\n", encoding="utf-8")
    requests: list[tuple[str, list[str]]] = []
    results = iter([
        _result(("load", "tool_discovery", '{"load":"native:shell"}')),
        _result(("direct", "shell", '{"command":"printf direct-ran"}')),
        _result(("through", "tool_discovery", '{"call":"shell","arguments":{"command":"printf through-ran"}}')),
        _result(("skill", "tool_discovery", '{"load":"skill:inspect"}')),
        _result(("read", "tool_discovery", '{"call":"read","arguments":{"file_path":"note.txt"}}')),
        _result(text="done"),
    ])

    def stream(**kwargs):
        requests.append(_request_bytes(kwargs))
        return next(results)

    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream)
    messages = [{"role": "user", "content": "work"}]
    one_turn(_cfg(tmp_path), "system", messages, runtime.Telemetry(None),
             tool_registry=build_default_registry().select(["skill:eager", "shell:lazy", "read:lazy"]),
             tool_context=ToolContext(cwd=tmp_path), skill_catalog=catalog, suppress_output=True)

    assert len(requests) == 6
    for before, after in zip(requests, requests[1:]):
        assert after[0] == before[0]
        assert after[1][:len(before[1])] == before[1]
    results_by_id = {m["tool_call_id"]: m["content"] for m in messages if m.get("role") == "tool"}
    assert results_by_id["direct"].startswith("direct-ran")
    assert results_by_id["through"].startswith("through-ran")
    assert "hello" in results_by_id["read"]
    # The result answers the call the model made, under the name it called.
    assert [m["name"] for m in messages if m.get("role") == "tool"][2] == "tool_discovery"
    told = discovery.told_definitions(messages)
    assert {"shell", "read"} <= set(told)
    assert told["shell"]["parameters"]["properties"]["command"]


def test_a_call_through_discovery_is_held_to_the_tools_own_schema(monkeypatch, tmp_path):
    results = iter([
        _result(("load", "tool_discovery", '{"load":"native:shell"}')),
        _result(("bad", "tool_discovery", '{"call":"shell","arguments":{"nope":1}}'),
                ("unloaded", "tool_discovery", '{"call":"read","arguments":{"file_path":"x"}}'),
                ("self", "tool_discovery", '{"call":"tool_discovery","arguments":{}}')),
        _result(text="done"),
    ])
    monkeypatch.setattr(runtime.model_client, "stream_model_async", lambda **kw: next(results))
    messages = [{"role": "user", "content": "work"}]
    one_turn(_cfg(tmp_path), "system", messages, runtime.Telemetry(None),
             tool_registry=build_default_registry().select(["shell:lazy", "read:lazy"]),
             tool_context=ToolContext(cwd=tmp_path), suppress_output=True)
    results_by_id = {m["tool_call_id"]: m["content"] for m in messages if m.get("role") == "tool"}
    assert results_by_id["bad"].startswith("ERROR: invalid arguments for shell")
    assert "native:read" in results_by_id["unloaded"]
    assert "cannot call itself" in results_by_id["self"]
