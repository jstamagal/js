from __future__ import annotations

from types import SimpleNamespace

from session_marks import append_compaction_mark

from js import (
    compaction,
    compaction_settings,
    compaction_summary,
    context_window,
    memory,
    persona,
    settings,
)
from js.config import Config, InvocationSources, from_env
from js.toolkit.registry import build_default_registry


def test_collect_settings_layers_global_project_and_local_with_env_cli(monkeypatch, tmp_path):
    home = tmp_path / "home"
    project = tmp_path / "project"
    global_js = home / ".js"
    global_js.mkdir(parents=True)
    (project / ".js").mkdir(parents=True)
    (project / ".git").mkdir()
    (global_js / "jsrc").write_text("set MODEL global\nset FETCH_TIMEOUT 20\n", encoding="utf-8")
    (project / ".js" / "jsrc").write_text("set MODEL project\nset TURN_ROUNDS_MAX 9\n", encoding="utf-8")
    (project / ".js" / "jsrc.local").write_text("set MODEL local\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("JS_MODEL", "env")
    monkeypatch.chdir(project)

    cfg = from_env(save_session=False, sources=InvocationSources(extras=("MODEL=cli",)))

    assert cfg.model == "cli"
    assert cfg.fetch_timeout_s == 20
    assert cfg.max_tool_iterations == 9
    assert cfg.prompt_roots[1:] == (
        global_js / "etc" / "agents",
        project / ".js" / "etc" / "agents",
    )
    assert cfg.prompt_roots[0].name == "agents"


def test_prompt_spec_uses_most_specific_agent_and_stacks_agents_files(tmp_path):
    repo = tmp_path / "repo"
    home = tmp_path / "home"
    project = tmp_path / "project"
    (repo / "prompts" / "worker").mkdir(parents=True)
    (home / ".js" / "etc" / "agents" / "worker").mkdir(parents=True)
    (project / ".js" / "etc" / "agents" / "worker").mkdir(parents=True)
    (repo / "prompts" / "worker" / "01-prompt.md").write_text("REPO", encoding="utf-8")
    (home / ".js" / "etc" / "agents" / "worker" / "01-prompt.md").write_text("GLOBAL", encoding="utf-8")
    (project / ".js" / "etc" / "agents" / "worker" / "01-prompt.md").write_text("PROJECT", encoding="utf-8")
    for root, name in [(home / ".js", "GLOBAL"), (project, "PROJECT")]:
        (root / "AGENTS.md").write_text(f"{name} AGENTS", encoding="utf-8")
        (root / "AGENTS.local.md").write_text(f"{name} LOCAL", encoding="utf-8")

    spec = persona.load_agent_prompt_spec(
        "worker",
        (repo / "prompts", home / ".js" / "etc" / "agents", project / ".js" / "etc" / "agents"),
        agents_files=[home / ".js" / "AGENTS.md", home / ".js" / "AGENTS.local.md", project / "AGENTS.md", project / "AGENTS.local.md"],
    )

    assert "PROJECT" in spec.system
    assert "GLOBAL\n" not in spec.system and "REPO\n" not in spec.system
    assert "GLOBAL AGENTS\n\nGLOBAL LOCAL\n\nPROJECT AGENTS\n\nPROJECT LOCAL" in spec.system


def test_agent_discovery_unions_roots_with_project_shadowing(tmp_path):
    repo = tmp_path / "repo"
    glob = tmp_path / "global"
    proj = tmp_path / "project"
    for root, body in [(repo, "repo"), (glob, "global"), (proj, "project")]:
        (root / "same").mkdir(parents=True)
        (root / "same" / "01-prompt.md").write_text(body, encoding="utf-8")
    (glob / "global_only").mkdir()
    (glob / "global_only" / "01-prompt.md").write_text("g", encoding="utf-8")
    (proj / "project_only").mkdir()
    (proj / "project_only" / "01-prompt.md").write_text("p", encoding="utf-8")

    reg = build_default_registry(prompts_root=[repo, glob, proj])
    same = persona.load_agent_prompt_spec(
        "same",
        (repo, glob, proj),
        agents_files=[],
    )

    names = set(reg.by_name)
    assert {"same", "global_only", "project_only"} <= names
    assert same.system == "project\n"


def test_compaction_mark_rebuilds_summary_and_safe_tail_without_rewriting(tmp_path):
    session = tmp_path / "s.jsonl"
    msgs = [
        {"role":"user","content":"old"},
        {"role":"assistant","content":"","tool_calls":[{"id":"c1","type":"function","function":{"name":"read","arguments":"{}"}}]},
        {"role":"tool","tool_call_id":"c1","name":"read","content":"ok"},
        {"role":"assistant","content":"done"},
    ]
    for m in msgs:
        memory.append_message(session, m)
    before = session.read_text(encoding="utf-8")
    append_compaction_mark(session, summary="Summary", keep_from=1)
    rebuilt = memory.load_messages(session)

    assert rebuilt[0] == {"role":"user", "content":"<compaction-summary>\nSummary\n</compaction-summary>"}
    assert [m["role"] for m in rebuilt[1:]] == ["assistant", "tool", "assistant"]
    assert session.read_text(encoding="utf-8").startswith(before)


def _compact_test_cfg(tmp_path, compact: dict) -> Config:
    return Config(
        agent_id="compact",
        agent_dir=tmp_path / ".js" / "var" / "sessions" / "compact",
        model="offline-test-model",
        provider_id=None,
        provider_base_url=None,
        provider_api_key=None,
        reasoning_effort=None,
        max_output_tokens=None,
        max_tool_iterations=5,
        max_bash_output_bytes=65536,
        max_tool_result_bytes=65536,
        fetch_timeout_s=5,
        debug_log=None,
        trace=False,
        history_file=tmp_path / ".history",
        sessions_dir=tmp_path / ".js" / "var" / "sessions" / "compact",
        session_file=tmp_path / ".js" / "var" / "sessions" / "compact" / "s.jsonl",
        prompts_dir=tmp_path / "prompts",
        settings=dict(compact),
    )


def test_compact_messages_invalid_numeric_settings_fall_back(monkeypatch, tmp_path):
    cfg = _compact_test_cfg(
        tmp_path,
        {
            "COMPACTION_CHARS_PER_TOKEN": "bad-ratio",
            "COMPACTION_KEEP_RECENT_TOKENS": "bad-tail",
            "COMPACTION_MIN_SAVINGS_TOKENS": "bad-min",
        },
    )
    messages = [
        {"role": "user", "content": "old " * 20000},
        {"role": "assistant", "content": "done"},
    ]
    async def summarize_stub(*a, **kw):
        return "Summary"

    monkeypatch.setattr(compaction_summary, "summarize", summarize_stub)

    result = compaction.compact_now_sync(cfg, "SYSTEM", messages, forced=True)

    assert compaction.compacted(result)
    assert messages[0]["content"] == "<compaction-summary>\nSummary\n</compaction-summary>"


def test_summarize_invalid_summary_max_tokens_falls_back(monkeypatch, tmp_path):
    captured: list[int | None] = []

    async def stream_stub(**kwargs):
        captured.append(kwargs["max_output_tokens"])
        return SimpleNamespace(text="Summary")

    monkeypatch.setattr(compaction.model_client, "stream_model_async", stream_stub)
    cfg = _compact_test_cfg(tmp_path, {"COMPACTION_SUMMARY_TOKENS_MAX": "bad-max"})
    messages = [
        {"role": "user", "content": "old " * 20000},
        {"role": "assistant", "content": "done"},
    ]

    result = compaction.compact_now_sync(cfg, "SYSTEM", messages, forced=True)

    assert compaction.compacted(result)
    assert captured == [settings.default_value("COMPACTION_SUMMARY_TOKENS_MAX")]


def test_compact_pre_hook_ignores_malformed_and_blank_values(tmp_path):
    marker = tmp_path / "ran"
    for raw in ([f"touch {marker}"], {"cmd": f"touch {marker}"}, 123, "   "):
        cfg = _compact_test_cfg(tmp_path, {"COMPACTION_HINT_COMMAND": raw})
        assert compaction_summary.run_pre_hook(cfg) == ""

    assert not marker.exists(), "pre_hook ran for a malformed value"


def _recording_shell(tmp_path):
    """A shell program that records the arguments it was given, one per
    line, then runs them with /bin/sh."""
    shell = tmp_path / "recording-sh"
    shell.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$0.args"\nexec /bin/sh "$@"\n', encoding="utf-8")
    shell.chmod(0o755)
    return shell, tmp_path / "recording-sh.args"


def test_compact_pre_hook_trims_valid_command(tmp_path):
    shell, recorded = _recording_shell(tmp_path)
    cfg = _compact_test_cfg(tmp_path, {"COMPACTION_HINT_COMMAND": "  echo 'hook guidance'  ",
                                       "COMPACTION_HINT_SHELL_PROGRAM": str(shell)})

    assert compaction_summary.run_pre_hook(cfg) == "hook guidance"
    assert recorded.read_text(encoding="utf-8").splitlines() == ["-c", "echo 'hook guidance'"]


def test_compact_pre_hook_is_stopped_at_its_timeout(tmp_path):
    cfg = _compact_test_cfg(tmp_path, {"COMPACTION_HINT_COMMAND": "echo early; exec sleep 60",
                                       "COMPACTION_HINT_TIMEOUT": 1})

    assert compaction_summary.run_pre_hook(cfg) == ""


def test_compact_pre_hook_output_is_capped_and_marked(tmp_path):
    cfg = _compact_test_cfg(tmp_path, {"COMPACTION_HINT_COMMAND": "head -c 1000 /dev/zero | tr '\\0' x"})
    cfg = Config(**{**cfg.__dict__, "max_bash_output_bytes": 128})

    actual = compaction_summary.run_pre_hook(cfg)

    assert actual.startswith("x" * 128)
    assert "x" * 129 not in actual
    assert "[truncated: SHELL_OUTPUT_MAX (128) reached]" in actual

def test_compact_model_same_is_normalized_and_malformed_values_fall_back(monkeypatch, tmp_path):
    seen_models: list[str] = []

    async def summarize_stub(cfg, model, messages, focus, guidance, **_):
        seen_models.append(model)
        return f"Summary from {model}"

    monkeypatch.setattr(compaction_summary, "summarize", summarize_stub)

    for raw in (" SAME ", "same", 123):
        cfg = _compact_test_cfg(tmp_path, {"COMPACTION_EXTERNAL_MODEL": raw})
        messages = [{"role": "user", "content": "old " * 20000},
                    {"role": "assistant", "content": "latest answer"}]
        compaction.compact_now_sync(cfg, "SYSTEM", messages, forced=True)

    assert seen_models == ["offline-test-model", "offline-test-model", "offline-test-model"]


def test_compact_now_model_argument_overrides_the_configured_summary_model(monkeypatch, tmp_path):
    seen_models: list[str] = []

    async def summarize_stub(cfg, model, messages, focus, guidance, **_):
        seen_models.append(model)
        return f"Summary from {model}"

    monkeypatch.setattr(compaction_summary, "summarize", summarize_stub)

    cfg = _compact_test_cfg(tmp_path, {"COMPACTION_EXTERNAL_MODEL": "configured-summarizer"})
    messages = [{"role": "user", "content": "old " * 20000},
                {"role": "assistant", "content": "latest answer"}]
    result = compaction.compact_now_sync(cfg, "SYSTEM", messages, forced=True, model="flag-summarizer")

    assert seen_models == ["flag-summarizer"]
    assert compaction.compacted(result) and result.fields["model"] == "flag-summarizer"


def test_configured_window_tracks_live_setting_and_catalog(tmp_path):
    cfg = _compact_test_cfg(tmp_path, {})
    assert context_window.configured_context_window(cfg, lambda: None) == 1000000
    assert context_window.configured_context_window(cfg, lambda: 500000) == 500000
    cfg.settings["CONTEXT_SIZE"] = 750000
    assert context_window.configured_context_window(cfg, lambda: 500000) == 750000
    cfg.settings["CONTEXT_SIZE"] = 1000000
    assert context_window.configured_context_window(cfg, lambda: None) == 1000000


def test_get_bool_always_returns_a_bool(tmp_path):
    """Garbage returned a non-bool default unchanged."""
    cfg = _compact_test_cfg(tmp_path, {"COMPACTION_AUTO": "maybe"})
    assert compaction_settings.get_bool(cfg, "COMPACTION_AUTO", "not-a-bool") is False
    assert compaction_settings.get_bool(cfg, "COMPACTION_AUTO", True) is True
    assert compaction_settings.get_bool(_compact_test_cfg(tmp_path, {"COMPACTION_AUTO": "yes"}), "COMPACTION_AUTO", None) is True


def test_config_assembly_supplies_roots_and_display_services(tmp_path):
    import copy

    from js.config import ConfigAssembly

    root = tmp_path / "agents"
    prompt = root / "custom"
    prompt.mkdir(parents=True)
    (prompt / "prompt.md").write_text("instructions")
    values = settings.seed_defaults()
    values["MODEL"] = "offline-test"
    seen = []
    cfg = from_env(save_session=False, agent_id="custom", cwd=tmp_path,
                   assembly=ConfigAssembly(prompt_roots=(root,),
                       collect=lambda **kwargs: copy.deepcopy(values),
                       set_banner=lambda value: seen.append("banner"),
                       bind_formats=lambda values: seen.append("formats")))
    assert cfg.prompts_dir == (prompt,) and cfg.prompt_roots == (root,)
    assert seen == ["banner", "formats"]
