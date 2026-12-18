"""defaults/settings.json, shipped in the package, is the built-in default layer.

Every registered knob starts at the value that file gives it, and its tab,
section and help come from it. Changing a value there changes what runs and
what /show reports; without the file js does not start.
"""

from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from repl_driver import output_of, record_turns, type_into_js
from turn_driver import one_turn

from js import cli, setcmd, setting_layers, settings, settings_file, settings_save
from js.config import Config, from_env
from js.toolkit import ToolContext, python_kernel

REPO = Path(__file__).resolve().parents[1]


def _stock_keys(document: dict) -> list[str]:
    """Every key the stock file holds a value for, in its order."""
    return [key for tab, sections in document.items() if not tab.startswith("_")
            for section, body in sections.items() if not section.startswith("_")
            for key in body if not key.startswith("_")]


def _package_copy(tmp_path: Path, monkeypatch, **changes) -> Path:
    """A copy of defaults/settings.json with ``changes`` (key -> value)
    applied, installed as the default layer for this test."""
    document = json.loads(settings.PACKAGE_SETTINGS.read_text(encoding="utf-8"))
    for sections in document.values():
        if isinstance(sections, dict):
            for body in sections.values():
                if isinstance(body, dict):
                    body.update({key: value for key, value in changes.items() if key in body})
    path = tmp_path / "pkg" / "settings.json"
    path.parent.mkdir()
    path.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    monkeypatch.setattr(settings, "PACKAGE_SETTINGS", path)
    return path


def _isolated_home(monkeypatch, tmp_path: Path) -> Path:
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    for spec in settings.REGISTRY:
        for name in settings.env_names_for(spec):
            monkeypatch.delenv(name, raising=False)
    return project


def test_package_settings_holds_every_registered_knob_exactly_once_with_its_help():
    document = json.loads(settings.PACKAGE_SETTINGS.read_text(encoding="utf-8"))
    keys = _stock_keys(document)

    assert sorted(keys) == sorted(spec.key for spec in settings.REGISTRY)
    assert all(settings.SPEC_BY_KEY[key].doc for key in keys)
    for tab, sections in document.items():
        if not tab.startswith("_"):
            assert sections["_comment"], tab
            assert all(body["_comment"] for name, body in sections.items() if not name.startswith("_")), tab


def test_seeded_settings_are_what_package_settings_holds():
    seeded = settings.seed_defaults()
    layer = settings_file.read(settings.PACKAGE_SETTINGS)
    applied = {key: value for key, value in layer.settings.items() if value is not None}

    assert seeded == applied
    seeded["READ_LINES_MAX"] = -1
    assert settings.default_value("READ_LINES_MAX") != -1


def test_set_lists_the_settings_in_the_stock_file_s_order():
    document = json.loads(settings.PACKAGE_SETTINGS.read_text(encoding="utf-8"))
    assert [spec.key for spec in settings.in_layout_order()] == _stock_keys(document)


def test_a_number_changed_in_package_settings_changes_behaviour_and_show(monkeypatch, tmp_path, capsys):
    _package_copy(tmp_path, monkeypatch, PYTHON_KERNEL_WAIT=9, READ_LINES_MAX=17)
    project = _isolated_home(monkeypatch, tmp_path)

    context = ToolContext(cwd=tmp_path)
    assert python_kernel.wait_seconds(context) == 9.0
    assert context.max_read_lines == 17

    cfg = from_env(save_session=False, cwd=project)
    assert cfg.kernel_wait_seconds == 9
    assert cfg.max_read_lines == 17

    printed = _type(monkeypatch, project, capsys, ["/show PYTHON_KERNEL_WAIT"])
    assert _show_value(printed["/show PYTHON_KERNEL_WAIT"]) == "9"


def test_user_settings_and_jsrc_layer_over_package_settings(monkeypatch, tmp_path):
    _package_copy(tmp_path, monkeypatch, FETCH_TIMEOUT=44, READ_LINES_MAX=17)
    project = _isolated_home(monkeypatch, tmp_path)
    user = tmp_path / "home" / ".js" / "settings.json"
    user.parent.mkdir(parents=True)
    user.write_text('{"tools": {"files": {"READ_LINES_MAX": 33}}, "x": {"FETCH_TIMEOUT": 45}}\n', encoding="utf-8")
    (user.parent / "jsrc").write_text("set FETCH_TIMEOUT 46\n", encoding="utf-8")

    cfg = from_env(save_session=False, cwd=project)

    assert cfg.max_read_lines == 33
    assert cfg.fetch_timeout_s == 46


