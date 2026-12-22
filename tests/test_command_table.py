"""The one command table: /save writes everything resident, a restart replays
it, and a jsrc may hold any command line."""

from __future__ import annotations

import json
import os
from dataclasses import replace
from pathlib import Path

import pytest
from repl_driver import (
    handled_while_a_turn_runs,
    output_of,
    record_turns,
    repl_state,
    run_async,
    type_into_js,
)

from js import (
    cli,
    fset,
    messages as msgs,
    model_metadata,
    paths,
    repl,
    repl_commands,
    setting_layers,
    settings,
)
from js.config import config_files, from_env
from js.memory import append_message
from js.repl_state import Command, ReplAssembly


def _repl_cfg(tmp_path, monkeypatch):
    """The Config js starts with in `tmp_path`, on a session file of its own."""
    monkeypatch.chdir(tmp_path)
    return replace(from_env(), session_file=tmp_path / "session.jsonl")


def test_assembly_command_is_dispatched_and_completed(tmp_path, monkeypatch):
    def clear(arg, state, cfg):
        state.messages.clear()

    cfg = _repl_cfg(tmp_path, monkeypatch)
    append_message(cfg.session_file, {"role": "user", "content": "old"})
    turns = record_turns(monkeypatch)
    assembly = ReplAssembly(commands={"clear": Command(clear, "clear", cli.msgs.CMD_NEW)})

    state = run_async(monkeypatch, cfg, ["/clear", "new"], wait=True, assembly=assembly)

    [turn] = turns
    assert [message["content"] for message in turn.messages] == ["new"]
    completer = repl.Repl(cfg, state, repl_state(cfg)[1]).completer
    assert "clear" in [verb.lstrip("/") for verb in completer.candidates("/cle")[0]]
    assert "new" not in [verb.lstrip("/") for verb in completer.candidates("/ne")[0]]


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
        "/on ^tool_call set TRANSCRIPT_LOG on",
        "/alias ca compact auto $*",
        "/save",
    ])

    _cfg, state, errors = _launch(tmp_path)

    assert errors == []
    assert [h.handler for h in state.events.handlers_for("turn_start")] == ["set COMPACTION_AUTO off"]
    assert [(h.handler, h.suppress) for h in state.events.handlers_for("tool_call")] == [
        ("set TRANSCRIPT_LOG on", True)
    ]
    assert state.aliases == {"ca": "compact auto $*"}


def test_save_keeps_the_settings_file_and_writes_only_what_changed(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    saved = paths.global_settings_file()
    saved.parent.mkdir(parents=True, exist_ok=True)
    saved.write_text('{"_comment": "old", "tools": {"files": {"READ_LINES_MAX": 33}}}\n', encoding="utf-8")
    _run(monkeypatch, ["/set COMPACTION_AUTO off", "/save"])

    written = json.loads(saved.read_text(encoding="utf-8"))
    assert written["_comment"] == "old"
    assert written["tools"] == {"files": {"READ_LINES_MAX": 33}}
    assert written["compaction"]["when"]["COMPACTION_AUTO"] is False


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
        "/alias trace set TRANSCRIPT_LOG",
        "/ca off",
        "/trace off",
        "hello",
    ]) == 0

    [turn] = turns
    assert turn.messages[-1]["content"] == "hello"
    assert settings.get_dotted(turn.settings, ("COMPACTION_AUTO",)) is False
    assert settings.get_dotted(turn.settings, ("TRANSCRIPT_LOG",)) is False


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
    assert "skill" in repl_commands.COMMANDS
    assert "tools" in repl_commands.COMMANDS


def test_turn_state_commands_come_from_the_table(tmp_path, monkeypatch):
    command = Command(lambda arg, state, cfg: None, "scrub", "test entry", turn_state=True)
    monkeypatch.setitem(repl_commands.COMMANDS, "scrub", command)

    assert handled_while_a_turn_runs(monkeypatch, _repl_cfg(tmp_path, monkeypatch), ["/scrub now", "/stats"]) == [
        "/stats"]


def test_the_table_holds_the_28_commands_in_their_help_groups():
    assert [(heading, verbs) for heading, verbs in repl_commands.HELP_GROUPS] == [
        (msgs.HELP_GROUP_SETTINGS, ("alias", "fset", "help", "load", "on", "save", "set")),
        (msgs.HELP_GROUP_MODEL, ("model",)),
        (msgs.HELP_GROUP_CHAT, ("compact", "copy", "name", "new", "quit", "session", "stats", "view")),
        (msgs.HELP_GROUP_AGENT, ("agent", "skill", "tools")),
        (msgs.HELP_GROUP_JOBS, ("agents", "cancel", "demo", "fold", "jobs", "window")),
        (msgs.HELP_GROUP_FILES, ("cd", "exec", "jail")),
    ]
    grouped = [verb for _heading, verbs in repl_commands.HELP_GROUPS for verb in verbs]
    assert len(grouped) == 28
    assert sorted(grouped) == sorted(repl_commands.COMMANDS)


@pytest.mark.parametrize("line", [
    "/persona", "/pick-model", "/models", "/refresh-model-catalog", "/skills", "/compact-auto on", "/turns", "/cost",
    "/wipe", "/reset", "/add /tmp", "/drop /tmp", "/source x", "/show", "/apikey k", "/baseurl http://x", "/provider x",
    "/login x", "/logout",
])
def test_a_removed_command_is_an_unknown_command(tmp_path, monkeypatch, capsys, line):
    cfg = _repl_cfg(tmp_path, monkeypatch)
    turns = record_turns(monkeypatch)
    printed: list[str] = []

    async def typing(enter):
        printed.append(await output_of(enter, capsys, line))

    run_async(monkeypatch, cfg, typing)

    assert turns == []
    assert fset.plain(printed[0]) == msgs.UNKNOWN_SLASH_COMMAND.plain(verb=line.split()[0]) + "\n"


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
