from __future__ import annotations

import io
import json
import math
import os
import re
import shlex
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from repl_driver import record_turns, stub_screen, turn_stub, type_into_js
from turn_driver import CountedTokens, config, js, reply

from js import (
    bench,
    cli,
    command_line,
    commit_cli,
    compaction_settings,
    context_window,
    conversation,
    listings,
    messages as msgs,
    model_metadata,
    owning_loop,
    paths as _paths,
    prompt_run,
    run_assembly,
    runtime,
    screen,
    session_store,
    settings,
    snippets,
)
from js.config import Config, InvocationSources, from_env
from js.memory import load_replay_messages
from js.repl_state import ReplState
from js.routing import Ask


@pytest.fixture(autouse=True)
def fresh_tool_context(monkeypatch, tmp_path):
    from js.toolkit.core import ToolContext

    monkeypatch.setattr(runtime.T, "STOCK_CONTEXT", ToolContext(cwd=tmp_path))


def _prompt_cfg(tmp_path: Path, prompts: Path, session_stem: str) -> Config:
    """A test-agent Config whose session file is sessions/test-agent/<session_stem>/session.jsonl."""
    agent_dir = tmp_path / ".js" / "var" / "sessions" / "test-agent"
    return config(tmp_path, agent_id="test-agent", agent_dir=agent_dir, model="offline-test-model", sessions_dir=agent_dir,
                  session_file=agent_dir / session_stem / "session.jsonl", prompts_dir=prompts)


def _continue_args(err: str) -> list[str]:
    """The resume command a saved one-shot answer prints on stderr, as argv."""
    prefix = msgs.CONTINUE_HINT.text(command="")
    [line] = [line for line in err.splitlines() if prefix in line]
    return shlex.split(line[line.index(prefix) + len(prefix):])


def _assert_continue_contains(actual: list[str], expected: list[str]) -> None:
    """Every option the old recipe promised remains in the resolved recipe."""
    assert actual[0] == expected[0] == "js"
    for index in range(1, len(expected), 2):
        flag, value = expected[index:index + 2]
        assert flag in actual
        got = actual[actual.index(flag) + 1]
        assert got == value or (flag == "--model" and got.endswith("/" + value))