@pytest.mark.parametrize("text", [None, "{ broken", '{"tools": {"files": {"READ_LINES_MAX": "many"}}}'])
def test_a_missing_or_broken_package_settings_stops_startup_with_one_line_naming_the_path(tmp_path, text):
    missing = tmp_path / "gone" / "settings.json"
    if text is not None:
        missing.parent.mkdir()
        missing.write_text(text, encoding="utf-8")
    script = (
        "import runpy, sys\n"
        "from pathlib import Path\n"
        "import js.settings\n"
        "js.settings.PACKAGE_SETTINGS = Path(sys.argv[1])\n"
        "sys.argv = ['js', '-p', 'hello']\n"
        "runpy.run_module('js', run_name='__main__')\n"
    )
    env = {"HOME": str(tmp_path / "home"), "PATH": "/usr/bin:/bin"}

    proc = subprocess.run(
        [sys.executable, "-c", script, str(missing)],
        cwd=REPO, env=env, capture_output=True, text=True, timeout=120,
    )

    assert proc.returncode != 0
    lines = proc.stderr.strip().splitlines()
    assert len(lines) == 1
    assert str(missing) in lines[0] or "gone/settings.json" in lines[0]


def test_a_start_writes_no_config_file_and_leaves_an_existing_one_alone(monkeypatch, tmp_path):
    project = _isolated_home(monkeypatch, tmp_path)
    monkeypatch.chdir(project)
    user = tmp_path / "home" / ".js" / "jsrc"

    assert cli.main(["--list-sessions", "--json"]) == 0
    assert not user.exists() and not user.with_name("settings.json").exists()

    user.write_text("set READ_LINES_MAX 33\n", encoding="utf-8")
    assert cli.main(["--list-sessions", "--json"]) == 0
    assert user.read_text(encoding="utf-8") == "set READ_LINES_MAX 33\n"
    assert not user.with_name("settings.json").exists()


def _type(monkeypatch, project, capsys, lines) -> dict[str, str]:
    """Type `lines` into js started in `project`: what each printed, by line."""
    monkeypatch.chdir(project)
    printed: dict[str, str] = {}

    async def typing(enter):
        for line in lines:
            printed[line] = await output_of(enter, capsys, line)

    assert type_into_js(monkeypatch, typing) == 0
    return printed


def _show_value(printed: str) -> str:
    """The value a `/show KEY` line printed."""
    return printed.splitlines()[0].split(": ", 1)[1].split()[0]


def test_set_dash_in_a_user_jsrc_runs_and_shows_the_package_value(monkeypatch, tmp_path, capsys):
    project = _isolated_home(monkeypatch, tmp_path)
    user = tmp_path / "home" / ".js" / "jsrc"
    user.parent.mkdir(parents=True)
    user.write_text(
        "set TRANSCRIPT_LOG off\nset READ_LINES_MAX 33\nset INLINE_CODE off\n"
        "set -TRANSCRIPT_LOG\nset -READ_LINES_MAX\nset -INLINE_CODE\n",
        encoding="utf-8",
    )

    cfg = from_env(save_session=False, cwd=project)

    assert cfg.transcript_log is settings.default_value("TRANSCRIPT_LOG")
    assert cfg.max_read_lines == settings.default_value("READ_LINES_MAX")
    assert cfg.allow_inline_code is settings.default_value("INLINE_CODE")
    printed = _type(monkeypatch, project, capsys,
                    ["/show TRANSCRIPT_LOG", "/show READ_LINES_MAX", "/show INLINE_CODE"])
    assert _show_value(printed["/show TRANSCRIPT_LOG"]) == (
        "on" if cfg.transcript_log else "off"
    )
    assert _show_value(printed["/show READ_LINES_MAX"]) == str(cfg.max_read_lines)
    assert _show_value(printed["/show INLINE_CODE"]) == (
        "on" if cfg.allow_inline_code else "off"
    )


