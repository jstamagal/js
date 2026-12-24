"""The one command table: /save writes everything resident, a restart replays
it, and a jsrc may hold any command line."""

from __future__ import annotations

import asyncio
import importlib
import json
import os
from dataclasses import replace
from pathlib import Path

import pytest
from repl_driver import (
    WAIT_TIMEOUT,
    handled_while_a_turn_runs,
    output_of,
    record_turns,
    repl_state,
    run_async,
    type_into_js,
)

from js import (
    commands,
    fset,
    messages as msgs,
    model_metadata,
    paths,
    repl_commands,
    setting_layers,
    settings,
    supervisor,
)
from js.config import config_files, from_env
from js.repl_state import ReplState


def _repl_cfg(tmp_path, monkeypatch):
    """The Config js starts with in `tmp_path`, on a session file of its own."""
    monkeypatch.chdir(tmp_path)
    return replace(from_env(), session_file=tmp_path / "session.jsonl")


def _launch(cwd):
    """A REPL launch in `cwd`: the config, the state after replaying the jsrc
    files, and the replay's errors."""
    os.chdir(cwd)
    cfg = from_env()
    state, _spec = repl_state(cfg)
    errors = repl_commands.run_rc_commands(state, cfg, config_files(Path(cfg.project_dir or cwd)))
    return cfg, state, errors


def _run(monkeypatch, lines):
    """Type each of `lines` into js started here; none of them is a turn."""
    turns = record_turns(monkeypatch)
    assert type_into_js(monkeypatch, lines) == 0
    assert turns == []