def test_personal_defaultagent_overrides_repo_defaultagent(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("JS_DEFAULT_AGENT", raising=False)
    monkeypatch.delenv("JS_SESSION", raising=False)

    personal_default = tmp_path / ".js" / "etc" / "agents" / "defaultagent"
    personal_default.mkdir(parents=True)
    (personal_default / "agent.yaml").write_text("tools: []\n", encoding="utf-8")
    (personal_default / "01-prompt.md").write_text("personal defaultagent\n", encoding="utf-8")

    from js.config import from_env

    actual = from_env(save_session=False)

    assert actual.agent_id == "defaultagent"
    assert personal_default in actual.prompts_dir


def test_config_default_sessions_are_unique_and_latest_is_recorded(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("JS_DEFAULT_AGENT", raising=False)
    monkeypatch.delenv("JS_SESSION", raising=False)

    from js.config import from_env

    configs = [from_env() for _ in range(10)]
    session_files = [cfg.session_file for cfg in configs]

    assert len(set(session_files)) == 10
    for session_file in session_files:
        assert session_file.parent.parent == session_store.folder_for(Path.cwd())
        assert session_store.is_generated(session_file.parent.name)
        assert session_file.exists()
    assert session_store.read_latest(tmp_path / ".js" / "var" / "cache" / "agents" / "defaultagent") == session_files[-1]


def test_config_rejects_unsafe_agent_id_from_env(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("JS_DEFAULT_AGENT", "../../etc")
    monkeypatch.delenv("JS_SESSION", raising=False)

    from js.config import from_env

    with pytest.raises(ValueError):
        from_env()

    assert not (tmp_path / ".js").exists()


def test_cli_rejects_unsafe_agent_id_argument(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("JS_DEFAULT_AGENT", raising=False)

    actual = cli.main(["--agent", "../../etc", "-p", "ignored"])

    assert actual == 2
    # Every start lays out ~/.js and writes no jsrc; a refused id adds nothing to it or beside it.
    home = tmp_path / ".js"
    skeleton = set(_paths.layout_dirs()) | {home / name for name, _target in _paths.LAYER_LINKS}
    assert {p for p in home.rglob("*")} == skeleton | {parent for path in skeleton for parent in path.parents
                                                        if parent.is_relative_to(home) and parent != home}
    assert not (tmp_path / "etc").exists()


@pytest.mark.parametrize("option", ["--help", "--help-full"])
def test_cli_help_is_printed_and_exits_successfully(option, capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main([option])

    captured = capsys.readouterr()
    assert exc.value.code == 0
    assert captured.err == ""
    assert captured.out.strip()


def test_compact_command_summarizes_with_the_active_model(monkeypatch, tmp_path):
    seen: list[str] = []

    def compact_stub(cfg, system, messages, *, focus="", forced=False, **kwargs):
        seen.append(cfg.model)
        return msgs.COMPACTED.said(keep_from=1, total=2, model="fixture")

    monkeypatch.setattr(cli.compaction, "compact_now", AsyncMock(side_effect=compact_stub))
    monkeypatch.chdir(tmp_path)
    turns = record_turns(monkeypatch)

    assert type_into_js(monkeypatch, ["/compact"], "--model", "flag-model") == 0

    assert turns == []
    assert seen == ["flag-model"]


def test_interactive_prompt_enables_ctrl_z_suspend(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("JS_DEFAULT_AGENT", raising=False)
    monkeypatch.delenv("JS_SESSION", raising=False)
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    real_build_app = screen.build_app
    stub_screen(monkeypatch, [])
    stub_build_app = screen.build_app
    suspends = []

    def build_app(**kwargs):
        app, _scrollback = real_build_app(**kwargs)
        suspends.extend(
            binding for binding in app.key_bindings.bindings if tuple(binding.keys) == ("c-z",)
        )
        return stub_build_app(**kwargs)

    monkeypatch.setattr(screen, "build_app", build_app)

    assert cli.main([]) == 0
    assert suspends


def test_prompt_model_flag_with_provider_prefix_routes_provider_override(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("JS_DEFAULT_AGENT", raising=False)
    monkeypatch.delenv("JS_SESSION", raising=False)
    # A `-m provider/model` override routes only when that provider is logged in.
    from js import logins
    monkeypatch.setattr(logins, "_CONFIG_DIR_OVERRIDE", tmp_path / "logins")
    logins.save_login(logins.Login(provider_id="openai", provider_api_key="x"))

    seen = {}

    def fake_run_turn(cfg, system, messages, telemetry, trace=False, tool_context=None, **kwargs):
        seen["cfg_model"] = cfg.model
        seen["cfg_provider_id"] = cfg.provider_id
        messages.append({"role": "assistant", "content": "ok"})

    monkeypatch.setattr(cli.runtime, "run_turn_async", turn_stub(fake_run_turn))
    monkeypatch.setattr(cli.M, "load_replay_messages", lambda _path: [])
    monkeypatch.setattr(conversation, "append_turn", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(conversation, "maybe_auto_compact_async", AsyncMock())

    actual = js(monkeypatch, "--model", "openai/gpt-5.5", "-p", "foo")

    assert actual == 0
    assert seen["cfg_model"] == "gpt-5.5"
    assert seen["cfg_provider_id"] == "openai"


def test_interactive_model_flag_with_provider_prefix_routes_provider_override(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("JS_DEFAULT_AGENT", raising=False)
    monkeypatch.delenv("JS_SESSION", raising=False)
    monkeypatch.delenv("JS_MODEL", raising=False)
    monkeypatch.delenv("JS_PROVIDER", raising=False)
    monkeypatch.delenv("JS_BASE_URL", raising=False)
    monkeypatch.delenv("JS_API_KEY", raising=False)
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    # A `--model provider/model` override routes only when that provider is logged in.
    from js import logins
    monkeypatch.setattr(logins, "_CONFIG_DIR_OVERRIDE", tmp_path / "logins")
    logins.save_login(logins.Login(provider_id="openai", provider_api_key="x"))
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    seen = {}

    def fake_run_turn(cfg, system, messages, telemetry, trace=False, tool_context=None, **kwargs):
        seen["cfg_model"] = cfg.model
        seen["cfg_provider_id"] = cfg.provider_id
        messages.append({"role": "assistant", "content": "ok"})

    async def no_compaction(*_args, **_kwargs):
        return None

    stub_screen(monkeypatch, ["hi", "exit"], wait=True)
    monkeypatch.setattr(cli.runtime, "run_turn_async", turn_stub(fake_run_turn))
    monkeypatch.setattr(conversation, "append_turn", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(conversation, "maybe_auto_compact_async", no_compaction)

    actual = cli.main(["--model", "openai/gpt-5.5"])

    assert actual == 0
    assert seen["cfg_model"] == "gpt-5.5"
    assert seen["cfg_provider_id"] == "openai"


@pytest.mark.parametrize(("argv", "shown"), [
    ([], None), (["-d"], None), (["--debug"], "true"), (["-d", "--debug"], "true"),
    (["--debug", "--extra", "DEBUG=false"], "false"),
])
def test_debug_is_a_setting_an_extra_beats_and_d_alone_changes_nothing(argv, shown):
    args = command_line.parser().parse_args([*argv, "-p", "hi"])
    extras = dict(extra.split("=", 1) for extra in cli.invocation_sources(args).extras)
    assert extras.get("DEBUG") == shown
    assert args.debug is ("--debug" in argv)


def test_cli_rejects_debug_and_debug_file_combination(monkeypatch):
    monkeypatch.setattr(prompt_run, "run", lambda *a, **k: pytest.fail("ran the prompt"))

    assert cli.main(["--debug", "--debug-file", "/tmp/js-debug.log", "-p", "ignored"]) == 2


def _capture_run_args(monkeypatch):
    """Stand in for the run: record the parsed args instead of starting one."""
    seen = {}

    def fake(args, dispatch_argv):
        seen["args"] = args
        return 0

    monkeypatch.setattr(cli, "_run_args", fake)
    return seen


@pytest.mark.parametrize("word", ["-sysf", "-spf", "-sp", "-asp", "-sysx"])
def test_unknown_single_dash_word_is_refused(monkeypatch, tmp_path, capsys, word):
    # argparse would split an unknown multi-letter single-dash word into a short
    # option plus a glued value (`-sysf` as `-s ysf`, a session). It is refused
    # before parsing.
    monkeypatch.setenv("HOME", str(tmp_path))
    seen = _capture_run_args(monkeypatch)

    with pytest.raises(SystemExit) as exc:
        cli.main([word, "FILE", "-p", "ignored"])

    assert exc.value.code == 2
    assert "args" not in seen
    assert msgs.UNKNOWN_OPTION.text(option=word) in capsys.readouterr().err
    sessions = tmp_path / ".js" / "var" / "sessions"
    assert not any(sessions.rglob("session.jsonl"))


def test_boolean_short_flags_cluster(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    seen = _capture_run_args(monkeypatch)

    assert cli.main(["-qn"]) == 0

    args = seen["args"]
    assert args.session is None
    assert args.quiet and args.no_save


def test_long_option_prefix_is_not_expanded(monkeypatch, tmp_path, capsys):
    # `--logins` once ran `--logins-json`.
    monkeypatch.setenv("HOME", str(tmp_path))
    seen = _capture_run_args(monkeypatch)

    with pytest.raises(SystemExit) as exc:
        cli.main(["--logins"])

    assert exc.value.code == 2
    assert "args" not in seen
    assert "--logins" in capsys.readouterr().err


def test_positional_word_outside_commit_mode_is_refused(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    seen = _capture_run_args(monkeypatch)

    with pytest.raises(SystemExit) as exc:
        cli.main(["-p", "hi", "stray"])

    assert exc.value.code == 2
    assert "args" not in seen
    assert "stray" in capsys.readouterr().err


def test_positional_target_reaches_commit_mode(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    seen = {}
    monkeypatch.setattr(commit_cli, "run_commit", lambda target, **kw: seen.setdefault("target", target) and 0)

    assert cli.main(["--commit", "some/path"]) == 0
    assert seen["target"] == "some/path"


def test_config_existing_session_id_loads_by_name_and_by_record(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("JS_DEFAULT_AGENT", raising=False)
    monkeypatch.delenv("JS_SESSION", raising=False)

    from js.config import from_env

    sessions_dir = session_store.folder_for(Path.cwd())
    existing = sessions_dir / "foo" / "session.jsonl"
    existing.parent.mkdir(parents=True)
    existing.write_text('{"role":"user","content":"hello"}\n', encoding="utf-8")

    monkeypatch.setenv("JS_SESSION", "foo")
    by_name = from_env()
    monkeypatch.setenv("JS_SESSION", str(existing))
    by_record = from_env()
    # A relative name is used as given, and names a chat, not its record.
    monkeypatch.setenv("JS_SESSION", "foo/session.jsonl")
    with pytest.raises(ValueError):
        from_env()

    assert by_name.session_file == existing
    assert by_record.session_file == existing
    assert list(sessions_dir.glob("*/session.jsonl")) == [existing]


def test_config_missing_session_id_creates_named_session(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("JS_DEFAULT_AGENT", raising=False)
    monkeypatch.setenv("JS_SESSION", "foo")

    from js.config import from_env

    sessions_dir = session_store.folder_for(Path.cwd())

    actual = from_env()

    assert actual.session_file == sessions_dir / "foo" / "session.jsonl"
    assert actual.session_file.is_file()


def test_config_existing_absolute_session_path_loads_exact_file(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("JS_DEFAULT_AGENT", raising=False)
    sessions_dir = session_store.folder_for(Path.cwd())
    existing = sessions_dir / "foo" / "session.jsonl"
    existing.parent.mkdir(parents=True)
    existing.write_text('{"role":"user","content":"hello"}\n', encoding="utf-8")
    monkeypatch.setenv("JS_SESSION", str(existing))

    from js.config import from_env

    actual = from_env()

    assert actual.session_file == existing
    assert list(sessions_dir.glob("*/session.jsonl")) == [existing]


def test_config_rejects_absolute_session_outside_sessions(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    outside = tmp_path / "outside.jsonl"
    outside.write_text("", encoding="utf-8")
    monkeypatch.setenv("JS_SESSION", str(outside))

    from js.config import from_env

    with pytest.raises(ValueError):
        from_env()


def test_js_prompt_mode_persists_turn_for_repl_continuity(monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)
    prompts = tmp_path / "prompts"
    prompts.mkdir()
    (prompts / "01-prompt.md").write_text("SYSTEM\n", encoding="utf-8")
    cfg = _prompt_cfg(tmp_path, prompts, "prompt")
    calls: list[dict] = []

    def completion_stub(**kwargs):
        calls.append(kwargs)
        return reply(text="I can write that scraper.")

    monkeypatch.setattr(run_assembly, "from_env", lambda *_args, **_kwargs: cfg)
    monkeypatch.setattr(runtime.model_client, "stream_model_async", completion_stub)

    actual = js(monkeypatch, "-p", "Can you write a recipe scraper?")

    captured = capsys.readouterr()
    output = captured.out
    messages = load_replay_messages(cfg.session_file)
    expected = [
        {"role": "user", "content": "Can you write a recipe scraper?"},
        {"role": "assistant", "content": "I can write that scraper."},
    ]
    assert actual == 0
    assert output.splitlines()[0] == "I can write that scraper."
    assert _continue_args(captured.err)[-2:] == ["--session", "prompt"]
    assert messages == expected
    sys_msg = calls[0]["messages"][0]
    assert sys_msg.role == "system"
    assert sys_msg.parts[0].text == "SYSTEM\n"


def test_prompt_mode_sends_the_command_file_or_skill_a_prompt_names(monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "prompts").mkdir()
    (tmp_path / "prompts" / "01-prompt.md").write_text("SYSTEM\n", encoding="utf-8")
    for name, text in (("commands/look.md", "LOOK AT $1\n"),
                       ("../lib/skills/haiku/SKILL.md", "---\nname: haiku\ndescription: Haiku.\n---\nTHREE LINES\n")):
        file = tmp_path / ".js" / "etc" / name
        file.parent.mkdir(parents=True)
        file.write_text(text, encoding="utf-8")
    cfg = _prompt_cfg(tmp_path, tmp_path / "prompts", "prompt")
    sent: list[str] = []

    def completion_stub(**kwargs):
        sent.append(kwargs["messages"][-1].text)
        return reply(text="ok")

    monkeypatch.setattr(run_assembly, "from_env", lambda *_args, **_kwargs: cfg)
    monkeypatch.setattr(runtime.model_client, "stream_model_async", completion_stub)

    codes = [js(monkeypatch, "-p", prompt) for prompt in ("/look this", "/skill haiku", "/usr/bin/x fails", "/skill nosuch")]

    assert codes == [0, 0, 0, 2]
    assert sent[0].startswith("LOOK AT this") and "THREE LINES" in sent[1] and sent[2].startswith("/usr/bin/x fails")
    assert len(sent) == 3


def test_js_prompt_mode_reads_pipe_without_prompt_flag(monkeypatch):
    calls: list[dict] = []

    monkeypatch.setattr(prompt_run, "run", lambda prompt, **kwargs: calls.append({"prompt": prompt, **kwargs}) or 0)
    monkeypatch.setattr(cli.sys, "stdin", io.TextIOWrapper(io.BytesIO(b"Reply with PIPE_OK")))

    assert cli.main([]) == 0
    assert [call["prompt"] for call in calls] == ["Reply with PIPE_OK"]
    assert calls[0]["save"] is True


def test_js_prompt_flag_reads_pipe(monkeypatch):
    calls: list[str] = []

    monkeypatch.setattr(prompt_run, "run", lambda prompt, **kwargs: calls.append(prompt) or 0)
    monkeypatch.setattr(cli.sys, "stdin", io.TextIOWrapper(io.BytesIO(b"Reply with PIPE_FLAG_OK")))

    assert cli.main(["-p"]) == 0
    assert calls == ["Reply with PIPE_FLAG_OK"]


def test_prompt_instruction_combines_with_piped_stdin(monkeypatch):
    calls: list[str] = []

    monkeypatch.setattr(prompt_run, "run", lambda prompt, **kwargs: calls.append(prompt) or 0)
    monkeypatch.setattr(cli.sys, "stdin", io.TextIOWrapper(io.BytesIO(b"diff --git a/file b/file\n+changed\n")))

    assert cli.main(["-p", "review this patch"]) == 0
    [prompt] = calls
    assert "diff --git a/file b/file\n+changed" in prompt
    # Neither runs into the other.
    assert {"review this patch", "diff --git a/file b/file"} <= set(prompt.splitlines())


@pytest.mark.parametrize("argv", [["-p", "review"], ["-p"], []])
def test_piped_bytes_that_are_not_utf8_still_reach_the_model(monkeypatch, argv):
    calls: list[str] = []
    monkeypatch.setattr(prompt_run, "run", lambda prompt, **kwargs: calls.append(prompt) or 0)
    monkeypatch.setattr(cli.sys, "stdin", io.TextIOWrapper(io.BytesIO(b"caf\xe9 au lait"), encoding="utf-8"))
    assert cli.main(argv) == 0
    [prompt] = calls
    assert {*argv[1:], "caf\N{REPLACEMENT CHARACTER} au lait"} <= set(prompt.splitlines())


@pytest.mark.parametrize("source", [".env", "jail"])
def test_the_url_option_takes_its_model_and_key_from_dotenv(monkeypatch, tmp_path, source):
    for name in ("JS_MODEL", "JS_API_KEY"):
        # Set first, so what .env puts there is taken out again.
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("JS_MODEL=from-dotenv\nJS_API_KEY=dotenv-key\n")
    (tmp_path / "work").mkdir()
    seen = []
    monkeypatch.setattr(prompt_run, "run", lambda prompt, **kwargs: seen.append(
        from_env(save_session=False, sources=kwargs["sources"])) or 0)
    jail = ["-C", "work"] if source == "jail" else []
    assert cli.main([*jail, "-u", "http://127.0.0.1:9/v1", "-n", "-p", "hi"]) == 0
    assert [(cfg.model, cfg.provider_base_url, cfg.provider_api_key) for cfg in seen] == [
        ("from-dotenv", "http://127.0.0.1:9/v1", "dotenv-key")]


def test_an_error_inside_a_loop_is_not_a_usage_error(monkeypatch, capsys):
    def fail(*args, **kwargs):
        raise OSError("no more processes")

    monkeypatch.setattr(cli.loop_controller, "run", fail)
    assert cli.main(["--loop", "2", "-p", "hi"]) == 2
    err = capsys.readouterr().err
    assert "no more processes" in err and "usage" not in err.lower()
    with pytest.raises(SystemExit):
        cli.main(["--loop", "soon", "-p", "hi"])


def test_prompt_model_override_is_preserved_in_continue_hint(monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("JS_DEFAULT_AGENT", raising=False)
    monkeypatch.delenv("JS_SESSION", raising=False)

    def completion_stub(**kwargs):
        return reply(text="MODEL_HINT_OK")

    monkeypatch.setattr(runtime.model_client, "stream_model_async", completion_stub)

    actual = js(monkeypatch, "--model", "hint-model", "-p", "Reply with MODEL_HINT_OK")

    captured = capsys.readouterr()
    output = captured.out
    session_file = next((session_store.folder_for(Path.cwd())).glob("*/session.jsonl"))
    assert actual == 0
    assert output.splitlines()[0] == "MODEL_HINT_OK"
    _assert_continue_contains(_continue_args(captured.err), ["js", "--model", "hint-model", "--session", session_file.parent.name])


def test_resumed_prompt_uses_js_model_over_me_model_and_config(monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("JS_DEFAULT_AGENT", raising=False)
    monkeypatch.delenv("JS_SESSION", raising=False)
    monkeypatch.setenv("JS_MODEL", "from-js-model")
    config_dir = tmp_path / ".js"
    config_dir.mkdir(parents=True)
    (config_dir / "jsrc").write_text("set MODEL from-config\n", encoding="utf-8")
    session_dir = session_store.folder_for(Path.cwd())
    session_dir.mkdir(parents=True)
    session_file = session_dir / "resume-env-model" / "session.jsonl"
    cli.M.append_message(session_file, {"role": "user", "content": "old"})
    seen: list[str | None] = []

    def completion_stub(**kwargs):
        seen.append(kwargs.get("model_id"))
        return reply(text="ENV_MODEL_OK")

    monkeypatch.setattr(runtime.model_client, "stream_model_async", completion_stub)

    actual = js(monkeypatch, "--session", "resume-env-model", "-p", "continue")

    err = capsys.readouterr().err
    assert actual == 0
    assert seen == ["from-js-model"]
    _assert_continue_contains(_continue_args(err), ["js", "--session", "resume-env-model"])


def test_js_prompt_mode_generated_session_prints_usable_continue_hint(monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("JS_DEFAULT_AGENT", raising=False)
    monkeypatch.delenv("JS_SESSION", raising=False)

    def completion_stub(**kwargs):
        return reply(text="GENERATED_OK")

    monkeypatch.setattr(runtime.model_client, "stream_model_async", completion_stub)

    actual = js(monkeypatch, "-p", "Reply with GENERATED_OK")

    captured = capsys.readouterr()
    # Sessions are filed by the directory js started in.
    session_files = list(session_store.folder_for(Path.cwd()).glob("*/session.jsonl"))
    assert actual == 0
    assert len(session_files) == 1
    session_file = session_files[0]
    assert captured.out.splitlines()[0] == "GENERATED_OK"
    _assert_continue_contains(_continue_args(captured.err), ["js", "--session", session_file.parent.name])
    assert load_replay_messages(session_file) == [
        {"role": "user", "content": "Reply with GENERATED_OK"},
        {"role": "assistant", "content": "GENERATED_OK"},
    ]
    assert session_store.read_latest(tmp_path / ".js" / "var" / "cache" / "agents" / "defaultagent") == session_file


def test_the_continue_hint_goes_to_stderr_and_stdout_keeps_only_the_answer(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("JS_DEFAULT_AGENT", raising=False)
    monkeypatch.delenv("JS_SESSION", raising=False)
    monkeypatch.setattr(runtime.model_client, "stream_model_async", lambda **_k: reply(text="HINT_OK"))

    assert js(monkeypatch, "--session", "hinted", "-p", "Reply with HINT_OK") == 0

    captured = capsys.readouterr()
    assert captured.out == "HINT_OK\n"
    _assert_continue_contains(_continue_args(captured.err), ["js", "--session", "hinted"])


def test_the_run_line_shows_on_stderr_only_while_debugging(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("JS_DEFAULT_AGENT", raising=False)
    monkeypatch.delenv("JS_SESSION", raising=False)
    monkeypatch.setattr(runtime.model_client, "stream_model_async", lambda **_k: reply(text="TRACE_OK"))
    run_line = msgs.RUN_LINE.text(fields="")

    for value, shown in (("on", True), ("off", False)):
        monkeypatch.setenv("JS_DEBUG", value)
        assert js(monkeypatch, "--no-save", "-p", "Reply with TRACE_OK") == 0
        captured = capsys.readouterr()
        assert captured.out == "TRACE_OK\n"
        assert (run_line in captured.err) is shown


def test_a_prompt_run_says_what_it_does_on_stderr_and_answers_on_stdout(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("JS_DEFAULT_AGENT", raising=False)
    monkeypatch.delenv("JS_SESSION", raising=False)
    for name in "ab":
        (tmp_path / f"{name}.txt").write_text("alpha\n")
    calls = []

    def respond(on_text, **_kwargs):
        calls.append(1)
        text = "I will read them both." if len(calls) == 1 else "They say alpha."
        on_text(text)
        reads = [(name, "read", json.dumps({"path": f"{name}.txt"})) for name in "ab"]
        return reply(*reads, text=text) if len(calls) == 1 else reply(text=text)

    monkeypatch.setattr(runtime.model_client, "stream_model_async", respond)
    assert js(monkeypatch, "--no-save", "--tools", "read", "-p", "what do they say") == 0
    captured = capsys.readouterr()
    assert captured.out == "They say alpha.\n"
    assert "I will read them both." in captured.err
    # The two reads are counted there too.
    assert re.search(r"\b2\b", captured.err)
    assert "They say alpha." not in captured.err


def test_js_prompt_mode_no_save_writes_no_session_or_latest(monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("JS_DEFAULT_AGENT", raising=False)
    monkeypatch.delenv("JS_SESSION", raising=False)

    def completion_stub(**kwargs):
        return reply(text="NO_SAVE_OK")

    monkeypatch.setattr(runtime.model_client, "stream_model_async", completion_stub)

    actual = js(monkeypatch, "--no-save", "-p", "Reply with NO_SAVE_OK")

    captured = capsys.readouterr()
    assert actual == 0
    assert captured.out == "NO_SAVE_OK\n"
    assert not (tmp_path / ".js" / "state" / "defaultagent" / "latest.json").exists()
    assert not list((tmp_path / ".js" / "var" / "sessions").rglob("session.jsonl"))


def test_empty_one_shot_reply_records_failed_statistics(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(runtime.model_client, "stream_model_async", lambda **kwargs: reply())
    path = tmp_path / "stats.json"

    assert js(monkeypatch, "--no-save", "--stats-json", str(path), "-p", "question") == 1
    row = json.loads(path.read_text(encoding="utf-8"))["turns"][0]

    assert row["ok"] is False
    assert row["error"]


# Agent drivers read this stderr line after a headless run as the signal that
# the next round cannot resume (docs/configuration-and-sessions.md).
# stderr is not a terminal here, so the line is plain: what a driver parses.
NO_SAVE_WARNING = msgs.NOT_SAVED_NO_RESUME.line(colour=False)


def test_js_pipe_modes_no_save_pass_save_false(monkeypatch, capsys):
    calls: list[dict] = []

    monkeypatch.setattr(prompt_run, "run", lambda prompt, **kwargs: calls.append({"prompt": prompt, **kwargs}) or 0)

    for argv in (["--no-save"], ["--no-save", "-p"], ["-n", "-p", "hi"]):
        monkeypatch.setattr(cli.sys, "stdin", io.TextIOWrapper(io.BytesIO(b"Reply with PIPE_NO_SAVE_OK")))
        assert cli.main(argv) == 0
        err = capsys.readouterr().err
        assert err.splitlines().count(NO_SAVE_WARNING) == 1
        assert err.endswith(f"{NO_SAVE_WARNING}\n")
    assert [call["save"] for call in calls] == [False] * 3
    assert [call["prompt"] for call in calls[:2]] == ["Reply with PIPE_NO_SAVE_OK"] * 2
    assert {"hi", "Reply with PIPE_NO_SAVE_OK"} <= set(calls[2]["prompt"].splitlines())


def test_no_save_warning_is_only_for_a_headless_no_save_run(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("JS_DEFAULT_AGENT", raising=False)
    monkeypatch.delenv("JS_SESSION", raising=False)
    monkeypatch.setattr(prompt_run, "run", lambda prompt, **kwargs: 0)
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    stub_screen(monkeypatch, [])

    assert cli.main(["-p", "hi"]) == 0
    assert NO_SAVE_WARNING not in capsys.readouterr().err
    assert cli.main(["-n"]) == 0
    assert NO_SAVE_WARNING not in capsys.readouterr().err


def test_clustered_short_booleans_parse_with_prompt(monkeypatch):
    calls: list[dict] = []

    def run_prompt_stub(prompt, model=None, debug=False, debug_file=None, agent=None, session=None, save=True,
                        reasoning=None, maxout=None, extras=None, **_kwargs):
        calls.append(
            {
                "prompt": prompt,
                "model": model,
                "debug": debug,
                "agent": agent,
                "session": session,
                "save": save,
            }
        )
        return 0

    monkeypatch.setattr(prompt_run, "run", run_prompt_stub)

    actual = cli.main(["-nd", "-p", "hi"])

    assert actual == 0
    assert calls == [
        {
            "prompt": "hi",
            "model": None,
            "debug": False,
            "agent": None,
            "session": None,
            "save": False,
        }
    ]


def test_prompt_mode_auto_compact_uses_model_override_for_same(monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("JS_DEFAULT_AGENT", raising=False)
    monkeypatch.delenv("JS_SESSION", raising=False)
    seen: list[str] = []

    def run_turn_stub(cfg, system, messages, telemetry, **kwargs):
        monkeypatch.setattr(cli.runtime.T.STOCK_CONTEXT, "context_budget_state", CountedTokens(120_000))
        messages.insert(0, {"role": "user", "content": "previous history " * 200})
        messages.append({"role": "assistant", "content": "PROMPT_COMPACT_OK"})

    def compact_stub(cfg, system, messages, *, forced=False, **kwargs):
        seen.append(cfg.model)
        return msgs.COMPACTED.said(keep_from=1, total=2, model="fixture")

    monkeypatch.setattr(cli.runtime, "run_turn_async", turn_stub(run_turn_stub))
    monkeypatch.setattr(cli.compaction, "compact_now", AsyncMock(side_effect=compact_stub))
    monkeypatch.setattr(context_window, "resolve_context_window", lambda _model, _provider, _base_url=None: 150_000)

    actual = js(monkeypatch, "--model", "flag-model", "--extra", "COMPACTION_AUTO=on",
                "--extra", "COMPACTION_KEEP_RECENT_TOKENS=1", "-p", "hi")

    assert actual == 0
    assert "PROMPT_COMPACT_OK" in capsys.readouterr().out
    assert seen == ["flag-model"]


def test_cli_refresh_model_catalog_flag_exits_after_forced_refresh(monkeypatch):
    seen: list[str] = []

    def refresh_stub() -> bool:
        seen.append("forced")
        return True

    monkeypatch.setattr(model_metadata, "force_refresh_model_catalog", refresh_stub)
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)

    actual = cli.main(["--refresh-model-catalog"])

    assert actual == 0
    assert seen == ["forced"]


def test_prompt_mode_reasoning_and_max_out_flags_beat_the_agent_and_the_environment(monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("JS_REASONING", "high")
    monkeypatch.setenv("JS_OUTPUT_TOKENS_MAX", "98")
    agent = tmp_path / ".js" / "etc" / "agents" / "knobs"
    agent.mkdir(parents=True)
    (agent / "01-prompt.md").write_text("SYSTEM\n", encoding="utf-8")
    (agent / "agent.yaml").write_text("reasoning: high\nmax_tokens: 99\ntools: []\n", encoding="utf-8")
    seen: dict[str, object] = {}

    def completion_stub(**kwargs):
        seen["reasoning_effort"] = kwargs["reasoning_effort"]
        seen["max_output_tokens"] = kwargs["max_output_tokens"]
        return reply(text="KNOBS_OK")

    monkeypatch.setattr(runtime.model_client, "stream_model_async", completion_stub)

    actual = js(monkeypatch, "-a", "knobs", "--reasoning", "off", "--max-out", "321", "-p", "hi")

    assert actual == 0
    assert capsys.readouterr().out.splitlines()[0] == "KNOBS_OK"
    assert seen == {"reasoning_effort": "off", "max_output_tokens": 321}


def test_warn_missing_binaries_once_per_binary(monkeypatch, capsys):
    monkeypatch.setattr(cli, "resolve_binary", lambda name: None if name in {"rg", "fd"} else f"/bin/{name}")
    cli.reset_warnings()

    def missing_named():
        assert js(monkeypatch, "--commit", "--compact", "some-session") == 2
        lines = capsys.readouterr().err.splitlines()
        return sorted(name for name in ("rg", "fd", "bat", "fzf") for line in lines if name in line.split())

    # One line per missing binary, across both runs.
    assert missing_named() == ["fd", "rg"]
    assert missing_named() == []
    cli.reset_warnings()


def test_prompt_mode_missing_agent_fails_before_the_provider(monkeypatch, tmp_path, capsys):
    """Finding 55: a nonexistent agent id names the agent and the global agents
    dir where one is created, not the raw missing prompts directory."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("JS_DEFAULT_AGENT", raising=False)
    monkeypatch.delenv("JS_SESSION", raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(runtime.model_client, "stream_model_async", lambda **_k: pytest.fail("provider reached"))

    assert js(monkeypatch, "--agent", "ghostagent", "-p", "hi") == 2

    err = capsys.readouterr().err
    assert "ghostagent" in err
    assert str(tmp_path / ".js" / "etc" / "agents") in err


def test_prompt_mode_invalid_reasoning_errors_cleanly_before_provider(monkeypatch, tmp_path, capsys):
    """`--reasoning` takes one word; anything else is rc 2 naming it, before
    the provider is reached."""
    def explode(**kwargs):
        raise AssertionError("provider must not be reached for an invalid --reasoning")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(runtime.model_client, "stream_model_async", explode)

    assert js(monkeypatch, "--reasoning", "very default", "-p", "hi") == 2

    assert "very default" in capsys.readouterr().err


def test_bench_mode_invalid_reasoning_errors_cleanly(monkeypatch, tmp_path):
    """The bench loop validates --reasoning up front too."""
    monkeypatch.setenv("HOME", str(tmp_path))
    actual = bench.run_bench(
        "someagent", model=None, reasoning="not one", maxout=None, quiet=True,
        sources=InvocationSources(),
        stats_json=None, stats_csv=None,
    )
    assert actual == 2


def test_offline_compact_model_flag_overrides_same_model(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    session_dir = session_store.folder_for(Path.cwd())
    session_dir.mkdir(parents=True)
    session_file = session_dir / "compact-session" / "session.jsonl"
    cli.M.append_message(session_file, {"role": "user", "content": "old"})
    seen: list[str] = []

    def compact_stub(cfg, system, messages, *, model=None, focus="", forced=False, **kwargs):
        seen.append(model or compaction_settings.get_model(cfg))
        return msgs.COMPACTED.said(keep_from=1, total=2, model="fixture")

    monkeypatch.setattr(cli.compaction, "compact_now", AsyncMock(side_effect=compact_stub))

    actual = cli.main(["--compact", "compact-session", "--model", "compact-model"])

    assert actual == 0
    assert seen == ["compact-model"]


def test_commit_mode_defaults_to_cwd_and_uses_prompt_as_operator_context(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    calls: list[dict] = []

    def run_prompt_stub(prompt, **kwargs):
        calls.append({"prompt": prompt, **kwargs})
        return 0

    monkeypatch.setattr(prompt_run, "run", run_prompt_stub)

    actual = cli.main(["--commit", "-p", "almost all housekeeping tasks", "-n"])

    assert actual == 0
    prompt = calls[0]["prompt"]
    # The command it stages with, on the target directory.
    assert f"js.commit_helper -C {shlex.quote(str(tmp_path))} stage " in prompt
    assert msgs.SURVEY_HEADING.text(repo=tmp_path.resolve()) in prompt
    assert "almost all housekeeping tasks" in prompt
    assert calls[0]["agent"] == "util/commit"
    assert calls[0]["save"] is False
    assert calls[0]["resume_prefix"] == f"js --commit {tmp_path}"


def test_commit_mode_accepts_target_dir_and_pipe_context(monkeypatch, tmp_path):
    target = tmp_path / "project"
    target.mkdir()
    calls: list[dict] = []

    def run_prompt_stub(prompt, **kwargs):
        calls.append({"prompt": prompt, **kwargs})
        return 0

    monkeypatch.setattr(prompt_run, "run", run_prompt_stub)
    monkeypatch.setattr(cli.sys, "stdin", io.TextIOWrapper(io.BytesIO(b"mostly docs cleanup\n")))

    actual = cli.main(["--commit", str(target), "-p", "-"])

    assert actual == 0
    prompt = calls[0]["prompt"]
    assert f"js.commit_helper -C {shlex.quote(str(target))} stage " in prompt
    assert "mostly docs cleanup" in prompt
    assert calls[0]["agent"] == "util/commit"


def test_commit_mode_rejects_agent_override_and_missing_target(monkeypatch, tmp_path):
    missing = tmp_path / "missing"
    monkeypatch.setattr(prompt_run, "run", lambda *a, **k: pytest.fail("ran the commit agent"))
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)

    assert cli.main(["--commit", "--agent", "autocoder"]) == 2
    assert cli.main(["--commit", str(missing)]) == 2


def test_resumed_prompt_model_override_is_used_and_preserved_in_continue_hint(monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("JS_DEFAULT_AGENT", raising=False)
    monkeypatch.delenv("JS_SESSION", raising=False)
    session_dir = session_store.folder_for(Path.cwd())
    session_dir.mkdir(parents=True)
    session_file = session_dir / "resume-model" / "session.jsonl"
    cli.M.append_message(session_file, {"role": "user", "content": "old"})
    seen: list[str | None] = []

    def run_turn_stub(cfg, system, messages, telemetry, **kwargs):
        seen.append(cfg.model)
        messages.append({"role": "assistant", "content": "RESUME_MODEL_OK"})

    monkeypatch.setattr(cli.runtime, "run_turn_async", turn_stub(run_turn_stub))

    actual = js(monkeypatch, "--session", "resume-model", "--model", "resume-model-override", "-p", "continue")

    err = capsys.readouterr().err
    assert actual == 0
    assert seen == ["resume-model-override"]
    _assert_continue_contains(_continue_args(err), ["js", "--model", "resume-model-override", "--session", "resume-model"])


def test_short_session_and_agent_aliases_parse(monkeypatch):
    calls: list[dict] = []
    monkeypatch.setattr(prompt_run, "run", lambda prompt, **kwargs: calls.append(kwargs) or 0)

    assert cli.main(["-a", "scoped", "-s", "short-session", "-p", "hi"]) == 0
    assert (calls[0]["agent"], calls[0]["session"]) == ("scoped", "short-session")


def test_a_session_run_under_an_agent_names_it_in_the_hint(monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("JS_DEFAULT_AGENT", raising=False)
    monkeypatch.delenv("JS_SESSION", raising=False)
    # Sessions are filed by start directory, not by agent: the name finds the
    # session whatever agent runs it.
    folder = session_store.folder_for(Path.cwd())
    folder.mkdir(parents=True)
    scoped_session = folder / "scoped-session" / "session.jsonl"
    cli.M.append_message(scoped_session, {"role": "user", "content": "scoped old"})
    cli.M.append_message(scoped_session, {"role": "assistant", "content": "old reply"})
    loaded_prompt_dirs = []
    agent_dir = tmp_path / ".js" / "etc" / "agents" / "scoped"
    agent_dir.mkdir(parents=True)

    def completion_stub(**kwargs):
        return reply(text="SCOPED_SESSION_OK")

    def load_prompt_spec_stub(prompts_dir, **_):
        loaded_prompt_dirs.append(prompts_dir)
        return cli.P.PromptSpec(system="SYSTEM\n", tool_selectors=())

    monkeypatch.setattr(cli.P, "load_prompt_spec", load_prompt_spec_stub)
    monkeypatch.setattr(runtime.model_client, "stream_model_async", completion_stub)

    actual = js(monkeypatch, "--agent", "scoped", "--session", "scoped-session", "-p", "Reply with SCOPED_SESSION_OK")

    err = capsys.readouterr().err
    assert actual == 0
    # The resume hint must name the agent: an agent-less `js --session ...`
    # runs the `agent` setting and would continue the session under it.
    _assert_continue_contains(_continue_args(err), ["js", "--agent", "scoped", "--session", "scoped-session"])
    assert all(path.name == "scoped" for path in loaded_prompt_dirs[0])
    assert load_replay_messages(scoped_session) == [
        {"role": "user", "content": "scoped old"},
        {"role": "assistant", "content": "old reply"},
        {"role": "user", "content": "Reply with SCOPED_SESSION_OK"},
        {"role": "assistant", "content": "SCOPED_SESSION_OK"},
    ]


def _auto_compact_cfg(tmp_path, *, compact: dict | None = None) -> Config:
    # Headroom 0 keeps these threshold tests on raw-window math, so the
    # synthetic 100-token window still means "80 tokens == 80% full"; the
    # headroom itself is covered separately below. The switch and the thresholds
    # are set here, so the tests hold whatever js ships.
    return config(tmp_path, {
        "COMPACTION_AUTO": True,
        "COMPACTION_HEADROOM_TOKENS": 0, "COMPACTION_KEEP_RECENT_TOKENS": 1,
        "COMPACTION_WARN_AT": 0.5, "COMPACTION_START_AT": 0.8, "COMPACTION_FORCE_AT": 0.9,
        "COMPACTION_CONSECUTIVE_MAX": 2,
        **({"CONTEXT_SIZE": 100} if not (compact or {}).get("CONTEXT_SIZE_UNKNOWN") else {}), **(compact or {}),
    })


def _auto_compact(cfg: Config, state: ReplState) -> None:
    """The check a run makes between turns: compact when the context is full enough."""
    owning_loop.run_owning_loop(conversation.maybe_auto_compact_async(cfg, state))


def _auto_state(cfg: Config) -> ReplState:
    """A history with an earlier exchange before the current message, so there is something to summarize."""
    return ReplState(system="SYSTEM", messages=[
        {"role": "user", "content": "previous history " * 200},
        {"role": "assistant", "content": "previous answer"},
        {"role": "user", "content": "hi"},
    ], settings=cfg.settings)


def test_auto_compact_ineligible_history_remains_silent(monkeypatch, tmp_path, capsys):
    compact = AsyncMock(side_effect=AssertionError("a history with nothing to summarize is left alone"))
    monkeypatch.setattr(cli.compaction, "compact_now", compact)
    monkeypatch.setattr(cli.runtime.T.STOCK_CONTEXT, "context_budget_state", CountedTokens(95))
    cfg = _auto_compact_cfg(tmp_path)
    state = _auto_state(cfg)
    state.messages[:] = [{"role": "user", "content": "hi"}]
    _auto_compact(cfg, state)
    assert compact.await_count == 0
    assert capsys.readouterr().out == ""


def test_auto_compact_noops_when_disabled_or_paused(monkeypatch, tmp_path, capsys):
    calls: list[dict] = []
    monkeypatch.setattr(cli.runtime.T.STOCK_CONTEXT, "context_budget_state", CountedTokens(95))
    monkeypatch.setattr(cli.compaction, "compact_now", AsyncMock(side_effect=lambda *a, **kw: calls.append(kw) or msgs.COMPACTED.said(keep_from=1, total=2, model="fixture")))

    disabled = _auto_compact_cfg(tmp_path, compact={"COMPACTION_AUTO": False})
    _auto_compact(disabled, _auto_state(disabled))
    cfg = _auto_compact_cfg(tmp_path)
    paused_state = _auto_state(cfg)
    paused_state.auto_compact.paused = True
    _auto_compact(cfg, paused_state)

    assert calls == []
    assert capsys.readouterr().out == ""


def test_auto_compact_notifies_once_at_threshold_and_resets_below(monkeypatch, tmp_path, capsys):
    calls: list[dict] = []
    monkeypatch.setattr(cli.compaction, "compact_now", AsyncMock(side_effect=lambda *a, **kw: calls.append(kw) or msgs.COMPACTED.said(keep_from=1, total=2, model="fixture")))
    cfg = _auto_compact_cfg(tmp_path)
    state = _auto_state(cfg)
    armed = msgs.AUTO_COMPACT_ARMED.line(colour=False, fullness=0.5, start=0.8)

    monkeypatch.setattr(cli.runtime.T.STOCK_CONTEXT, "context_budget_state", CountedTokens(49))
    _auto_compact(cfg, state)
    assert capsys.readouterr().out == ""

    monkeypatch.setattr(cli.runtime.T.STOCK_CONTEXT, "context_budget_state", CountedTokens(50))
    _auto_compact(cfg, state)
    first = capsys.readouterr().out
    _auto_compact(cfg, state)
    second = capsys.readouterr().out
    assert armed in first
    assert second == ""
    assert calls == []

    monkeypatch.setattr(cli.runtime.T.STOCK_CONTEXT, "context_budget_state", CountedTokens(40))
    _auto_compact(cfg, state)
    assert state.auto_compact.notified is False
    monkeypatch.setattr(cli.runtime.T.STOCK_CONTEXT, "context_budget_state", CountedTokens(50))
    _auto_compact(cfg, state)
    assert armed in capsys.readouterr().out


def test_auto_compact_uses_active_model_for_same(monkeypatch, tmp_path):
    seen: list[str] = []

    def compact_stub(cfg, system, messages, *, forced=False, **kwargs):
        seen.append(cfg.model)
        return msgs.COMPACTED.said(keep_from=1, total=2, model="fixture")

    monkeypatch.setattr(cli.runtime.T.STOCK_CONTEXT, "context_budget_state", CountedTokens(80))
    monkeypatch.setattr(cli.compaction, "compact_now", AsyncMock(side_effect=compact_stub))
    cfg = _auto_compact_cfg(tmp_path)
    state = _auto_state(cfg)
    state.typed = (Ask("/model command", model="active-model"),)

    _auto_compact(cfg, state)

    assert seen == ["active-model"]


def test_auto_compact_triggers_at_80_and_forces_at_90(monkeypatch, tmp_path):
    calls: list[dict] = []

    def compact_stub(cfg, system, messages, *, forced=False, **kwargs):
        calls.append({"forced": forced, "system": system, "messages": messages})
        return msgs.COMPACTED.said(keep_from=1, total=2, model="fixture")

    monkeypatch.setattr(cli.compaction, "compact_now", AsyncMock(side_effect=compact_stub))
    cfg = _auto_compact_cfg(tmp_path)

    monkeypatch.setattr(cli.runtime.T.STOCK_CONTEXT, "context_budget_state", CountedTokens(80))
    _auto_compact(cfg, _auto_state(cfg))
    monkeypatch.setattr(cli.runtime.T.STOCK_CONTEXT, "context_budget_state", CountedTokens(90))
    _auto_compact(cfg, _auto_state(cfg))

    assert [call["forced"] for call in calls] == [False, True]


def test_auto_compact_measures_fullness_after_truncated_replies(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(cli.compaction, "compact_now", AsyncMock(side_effect=lambda *a, **kw: calls.append(kw) or msgs.COMPACTED.said(keep_from=1, total=2, model="fixture")))
    monkeypatch.setattr(cli.runtime.T.STOCK_CONTEXT, "context_budget_state", CountedTokens(10))
    monkeypatch.setattr(cli.runtime.T.STOCK_CONTEXT, "last_incomplete_reason", "max_output_tokens", raising=False)
    cfg = _auto_compact_cfg(tmp_path)
    state = _auto_state(cfg)
    for _ in range(3):
        _auto_compact(cfg, state)
    assert calls == []
    monkeypatch.setattr(cli.runtime.T.STOCK_CONTEXT, "context_budget_state", CountedTokens(95))
    _auto_compact(cfg, state)
    assert len(calls) == 1
    assert calls[0]["forced"] is True


def test_auto_compact_pauses_after_two_consecutive_fires_and_resets_below_trigger(monkeypatch, tmp_path, capsys):
    calls: list[dict] = []
    monkeypatch.setattr(cli.compaction, "compact_now", AsyncMock(side_effect=lambda *a, **kw: calls.append(kw) or msgs.COMPACTED.said(keep_from=1, total=2, model="fixture")))
    cfg = _auto_compact_cfg(tmp_path)
    state = _auto_state(cfg)

    monkeypatch.setattr(cli.runtime.T.STOCK_CONTEXT, "context_budget_state", CountedTokens(80))
    _auto_compact(cfg, state)
    assert state.auto_compact.consecutive == 1
    assert state.auto_compact.paused is False
    monkeypatch.setattr(cli.runtime.T.STOCK_CONTEXT, "context_budget_state", CountedTokens(80))
    _auto_compact(cfg, state)
    assert state.auto_compact.consecutive == 2
    assert state.auto_compact.paused is True
    _auto_compact(cfg, state)
    assert len(calls) == 2

    monkeypatch.setattr(cli.runtime.T.STOCK_CONTEXT, "context_budget_state", CountedTokens(79))
    _auto_compact(cfg, state)
    assert state.auto_compact.consecutive == 0
    assert state.auto_compact.paused is False
    monkeypatch.setattr(cli.runtime.T.STOCK_CONTEXT, "context_budget_state", CountedTokens(80))
    _auto_compact(cfg, state)
    assert len(calls) == 3


def test_auto_compact_invalid_numeric_config_falls_back_to_defaults(monkeypatch, tmp_path, capsys):
    calls: list[dict] = []
    monkeypatch.setattr(cli.compaction, "compact_now", AsyncMock(side_effect=lambda *a, **kw: calls.append(kw) or msgs.COMPACTED.said(keep_from=1, total=2, model="fixture")))

    at_start = math.ceil(131072 * settings.default_value("COMPACTION_START_AT"))  # of the mocked metadata window

    for compact in (
        {
            "CONTEXT_SIZE": "not-an-int",
            "COMPACTION_WARN_AT": "not-a-float",
            "COMPACTION_START_AT": "not-a-float",
            "COMPACTION_FORCE_AT": "not-a-float",
        },
        {
            "CONTEXT_SIZE": True,
            "COMPACTION_WARN_AT": True,
            "COMPACTION_START_AT": True,
            "COMPACTION_FORCE_AT": True,
        },
    ):
        cfg = _auto_compact_cfg(tmp_path, compact=compact)
        monkeypatch.setattr(context_window, "resolve_context_window", lambda _model, _provider, _base_url=None: 131072)
        monkeypatch.setattr(cli.runtime.T.STOCK_CONTEXT, "context_budget_state", CountedTokens(at_start))
        _auto_compact(cfg, _auto_state(cfg))

    assert len(calls) == 2
    assert [call["forced"] for call in calls] == [False, False]
    completed = msgs.COMPACTED.line(colour=False, keep_from=1, total=2, model="fixture")
    assert capsys.readouterr().out.count(completed) == 2


def test_auto_compact_string_false_values_disable_auto(monkeypatch, tmp_path, capsys):
    calls: list[dict] = []
    monkeypatch.setattr(cli.runtime.T.STOCK_CONTEXT, "context_budget_state", CountedTokens(95))
    monkeypatch.setattr(cli.compaction, "compact_now", AsyncMock(side_effect=lambda *a, **kw: calls.append(kw) or msgs.COMPACTED.said(keep_from=1, total=2, model="fixture")))

    for raw in ("false", "0", "off", "no"):
        cfg = _auto_compact_cfg(tmp_path, compact={"COMPACTION_AUTO": raw})
        _auto_compact(cfg, _auto_state(cfg))

    assert calls == []
    assert capsys.readouterr().out == ""


def test_dash_C_rejects_missing_dir(monkeypatch, tmp_path):
    monkeypatch.setattr(prompt_run, "run", lambda *a, **k: pytest.fail("ran the prompt"))
    assert cli.main(["-C", str(tmp_path / "nope"), "-p", "hi"]) == 2


def test_auto_compact_fullness_excludes_output_reserve_and_buffer(monkeypatch, tmp_path, capsys):
    # 100k window, 8k reserved for the reply, 4k compaction buffer -> 88k of
    # addressable input. 79k is 79% of the raw window (under the 0.80 trigger)
    # but ~90% of what can actually be filled, so compaction must fire. Before
    # this, the between-turn trigger measured against the raw window and
    # disagreed with the in-turn budget check.
    calls: list[dict] = []
    monkeypatch.setattr(cli.compaction, "compact_now", AsyncMock(side_effect=lambda *a, **kw: calls.append(kw) or msgs.COMPACTED.said(keep_from=1, total=2, model="fixture")))
    cfg = _auto_compact_cfg(
        tmp_path,
        compact={"CONTEXT_SIZE": 100_000, "COMPACTION_HEADROOM_TOKENS": 4_000},
    )
    cfg = replace(cfg, max_output_tokens=8_000)

    monkeypatch.setattr(cli.runtime.T.STOCK_CONTEXT, "context_budget_state", CountedTokens(79_000))
    _auto_compact(cfg, _auto_state(cfg))

    assert len(calls) == 1
    assert calls[0]["forced"] is False
    completed = msgs.COMPACTED.line(colour=False, keep_from=1, total=2, model="fixture")
    assert capsys.readouterr().out.count(completed) == 1


def test_reply_reserve_cap_is_configurable(monkeypatch, tmp_path, capsys):
    calls: list[dict] = []
    monkeypatch.setattr(cli.compaction, "compact_now", AsyncMock(side_effect=lambda *a, **kw: calls.append(kw) or msgs.COMPACTED.said(keep_from=1, total=2, model="fixture")))
    cfg = _auto_compact_cfg(
        tmp_path,
        compact={
            "CONTEXT_SIZE": 370_000,
            "COMPACTION_HEADROOM_TOKENS": 4_096,
            "COMPACTION_REPLY_RESERVE_TOKENS": 128_000,
        },
    )
    cfg = replace(cfg, max_output_tokens=128_000)

    monkeypatch.setattr(cli.runtime.T.STOCK_CONTEXT, "context_budget_state", CountedTokens(260_000))
    _auto_compact(cfg, _auto_state(cfg))

    # Same 260k now measured against 237,904 -> over 100%, compaction fires.
    assert len(calls) == 1


def test_context_window_fallback_only_applies_when_the_model_is_unknown(monkeypatch, tmp_path, capsys):
    # Known model: metadata wins, the fallback is ignored entirely.
    calls: list[dict] = []
    monkeypatch.setattr(cli.compaction, "compact_now", AsyncMock(side_effect=lambda *a, **kw: calls.append(kw) or msgs.COMPACTED.said(keep_from=1, total=2, model="fixture")))
    monkeypatch.setattr(context_window, "resolve_context_window", lambda *a, **kw: 1_050_000)
    cfg = _auto_compact_cfg(
        tmp_path,
        compact={"CONTEXT_SIZE_UNKNOWN": 370_000, "COMPACTION_HEADROOM_TOKENS": 4_096},
    )
    cfg = replace(cfg, max_output_tokens=128_000)
    # 300k is 81% of a 370k pin but 29% of the real 1.05M window.
    monkeypatch.setattr(cli.runtime.T.STOCK_CONTEXT, "context_budget_state", CountedTokens(300_000))
    _auto_compact(cfg, _auto_state(cfg))
    assert calls == []

    # Unknown model: nothing to resolve, so the fallback is what we measure by.
    monkeypatch.setattr(context_window, "resolve_context_window", lambda *a, **kw: None)
    _auto_compact(cfg, _auto_state(cfg))
    assert len(calls) == 1


def test_context_window_override_beats_catalog_for_a_specific_surface():
    # A provider/model override wins over both the catalog row and a
    # provider-agnostic override for the same model id.
    try:
        context_window.set_context_window_overrides({
            "openai/gpt-5.6-sol": 370_000,
            "gpt-5.6-sol": 999_000,
        })
        assert context_window.resolve_context_window("gpt-5.6-sol", "openai", None) == 370_000
        assert context_window.resolve_context_window("gpt-5.6-sol", "openrouter", None) == 999_000
        # Untouched models still come from the catalog.
        assert context_window.resolve_context_window("gpt-5.6-terra", "openai", None) != 370_000
    finally:
        context_window.set_context_window_overrides(None)


def test_context_window_overrides_ignore_junk_entries():
    try:
        context_window.set_context_window_overrides({"a/b": "nope", "c/d": 0, "e/f": -5, "g/h": "7000"})
        assert context_window.resolve_context_window("b", "a", None) is None
        assert context_window.resolve_context_window("d", "c", None) is None
        assert context_window.resolve_context_window("f", "e", None) is None
        assert context_window.resolve_context_window("h", "g", None) == 7000
    finally:
        context_window.set_context_window_overrides(None)


def test_context_window_overrides_rebuild_dotted_model_ids():
    # `set CONTEXT_SIZE_PER_MODEL.openai/gpt-5.6-sol 370000`
    # splits on every dot, so the loader must rejoin the id.
    try:
        context_window.set_context_window_overrides(
            {"openai/gpt-5": {"6-sol": 370_000, "6-terra": 370_000}}
        )
        assert context_window.resolve_context_window("gpt-5.6-sol", "openai", None) == 370_000
        assert context_window.resolve_context_window("gpt-5.6-terra", "openai", None) == 370_000
    finally:
        context_window.set_context_window_overrides(None)


def test_model_context_window_overrides_the_catalog_for_the_active_model(tmp_path):
    # The single-model form, symmetric with OUTPUT_TOKENS_MAX.
    cfg = _auto_compact_cfg(tmp_path)
    cfg = replace(cfg, model="gpt-5.6-sol", provider_id="openai", model_context_window=370_000)
    try:
        context_window.install_context_window_overrides(cfg)
        assert context_window.resolve_context_window("gpt-5.6-sol", "openai", None) == 370_000
        # Scoped to the model it names; a sibling still comes from the catalog.
        assert context_window.resolve_context_window("gpt-5.6-terra", "openai", None) != 370_000
    finally:
        context_window.set_context_window_overrides(None)


def test_model_context_window_beats_the_multi_model_map(tmp_path):
    cfg = _auto_compact_cfg(tmp_path)
    cfg = replace(cfg, model="gpt-5.6-sol", provider_id="openai", model_context_window=370_000)
    cfg.settings["CONTEXT_SIZE_PER_MODEL"] = {"openai/gpt-5": {"6-sol": 900_000}}
    try:
        context_window.install_context_window_overrides(cfg)
        assert context_window.resolve_context_window("gpt-5.6-sol", "openai", None) == 370_000
    finally:
        context_window.set_context_window_overrides(None)


def test_named_sessions_append_stably(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("JS_DEFAULT_AGENT", raising=False)
    monkeypatch.delenv("JS_SESSION", raising=False)
    monkeypatch.setattr(runtime.model_client, "stream_model_async", lambda **_kwargs: reply(text="OK"))

    assert js(monkeypatch, "--session", "caller-nested", "--quiet", "-p", "first") == 0
    assert js(monkeypatch, "--session", "caller-nested", "--quiet", "-p", "second") == 0
    nested = session_store.folder_for(tmp_path) / "caller-nested" / "session.jsonl"
    assert [message["content"] for message in load_replay_messages(nested)] == ["first", "OK", "second", "OK"]


def test_generated_prompt_emits_machine_session_metadata_even_when_quiet(monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("JS_SESSION", raising=False)
    monkeypatch.setattr(runtime.model_client, "stream_model_async", lambda **_kwargs: reply(text="ANSWER"))

    assert js(monkeypatch, "--quiet", "-p", "hello") == 0

    captured = capsys.readouterr()
    machine_lines = [json.loads(line) for line in captured.err.splitlines() if line.startswith("{")]
    assert captured.out == "ANSWER\n"
    assert len(machine_lines) == 1
    metadata = machine_lines[0]["js_session"]
    assert metadata["agent"] == "defaultagent"
    assert Path(metadata["path"]).is_absolute()
    assert Path(metadata["path"]).parent.name == metadata["session_id"]


def test_list_json_covers_nested_records_without_config(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    old = session_store.folder_for(tmp_path / "old") / "legacy" / "session.jsonl"
    nested = session_store.folder_for(tmp_path) / "caller-nested" / "session.jsonl"
    old.parent.mkdir(parents=True)
    old.write_text('{"role":"user","content":"old"}\n', encoding="utf-8")
    cli.M.append_message(nested, {"role": "user", "content": "new"})
    from js.session_catalog import record_session_start
    record_session_start(nested, cwd=tmp_path, caller_key="job-key", job_id=9, agent="agent")
    monkeypatch.setattr(run_assembly, "from_env", lambda *_args, **_kwargs: pytest.fail("list loaded config"))

    assert listings.print_session_list() == 0
    records = json.loads(capsys.readouterr().out)
    assert {(item["agent"], item["name"]) for item in records} == {
        (None, "legacy"),
        ("agent", "caller-nested"),
    }
    assert next(item for item in records if item["name"] == "legacy")["user_turns"] == 1
    nested_record = next(item for item in records if item["name"] == "caller-nested")
    assert (nested_record["caller_key"], nested_record["job_id"]) == ("job-key", 9)
    assert nested_record["cwd"] == str(tmp_path)
    expected_fields = {"agent", "name", "folder", "path", "mtime", "size", "user_turns", "in_flight", "archived",
                       "cwd", "caller_key", "job_id", "model", "mode", "title"}
    assert all(set(item) == expected_fields for item in records)


def test_list_is_newest_first_across_folders(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    now = int(time.time()) // 60 * 60
    # Folder order is a, b; time order is b-new, a-mid, b-old.
    for folder, name, age in (("a", "a-mid", 120), ("b", "b-old", 180), ("b", "b-new", 60)):
        path = session_store.folder_for(tmp_path / folder) / name / "session.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{"role":"user","content":"hi"}\n', encoding="utf-8")
        os.utime(path, (now - age, now - age))

    assert listings.print_session_list() == 0
    records = json.loads(capsys.readouterr().out)
    assert [item["name"] for item in records] == ["b-new", "a-mid", "b-old"]


def test_list_flag_prints_the_session_list(monkeypatch):
    calls: list[bool] = []
    monkeypatch.setattr(listings, "print_session_list", lambda: calls.append(True) or 0)

    assert cli.main(["--list-sessions", "--json"]) == 0
    assert calls == [True]


def test_list_reports_subprocess_session_live_only_while_process_alive(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    session = tmp_path / ".js" / "var" / "sessions" / "-agent" / "open" / "session.jsonl"
    session.parent.mkdir(parents=True)
    session.touch()
    ready = tmp_path / "ready"
    code = (
        "import sys,time\n"
        "from pathlib import Path\n"
        "from js.session_catalog import acquire_session\n"
        "lease = acquire_session(Path(sys.argv[1]))\n"
        "Path(sys.argv[2]).touch()\n"
        "time.sleep(30)\n"
    )
    process = subprocess.Popen([sys.executable, "-c", code, str(session), str(ready)])
    try:
        deadline = time.monotonic() + 5
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert ready.exists()
        assert listings.print_session_list() == 0
        assert json.loads(capsys.readouterr().out)[0]["in_flight"] is True
    finally:
        process.terminate()
        process.wait(timeout=5)

    assert listings.print_session_list() == 0
    assert json.loads(capsys.readouterr().out)[0]["in_flight"] is False


def test_json_is_scoped_to_list(monkeypatch):
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    assert cli.main(["--json"]) == 2
    with pytest.raises(SystemExit):
        cli.main(["-s", "named", "--session-key", "key", "-p", "nope"])


@pytest.mark.parametrize("debug", [False, True])
@pytest.mark.parametrize("failure, status", [(KeyboardInterrupt, 130), (RuntimeError, 1)])
def test_prompt_failure_preserves_tool_work_and_resumes(monkeypatch, tmp_path, debug, failure, status):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    session = session_store.folder_for(Path.cwd()) / "interrupted" / "session.jsonl"
    user = {"role": "user", "content": "inspect tests"}
    exchange = [
        {"role": "assistant", "content": "checking", "tool_calls": [
            {"id": "read-1", "type": "function", "function": {
                "name": "read", "arguments": '{"path":"justfile"}',
            }},
            {"id": "read-2", "type": "function", "function": {
                "name": "read", "arguments": '{"path":"pyproject.toml"}',
            }},
        ]},
        {"role": "tool", "tool_call_id": "read-1", "name": "read", "content": "test recipe"},
    ]

    def interrupted(cfg, system, messages, telemetry, **kwargs):
        assert load_replay_messages(session) == [user]
        messages.extend(exchange)
        raise failure()

    monkeypatch.setattr(runtime, "run_turn_async", turn_stub(interrupted))
    debug_flag = ["--debug"] if debug else []
    assert js(monkeypatch, "--session", "interrupted", *debug_flag, "-p", "inspect tests") == status
    kept = load_replay_messages(session)
    assert kept[:3] == [user, *exchange]
    assert kept[3]["tool_call_id"] == "read-2"

    asked = []

    def resumed(cfg, system, messages, telemetry, **kwargs):
        assert messages[:-1] == kept
        asked.append(dict(messages[-1]))
        messages.append({"role": "assistant", "content": "finished"})

    monkeypatch.setattr(runtime, "run_turn_async", turn_stub(resumed))
    assert js(monkeypatch, "--session", "interrupted", "-p", "continue") == 0
    [resumed_user] = asked
    assert resumed_user["role"] == "user"
    assert "continue" in resumed_user["content"].splitlines()
    assert snippets.render("turn-cut-off") in resumed_user["content"]
    assert load_replay_messages(session) == [
        *kept, resumed_user,
        {"role": "assistant", "content": "finished"},
    ]


def test_prompt_interrupt_keeps_streamed_partial(monkeypatch, tmp_path):
    import asyncio

    async def interrupted(**kwargs):
        kwargs["on_text"]("partial answer")
        raise asyncio.CancelledError()

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(runtime.model_client, "stream_model_async", interrupted)
    assert js(monkeypatch, "--session", "partial", "-p", "explain") == 130
    session = session_store.folder_for(Path.cwd()) / "partial" / "session.jsonl"
    assert load_replay_messages(session) == [
        {"role": "user", "content": "explain"},
        {"role": "assistant", "content": "partial answer", "incomplete_reason": "cancelled"},
    ]


def test_prompt_interrupt_without_save(monkeypatch, tmp_path):
    def interrupted(*args, **kwargs):
        raise KeyboardInterrupt()

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(runtime, "run_turn_async", turn_stub(interrupted))
    assert js(monkeypatch, "--no-save", "-p", "explain") == 130
    assert not list((tmp_path / ".js/sessions").rglob("session.jsonl"))


def test_one_shot_model_override_sends_that_models_saved_sampling(monkeypatch, tmp_path):
    from js import logins

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(logins, "_CONFIG_DIR_OVERRIDE", tmp_path / "logins")
    logins.save_login(logins.Login(
        provider_id="testes", sdk_provider_id="openai", provider_base_url="http://localhost:8050/v1",
        provider_api_key="x", model_defaults={"a": {"TEMPERATURE": 0.2}, "b": {"TEMPERATURE": 0.9}}))
    monkeypatch.setenv("JS_MODEL", "testes/a")
    seen = {}

    def fake_run_turn(cfg, system, messages, telemetry, trace=False, tool_context=None, **kwargs):
        seen["sampling"] = kwargs.get("sampling")
        messages.append({"role": "assistant", "content": "ok"})

    monkeypatch.setattr(cli.runtime, "run_turn_async", turn_stub(fake_run_turn))
    monkeypatch.setattr(cli.M, "load_replay_messages", lambda _path: [])
    monkeypatch.setattr(conversation, "append_turn", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(conversation, "maybe_auto_compact_async", AsyncMock())

    assert js(monkeypatch, "--model", "testes/b", "-p", "foo") == 0
    assert seen["sampling"].temperature == 0.9


def test_bare_with_agent_is_refused_naming_both(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    seen = _capture_run_args(monkeypatch)

    with pytest.raises(SystemExit) as exc:
        cli.main(["--bare", "--agent", "defaultagent", "-p", "hi"])

    assert exc.value.code == 2
    assert "args" not in seen
    assert msgs.BARE_WITH_AGENT.text() in capsys.readouterr().err


@pytest.mark.parametrize("flag,dest", [
    ("--no-env", "no_env"),
    ("--no-local-config", "no_local_config"),
    ("--no-global-config", "no_global_config"),
])
def test_renamed_switches_parse(monkeypatch, tmp_path, flag, dest):
    monkeypatch.setenv("HOME", str(tmp_path))
    seen = _capture_run_args(monkeypatch)

    assert cli.main([flag, "-p", "hi"]) == 0
    assert getattr(seen["args"], dest) is True


@pytest.mark.parametrize("flag", ["--noenv", "--ignore-local", "--ignore-global", "--remove-if-fail"])
def test_removed_switches_are_unknown(monkeypatch, tmp_path, flag):
    monkeypatch.setenv("HOME", str(tmp_path))
    seen = _capture_run_args(monkeypatch)

    with pytest.raises(SystemExit) as exc:
        cli.main([flag, "-p", "hi"])

    assert exc.value.code == 2
    assert "args" not in seen


@pytest.mark.parametrize("argv,expected", [
    (["--you-are", "-p", "hi"], ""),
    (["--you-are", "Answer in one word.", "-p", "hi"], "Answer in one word."),
    (["-p", "hi"], None),
])
def test_you_are_takes_optional_text(monkeypatch, tmp_path, argv, expected):
    monkeypatch.setenv("HOME", str(tmp_path))
    seen = _capture_run_args(monkeypatch)

    assert cli.main(argv) == 0
    assert seen["args"].you_are == expected


@pytest.mark.parametrize("argv", [
    ["--no-tools", "--tools", "shell", "-p", "hi"],
    ["--with-tools", "shell", "-p", "hi"],
    ["--without-tools", "*", "-p", "hi"],
    ["--no-tools", "x", "-p", "hi"],
])
def test_tool_flags_refuse_what_they_cannot_read(monkeypatch, tmp_path, argv):
    monkeypatch.setenv("HOME", str(tmp_path))
    seen = _capture_run_args(monkeypatch)

    with pytest.raises(SystemExit) as exc:
        cli.main(argv)
    assert exc.value.code == 2
    assert "args" not in seen


def test_a_bad_tools_list_exits_2(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    seen = _capture_run_args(monkeypatch)

    assert cli.main(["--tools", "shell:weird", "-p", "hi"]) == 2
    assert "args" not in seen


def _session_metadata(path: Path) -> dict:
    for line in path.read_text(encoding="utf-8").splitlines():
        record = json.loads(line)
        if record.get("kind") == "session_metadata":
            return record
    raise AssertionError("no session metadata")


@pytest.mark.parametrize("agent,recorded", [(None, "none"), ("defaultagent", "defaultagent")])
def test_a_chat_session_records_chat_and_its_persona(monkeypatch, tmp_path, agent, recorded):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("JS_DEFAULT_AGENT", raising=False)
    monkeypatch.delenv("JS_SESSION", raising=False)
    monkeypatch.setattr(runtime.model_client, "stream_model_async", lambda **kwargs: reply(text="ok"))

    agent_flag = ["--agent", agent] if agent else []
    assert js(monkeypatch, "--chat", *agent_flag, "--session", "chatty", "-p", "hi") == 0

    record = _session_metadata(session_store.folder_for(Path.cwd()) / "chatty" / "session.jsonl")
    assert record["chat"] is True
    assert record["agent"] == recorded


def test_a_tools_session_records_no_chat(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("JS_DEFAULT_AGENT", raising=False)
    monkeypatch.delenv("JS_SESSION", raising=False)
    monkeypatch.setattr(runtime.model_client, "stream_model_async", lambda **kwargs: reply(text="ok"))

    assert js(monkeypatch, "--session", "tooly", "-p", "hi") == 0

    record = _session_metadata(session_store.folder_for(Path.cwd()) / "tooly" / "session.jsonl")
    assert "chat" not in record
    assert record["agent"] == "defaultagent"


@pytest.mark.parametrize("extra", [[], ["--you-are"], ["--chat"]])
def test_a_tools_entry_naming_no_tool_exits_2_before_any_request(monkeypatch, tmp_path, capsys, extra):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("JS_DEFAULT_AGENT", raising=False)
    monkeypatch.delenv("JS_SESSION", raising=False)
    requests = []
    monkeypatch.setattr(runtime.model_client, "stream_model_async",
                        lambda **kwargs: requests.append(kwargs) or reply(text="ok"))

    assert cli.main([*extra, "--tools", "read,nosuchtool", "-n", "-p", "hi"]) == 2
    assert requests == []
    assert "nosuchtool" in capsys.readouterr().err


@pytest.mark.parametrize("selection,sent", [
    ("*:ban, read", {"read"}),
    ("read shell:ban fs_*", {"read", "fs_search"}),
    ("read, fetch:lazy", {"read", "tool_discovery"}),
])
def test_tools_replaces_the_agents_tools_in_the_policy_grammar(monkeypatch, tmp_path, selection, sent):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("JS_DEFAULT_AGENT", raising=False)
    monkeypatch.delenv("JS_SESSION", raising=False)
    requests = []
    monkeypatch.setattr(runtime.model_client, "stream_model_async",
                        lambda **kwargs: requests.append(kwargs) or reply(text="ok"))

    assert cli.main(["--tools", selection, "--no-mcp", "-n", "-p", "hi"]) == 0
    assert {tool.name for tool in requests[0]["tools"]} == sent


@pytest.mark.parametrize("selection,sent", [
    # A list that says nothing of MCP has every server, through tool_discovery.
    ("read", {"read", "tool_discovery"}),
    ("jev:eager", {"jev", "tool_discovery"}),
    ("read, shell, kernel", {"read", "shell", "kernel", "tool_discovery"}),
    ("read, mcp:lazy", {"read", "tool_discovery"}),
    ("read, files", {"read", "tool_discovery"}),
    ("read, files__write:ban", {"read", "tool_discovery"}),
    # A ban takes them away, and tool_discovery with them.
    ("read, mcp:ban", {"read"}),
    ("*:ban, read", {"read"}),
    ("read, files:ban", {"read"}),
    ("read, files__*:ban", {"read"}),
    ("read, mcp:lazy, files:ban", {"read"}),
])
def test_tools_bans_the_mcp_tools_it_does_not_want(monkeypatch, tmp_path, selection, sent):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("JS_DEFAULT_AGENT", raising=False)
    monkeypatch.delenv("JS_SESSION", raising=False)
    monkeypatch.setenv("JS_MCP_SERVERS", '{"files": {"command": "never-started"}}')
    requests = []
    monkeypatch.setattr(runtime.model_client, "stream_model_async",
                        lambda **kwargs: requests.append(kwargs) or reply(text="ok"))

    assert cli.main(["--tools", selection, "-n", "-p", "hi"]) == 0
    assert {tool.name for tool in requests[0]["tools"]} == sent


@pytest.mark.parametrize("selection", ["read, nosuchserver", "read, nosuchserver__write", "read, mcp_typo"])
def test_tools_refuses_an_mcp_entry_that_names_no_configured_server(monkeypatch, tmp_path, capsys, selection):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("JS_DEFAULT_AGENT", raising=False)
    monkeypatch.delenv("JS_SESSION", raising=False)
    monkeypatch.setenv("JS_MCP_SERVERS", '{"files": {"command": "never-started"}}')
    requests = []
    monkeypatch.setattr(runtime.model_client, "stream_model_async",
                        lambda **kwargs: requests.append(kwargs) or reply(text="ok"))

    assert cli.main(["--tools", selection, "-n", "-p", "hi"]) == 2
    assert requests == []
    entry = selection.split(", ")[1]
    assert msgs.TOOLS_ENTRY_MATCHES_NOTHING.text(entry=entry) in capsys.readouterr().err


def test_the_stock_agent_has_the_mcp_servers(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("JS_DEFAULT_AGENT", raising=False)
    monkeypatch.delenv("JS_SESSION", raising=False)
    monkeypatch.setenv("JS_MCP_SERVERS", '{"files": {"command": "never-started"}}')
    requests = []
    monkeypatch.setattr(runtime.model_client, "stream_model_async",
                        lambda **kwargs: requests.append(kwargs) or reply(text="ok"))

    assert cli.main(["--no-skills", "-n", "-p", "hi"]) == 0
    assert "tool_discovery" in {tool.name for tool in requests[0]["tools"]}


@pytest.mark.parametrize("interactive", [False, True])
def test_named_no_save_leaves_the_chat_and_writes_no_log(monkeypatch, tmp_path, interactive):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(runtime.model_client, "stream_model_async",
                        lambda **kwargs: reply(text="answer"))
    assert js(monkeypatch, "--session", "saved", "-p", "original question") == 0
    home = tmp_path / ".js"
    session, = (home / "var" / "sessions").rglob("session.jsonl")
    before = {file: file.read_bytes() for file in session.parent.rglob("*") if file.is_file()}

    args = ("--session", "saved", "--no-save")
    if interactive:
        assert type_into_js(monkeypatch, ["disposable question"], *args) == 0
    else:
        assert js(monkeypatch, *args, "-p", "disposable question") == 0

    assert {file: file.read_bytes() for file in session.parent.rglob("*") if file.is_file()} == before
    assert not [file for file in (home / "var" / "log").rglob("*") if file.is_file()]


@pytest.mark.parametrize("interactive", [False, True])
def test_reports_settings_load_diagnostics_once(monkeypatch, tmp_path, capsys, interactive):
    monkeypatch.chdir(tmp_path)
    home = tmp_path / ".js"
    home.mkdir()
    (home / "jsrc").write_text("load missing-settings.rc\n", encoding="utf-8")
    monkeypatch.setattr(runtime.model_client, "stream_model_async",
                        lambda **kwargs: reply(text="answer"))

    if interactive:
        assert type_into_js(monkeypatch, [], "--no-save") == 0
    else:
        assert js(monkeypatch, "--no-save", "-p", "question") == 0

    output = capsys.readouterr()
    if not interactive:
        assert output.out == "answer\n"
    assert (output.out + output.err).count(str(home / "missing-settings.rc")) == 1