def test_live_set_dash_returns_to_the_session_start_value_in_show_turn_and_save(
    monkeypatch, tmp_path, capsys,
):
    project = _isolated_home(monkeypatch, tmp_path)
    user = tmp_path / "home" / ".js" / "jsrc"
    user.parent.mkdir(parents=True)
    user.write_text("set READ_LINES_MAX 33\n", encoding="utf-8")
    turns = record_turns(monkeypatch)

    printed = _type(monkeypatch, project, capsys, [
        "/set READ_LINES_MAX 5", "/set -READ_LINES_MAX", "/show READ_LINES_MAX", "/save", "hello",
    ])

    assert _show_value(printed["/show READ_LINES_MAX"]) == "33"
    [turn] = turns
    assert turn.cfg.max_read_lines == 33
    reloaded = from_env(save_session=False, cwd=project)
    assert reloaded.max_read_lines == 33


def test_save_writes_each_setting_where_the_stock_file_has_it_with_its_help(tmp_path):
    target = tmp_path / "settings.json"
    target.write_text('{"_comment": "my note"}\n', encoding="utf-8")
    live = settings.seed_defaults()
    setcmd.set_command(live, "FETCH_TIMEOUT 77")
    setcmd.set_command(live, "PROVIDER deepseek")

    settings_save.save_settings(target, tmp_path / "jsrc", live, keys=["FETCH_TIMEOUT", "PROVIDER"])
    written = json.loads(target.read_text(encoding="utf-8"))

    assert written["_comment"] == "my note"
    assert written["tools"]["web"]["FETCH_TIMEOUT"] == 77
    assert written["tools"]["web"]["_FETCH_TIMEOUT"] == settings.SPEC_BY_KEY["FETCH_TIMEOUT"].doc
    assert written["model"]["provider"]["PROVIDER"] == "deepseek"
    assert list(written) == ["_comment", "model", "tools"]
    assert setting_layers.collect_settings(config_paths=[target], env={}) == live
    assert not (tmp_path / "jsrc").exists()


def test_jsrc_tool_knobs_reach_the_turn_tool_context(monkeypatch, tmp_path):
    import ai.types.messages
    import ai.types.usage

    from js import runtime
    from js.model_client import ModelStreamResult
    from js.toolkit.registry import build_default_registry

    project = _isolated_home(monkeypatch, tmp_path)
    user = tmp_path / "home" / ".js" / "jsrc"
    user.parent.mkdir(parents=True)
    user.write_text(
        "set HTTP_USER_AGENT knob-agent/3\nset TERMINAL_COLUMNS 71\nset TERMINAL_ROWS 29\n"
        "set SHELL_PROGRAM zsh\n",
        encoding="utf-8",
    )
    cfg = from_env(save_session=False, cwd=project)
    reply = ModelStreamResult(
        text="ok", tool_calls=[], reasoning="",
        usage=ai.types.usage.Usage(input_tokens=1, output_tokens=1), finish_reason="stop",
        assistant_message=ai.types.messages.Message(role="assistant", parts=[ai.types.messages.TextPart(text="ok")]),
    )
    monkeypatch.setattr(runtime.model_client, "stream_model_async", lambda **_kwargs: reply)
    context = ToolContext(cwd=tmp_path)

    one_turn(
        cfg, "system", [{"role": "user", "content": "hi"}], runtime.Telemetry(None),
        trace_override=False, tool_registry=build_default_registry().select([]),
        tool_context=context, suppress_output=True,
    )

    assert context.user_agent == "knob-agent/3"
    assert context.terminal_cols == 71
    assert context.terminal_rows == 29
    assert context.shell_program == "zsh"


def test_config_and_tool_context_defaults_come_from_package_settings(monkeypatch, tmp_path):
    _package_copy(
        tmp_path, monkeypatch,
        BROWSE_TIMEOUT=61, SHELL_WAIT=31, TERMINAL_COLUMNS=70,
    )
    d = tmp_path / "sessions"
    cfg = Config(
        agent_id="a", agent_dir=d, model="m", provider_id=None, provider_base_url=None,
        provider_api_key=None, reasoning_effort=None, max_output_tokens=None,
        max_bash_output_bytes=1, max_tool_result_bytes=1,
        fetch_timeout_s=1, debug_log=None, trace=False, history_file=d / ".history",
        sessions_dir=d, session_file=d / "s.jsonl", prompts_dir=tmp_path,
    )
    context = ToolContext(cwd=tmp_path)

    assert cfg.browse_timeout_s == 61
    assert cfg.shell_wait_seconds == 31
    assert context.browse_timeout_s == 61
    assert context.shell_wait_seconds == 31
    assert context.terminal_cols == 70