def test_save_then_restart_brings_back_handlers_and_aliases(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    _run(monkeypatch, [
        "/on turn_start set COMPACTION_AUTO off",
        "/on ^tool_call set SESSION_TEXT_AUTO_REFRESH on",
        "/alias ca compact auto $*",
        "/save",
    ])

    _cfg, state, errors = _launch(tmp_path)

    assert errors == []
    assert [h.handler for h in state.events.handlers_for("turn_start")] == ["set COMPACTION_AUTO off"]
    assert [(h.handler, h.suppress) for h in state.events.handlers_for("tool_call")] == [
        ("set SESSION_TEXT_AUTO_REFRESH on", True)
    ]
    assert state.aliases == {"ca": "compact auto $*"}


def test_save_keeps_the_settings_file_and_writes_only_what_changed(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    saved = paths.global_settings_file()
    saved.parent.mkdir(parents=True, exist_ok=True)
    saved.write_text('{"_comment": "old", "tools": {"files": {"READ_LINES_MAX": 33}}}\n', encoding="utf-8")
    changed = not settings.default_value("COMPACTION_AUTO")
    _run(monkeypatch, [f"/set COMPACTION_AUTO {'on' if changed else 'off'}", "/save"])

    written = json.loads(saved.read_text(encoding="utf-8"))
    assert written["_comment"] == "old"
    assert written["tools"] == {"files": {"READ_LINES_MAX": 33}}
    assert written["compaction"]["when"]["COMPACTION_AUTO"] is changed


def test_jsrc_model_and_provider_lines_take_effect(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    jsrc = paths.global_config_file()
    jsrc.parent.mkdir(parents=True, exist_ok=True)
    jsrc.write_text("/provider deepseek\n/model deepseek-chat\n", encoding="utf-8")

    cfg, state, _errors = _launch(tmp_path)
    turn_cfg = state.config_for_turn(cfg)

    assert (turn_cfg.model, turn_cfg.provider_id) == ("deepseek-chat", "deepseek")


def test_jsrc_model_refresh_runs_the_command_and_sets_no_model(monkeypatch, tmp_path):
    """`model X` in a jsrc is `set MODEL X`; `model refresh` is /model refresh."""
    monkeypatch.chdir(tmp_path)
    refreshed: list[bool] = []
    monkeypatch.setattr(model_metadata, "force_refresh_model_catalog", lambda: refreshed.append(True) or True)
    jsrc = paths.global_config_file()
    jsrc.parent.mkdir(parents=True, exist_ok=True)
    jsrc.write_text("model refresh\nmodel deepseek-chat\n", encoding="utf-8")

    cfg, state, errors = _launch(tmp_path)

    assert errors == []
    assert refreshed == [True]
    assert state.config_for_turn(cfg).model == "deepseek-chat"


def test_rc_replay_leaves_set_lines_to_the_settings_layer(monkeypatch, tmp_path):
    """Env beats jsrc for settings; replaying the rc at startup must not undo that."""
    monkeypatch.chdir(tmp_path)
    jsrc = paths.global_config_file()
    jsrc.parent.mkdir(parents=True, exist_ok=True)
    jsrc.write_text("set COMPACTION_AUTO off\nalias t stats\n", encoding="utf-8")
    monkeypatch.setenv("JS_COMPACTION_AUTO", "on")

    _cfg, state, _errors = _launch(tmp_path)

    assert settings.get_dotted(state.settings, ("COMPACTION_AUTO",)) is True
    assert state.aliases == {"t": "stats"}


def test_jsrc_load_resolves_beside_the_jsrc_and_stays_under_env(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    jsrc = paths.global_config_file()
    jsrc.parent.mkdir(parents=True, exist_ok=True)
    jsrc.write_text("load extra.irc\n", encoding="utf-8")
    (jsrc.parent / "extra.irc").write_text("set COMPACTION_AUTO off\nalias t stats\n", encoding="utf-8")
    monkeypatch.setenv("JS_COMPACTION_AUTO", "on")
    project = tmp_path / "project"
    project.mkdir()

    _cfg, state, errors = _launch(project)

    assert errors == []
    assert state.aliases == {"t": "stats"}
    assert settings.get_dotted(state.settings, ("COMPACTION_AUTO",)) is True


def test_settings_in_a_jsrc_loaded_file_apply_at_config_load(tmp_path):
    jsrc = tmp_path / "jsrc"
    jsrc.write_text("load sub/extra.irc\nload jsrc\n", encoding="utf-8")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "extra.irc").write_text("load ../more.irc\n", encoding="utf-8")
    (tmp_path / "more.irc").write_text("set COMPACTION_AUTO off\n", encoding="utf-8")

    live = setting_layers.collect_settings(config_paths=[jsrc], env={})

    assert settings.get_dotted(live, ("COMPACTION_AUTO",)) is False


def test_rc_errors_name_the_line_and_do_not_stop_startup(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    jsrc = paths.global_config_file()
    jsrc.parent.mkdir(parents=True, exist_ok=True)
    jsrc.write_text("bogus verb\nalias t stats\n", encoding="utf-8")

    _cfg, state, errors = _launch(tmp_path)

    assert len(errors) == 1
    assert f"{jsrc}:1" in errors[0]
    assert state.aliases == {"t": "stats"}


def test_alias_runs_its_body_with_arguments(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    turns = record_turns(monkeypatch)

    assert type_into_js(monkeypatch, [
        "/alias ca compact auto $*",
        "/alias trace set SESSION_TEXT_AUTO_REFRESH",
        "/ca off",
        "/trace off",
        "hello",
    ]) == 0

    [turn] = turns
    assert turn.messages[-1]["content"] == "hello"
    assert settings.get_dotted(turn.settings, ("COMPACTION_AUTO",)) is False
    assert settings.get_dotted(turn.settings, ("SESSION_TEXT_AUTO_REFRESH",)) is False


def test_alias_cannot_shadow_a_command_and_can_be_removed(tmp_path, monkeypatch):
    """/save writes every alias the session defined, so a save that writes
    none means there is none."""
    monkeypatch.chdir(tmp_path)

    _run(monkeypatch, ["/alias set stats", "/alias t stats", "/alias -t", "/save"])

    jsrc = paths.global_config_file()
    written = jsrc.read_text(encoding="utf-8").splitlines() if jsrc.exists() else []
    assert [line for line in written if line.startswith("alias")] == []


def test_self_referencing_alias_stops(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    turns = record_turns(monkeypatch)
    printed: list[str] = []

    async def typing(enter):
        await enter("/alias loop loop")
        printed.append(await output_of(enter, capsys, "/loop"))

    assert type_into_js(monkeypatch, typing) == 0

    assert turns == []
    assert printed[0]


def test_unknown_slash_word_is_not_a_command(tmp_path, monkeypatch):
    """A line like `/usr/bin/python is broken` is prose for the model."""
    monkeypatch.chdir(tmp_path)
    turns = record_turns(monkeypatch)

    assert type_into_js(monkeypatch, ["/usr/bin/python is broken"]) == 0

    [turn] = turns
    assert turn.messages[-1]["content"] == "/usr/bin/python is broken"


def test_skill_with_a_name_is_a_turn_and_bare_skill_is_a_command(tmp_path, monkeypatch):
    """`/skill <name> [request]` becomes a user message; bare `/skill` opens the
    skill picker."""
    monkeypatch.chdir(tmp_path)
    turns = record_turns(monkeypatch)

    assert type_into_js(monkeypatch, ["/skill js-tools check the plan"]) == 0

    assert len(turns) == 1
    assert "skill" in commands.COMMANDS


def test_turn_state_commands_come_from_the_table(tmp_path, monkeypatch):
    monkeypatch.setattr(repl_commands, "_cmd_scrub", lambda arg, state, cfg: None, raising=False)
    monkeypatch.setitem(commands.COMMANDS, "scrub", replace(
        commands.COMMANDS["new"], usage="scrub", repl="repl_commands._cmd_scrub"))

    assert handled_while_a_turn_runs(monkeypatch, _repl_cfg(tmp_path, monkeypatch), ["/scrub now", "/stats"]) == [
        "/stats"]


@pytest.mark.parametrize("name", commands.COMMANDS)
def test_every_command_runs_somewhere_and_the_other_side_says_why_not(name):
    """The table names its code by string: each name is there to run."""
    command = commands.COMMANDS[name]
    if command.in_shell:
        assert callable(importlib.import_module(f"js.{command.shell}").main)
    if command.repl is not None:
        assert callable(command.handler())
    assert command.in_shell or command.in_repl
    assert (command.why is None) == (command.in_shell and command.in_repl)


def test_a_shell_command_typed_in_the_repl_is_a_job_that_cancel_stops(tmp_path, monkeypatch):
    async def typing(enter):
        await enter("/board")
        [job] = supervisor.get_current().jobs("command")
        await enter(f"/cancel {job.id}")
        await asyncio.wait([job.task], timeout=WAIT_TIMEOUT)
        assert job.task.cancelled()

    run_async(monkeypatch, _repl_cfg(tmp_path, monkeypatch), typing)


def test_a_loaded_file_stops_at_a_shell_command_that_fails(tmp_path):
    script = tmp_path / "script"
    script.write_text("rotate --no-such-option\nalias after set DEBUG on\n")
    state = ReplState()

    _, outcome = repl_commands.run_command(f"load {script}", state, None)

    assert repl_commands.finished_here(outcome)
    assert state.aliases == {}


@pytest.mark.parametrize("line", ["/no-such-command", "/no-such-command /tmp"])
def test_an_unknown_command_is_reported_and_is_no_turn(tmp_path, monkeypatch, capsys, line):
    cfg = _repl_cfg(tmp_path, monkeypatch)
    turns = record_turns(monkeypatch)
    printed: list[str] = []

    async def typing(enter):
        printed.append(await output_of(enter, capsys, line))

    run_async(monkeypatch, cfg, typing)

    assert turns == []
    assert fset.plain(printed[0]) == msgs.UNKNOWN_SLASH_COMMAND.line(colour=False, verb=line.split()[0]) + "\n"


def test_registering_the_same_handler_twice_keeps_one(tmp_path, monkeypatch):
    """A handler loaded from one jsrc and saved into another registers once."""
    cfg = _repl_cfg(tmp_path, monkeypatch)

    state = run_async(monkeypatch, cfg, ["/on turn_start set COMPACTION_AUTO off"] * 2)

    assert len(state.events.handlers_for("turn_start")) == 1


def test_disabled_skills_survive_save_and_restart(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    _run(monkeypatch, ['/set SKILLS_DISABLED ["grilling", "handoff"]', "/save"])

    cfg, state, errors = _launch(tmp_path)

    assert errors == []
    assert state.config_for_turn(cfg).skills_disabled == ("grilling", "handoff")