def test_fetch_sends_the_configured_user_agent(monkeypatch, tmp_path):
    from js.toolkit import fetch

    seen = {}

    class Headers(dict):
        def get(self, key, default=None):
            return next((v for k, v in self.items() if k.lower() == str(key).lower()), default)

    class Response:
        headers = Headers({"Content-Type": "text/plain"})

        def read(self, size=-1):
            return b"ok"

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def fake_urlopen(req, timeout):
        seen["agent"] = req.get_header("User-agent")
        return Response()

    monkeypatch.setattr(fetch, "resolve_binary", lambda _name: None)
    monkeypatch.setattr(fetch.urllib.request, "urlopen", fake_urlopen)
    context = ToolContext(cwd=tmp_path, user_agent="knob-agent/2")

    fetch.fetch("https://example.test/", context=context)

    assert seen["agent"] == "knob-agent/2"


def test_text_attachment_room_is_what_the_configured_window_holds(monkeypatch, tmp_path):
    from js import attach, context_budget

    project = _isolated_home(monkeypatch, tmp_path)
    user = tmp_path / "home" / ".js" / "jsrc"
    user.parent.mkdir(parents=True)
    # 1000 tokens, none of them held back for the reply or as headroom.
    user.write_text("set CONTEXT_SIZE 1000\nset COMPACTION_HEADROOM_TOKENS 0\n"
                    "set COMPACTION_REPLY_RESERVE_TOKENS 0\nset COMPACTION_CHARS_PER_TOKEN 4.0\n",
                    encoding="utf-8")
    cfg = from_env(save_session=False, cwd=project)
    (project / "small.txt").write_text("q" * 3000, encoding="utf-8")
    (project / "big.txt").write_text("q" * 5000, encoding="utf-8")

    whole = attach.build_user_message("look", ["small.txt"], cfg, cwd=project)
    cut = attach.build_user_message("look", ["big.txt"], cfg, cwd=project)

    assert "q" * 3000 in whole["content"]
    assert "q" * 3500 in cut["content"] and "q" * 5000 not in cut["content"]
    assert "[cut to its first" in cut["content"]
    assert context_budget.estimate_message_tokens(cut) <= 1000


@pytest.mark.parametrize(("max_files", "reattached"), [("0", False), ("5", True)])
def test_rehydrate_max_files_knob_decides_whether_files_come_back(
    monkeypatch, tmp_path, max_files, reattached,
):
    from types import SimpleNamespace

    from js import compaction

    project = _isolated_home(monkeypatch, tmp_path)
    user = tmp_path / "home" / ".js" / "jsrc"
    user.parent.mkdir(parents=True)
    user.write_text(
        f"set MODEL offline-test-model\nset COMPACTION_REATTACH_FILES_MAX {max_files}\n", encoding="utf-8",
    )
    cfg = replace(from_env(save_session=False, cwd=project), session_file=tmp_path / "s.jsonl")
    source = project / "kept.py"
    source.write_text("print('rehydrated-marker')\n", encoding="utf-8")
    context = ToolContext(cwd=project)
    context.reads.remember(source, "read")

    async def stream_stub(**_kwargs):
        return SimpleNamespace(text="Summary")

    monkeypatch.setattr(compaction.model_client, "stream_model_async", stream_stub)
    messages = [
        {"role": "user", "content": "old " * 20000},
        {"role": "assistant", "content": "done"},
    ]

    result = compaction.compact_now_sync(cfg, "SYSTEM", messages, forced=True, context=context)

    assert cli.compaction.compacted(result)
    assert any("rehydrated-marker" in str(m.get("content")) for m in messages) is reattached


def test_collect_settings_can_preserve_operator_formats():
    from js import fset, settings

    settings.seed_defaults()
    fset.set_entry("MODEL_SET", "custom")
    before = dict(fset.overrides())
    setting_layers.collect_settings(config_paths=[], env={}, reset_formats=lambda: None)
    assert dict(fset.overrides()) == before
