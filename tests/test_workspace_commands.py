"""/cd moves the session's working directory; under `js -C`, /jail add and
/jail drop change what the jail shows. Each change reaches the model once as a reminder
on the next user message, and a resumed session is put back where it was."""

from __future__ import annotations

import asyncio
import copy
import json
import os
from pathlib import Path

import pytest
from jail_probe import needs_bwrap
from repl_driver import output_of, run_async, stub_screen, turn_stub, until, within

from js import (
    cli,
    config,
    conversation,
    jail,
    messages as msgs,
    paths,
    runtime,
    settings,
    snippets,
    supervisor,
    turn_settings,
)
from js.toolkit import call_tool, shell
from js.toolkit.registry import build_default_registry

SESSION = "workspace"


@pytest.fixture
def turns(monkeypatch, tmp_path):
    """Each REPL turn runs the probes in `turns.probes` with the REPL's tool
    context and records the user message and the probe results."""
    for name in ("JS_DEFAULT_AGENT", "JS_SESSION", "JS_MODEL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(runtime.T.STOCK_CONTEXT, "cwd", runtime.T.STOCK_CONTEXT.cwd)
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)

    async def no_compaction(*_a, **_k):
        return None

    monkeypatch.setattr(conversation, "maybe_auto_compact_async", no_compaction)

    class Turns:
        sent: list[str] = []
        results: list[dict[str, str]] = []
        probes: dict[str, object] = {}

    record = Turns()
    record.sent, record.results, record.probes = [], [], {}

    def run_turn_stub(cfg, system, messages, *_a, **_k):
        record.sent.append(str(messages[-1]["content"]))
        context = copy.copy(runtime.T.STOCK_CONTEXT)
        turn_settings.install(context, cfg)
        record.results.append({name: probe(context) for name, probe in record.probes.items()})
        messages.append({"role": "assistant", "content": "ok"})

    monkeypatch.setattr(cli.runtime, "run_turn_async", turn_stub(run_turn_stub))
    return record


def repl(monkeypatch, args, lines):
    stub_screen(monkeypatch, lines, wait=True)
    cli.main([*args, "--session", SESSION])


def shell_out(command):
    def probe(context):
        return shell.shell(command, context=context)
    return probe


def read(path):
    def probe(context):
        return call_tool(build_default_registry().resolve("read"), {"path": str(path)}, context)
    return probe


@pytest.fixture
def places(tmp_path):
    root = tmp_path / "foo"
    (root / "sub").mkdir(parents=True)
    extra = tmp_path / "extra"
    extra.mkdir()
    (extra / "data.txt").write_text("extra-data\n")
    return root, extra


@needs_bwrap
def test_add_shows_a_path_and_drop_hides_it(monkeypatch, places, turns):
    root, extra = places
    turns.probes = {"shell": shell_out(f"cat {extra}/data.txt"), "read": read(extra / "data.txt")}

    repl(monkeypatch, ["-C", str(root)], [f"/jail add {extra}", "look", f"/jail drop {extra}", "look again"])

    shown, hidden = turns.results
    assert "[exit 0, " in shown["shell"] and "extra-data" in shown["shell"]
    assert "extra-data" in shown["read"]
    assert "[exit 0, " not in hidden["shell"]
    assert hidden["read"].startswith("ERROR:")
    assert snippets.render('jail-path-added', PATH=extra, ACCESS="read-only") in turns.sent[0]
    assert snippets.render('jail-path-removed', PATH=extra) in turns.sent[1]


@needs_bwrap
def test_add_is_read_only_unless_rw(monkeypatch, places, turns):
    root, extra = places
    turns.probes = {"touch": shell_out(f"touch {extra}/new")}

    repl(monkeypatch, ["-C", str(root)], [f"/jail add {extra}", "one", f"/jail add {extra}:rw", "two"])

    read_only, read_write = turns.results
    assert "[exit 0, " not in read_only["touch"]
    assert "[exit 0, " in read_write["touch"]
    assert (extra / "new").exists()


@needs_bwrap
def test_cd_moves_where_commands_run(monkeypatch, places, turns):
    root, _extra = places
    turns.probes = {"pwd": shell_out("pwd")}

    repl(monkeypatch, ["-C", str(root)], ["/cd sub", "where"])

    assert turns.results[0]["pwd"].startswith(f"{(root / 'sub').resolve()}\n")
    assert snippets.render('working-directory', PATH=(root / "sub").resolve()) in turns.sent[0]


@needs_bwrap
def test_cd_outside_the_jail_is_refused(monkeypatch, places, turns):
    root, extra = places
    turns.probes = {"pwd": shell_out("pwd")}

    repl(monkeypatch, ["-C", str(root)], [f"/cd {extra}", "where"])

    assert turns.results[0]["pwd"].startswith(f"{root.resolve()}\n")
    assert turns.sent == ["where"]


def test_cd_without_a_jail_moves_the_session(monkeypatch, places, turns):
    _root, extra = places
    turns.probes = {"pwd": shell_out("pwd")}

    repl(monkeypatch, [], [f"/cd {extra}", "where"])

    assert turns.results[0]["pwd"].startswith(f"{extra.resolve()}\n")


def test_add_and_drop_need_a_jail(monkeypatch, places, turns, capsys):
    _root, extra = places

    repl(monkeypatch, [], [f"/jail add {extra}", f"/jail drop {extra}", "where"])

    out = capsys.readouterr().out
    assert msgs.NO_JAIL.text(verb="jail add") in out
    assert msgs.NO_JAIL.text(verb="jail drop") in out
    assert turns.sent == ["where"]


@pytest.mark.parametrize("line", ["/jail", "/jail remove /tmp", "/jail /tmp"])
def test_jail_without_add_or_drop_prints_its_usage(monkeypatch, places, turns, capsys, line):
    repl(monkeypatch, [], [line])

    assert msgs.USAGE.text(usage="/jail add <path>[:ro|:rw] | drop <path>") in capsys.readouterr().out
    assert turns.sent == []


def test_drop_waits_for_the_running_turn_and_add_does_not(monkeypatch, tmp_path, places, capsys):
    from js.config import from_env

    root, extra = places
    kept = tmp_path / "kept"
    kept.mkdir()
    monkeypatch.chdir(root)
    monkeypatch.setattr(runtime.T.STOCK_CONTEXT, "cwd", root)
    monkeypatch.setattr(jail, "ACTIVE", jail.Jail(root=root, bwrap="bwrap", private=tmp_path / "private"))
    jail.active().add(jail.Bind(kept, False))
    started, release = asyncio.Event(), asyncio.Event()

    async def turn(*args, **kwargs):
        started.set()
        await release.wait()

    async def typing(enter):
        await enter("go")
        await within(started.wait(), "the turn to start")
        refused = await output_of(enter, capsys, f"/jail drop {kept}")
        assert msgs.TURN_RUNNING.text(command="/jail drop") in refused
        await enter(f"/jail add {extra}")
        assert jail.active().added == [jail.Bind(kept, False), jail.Bind(extra, False)]
        release.set()
        await until(lambda: not supervisor.get_current().turn_active(), "the turn to end")
        await enter(f"/jail drop {kept}")
        assert jail.active().added == [jail.Bind(extra, False)]

    monkeypatch.setattr(cli.runtime, "run_turn_async", turn)
    run_async(monkeypatch, from_env(save_session=False), typing)


@needs_bwrap
def test_the_root_cannot_be_dropped(monkeypatch, places, turns):
    root, _extra = places
    turns.probes = {"pwd": shell_out("pwd")}

    repl(monkeypatch, ["-C", str(root)], [f"/jail drop {root}", "where"])

    assert turns.sent == ["where"]
    assert turns.results[0]["pwd"].startswith(f"{root.resolve()}\n")


@needs_bwrap
def test_a_resume_restores_the_binds_and_the_working_directory(monkeypatch, places, turns):
    root, extra = places
    repl(monkeypatch, ["-C", str(root)], [f"/jail add {extra}:rw", f"/cd {extra}", "set up"])
    turns.probes = {"pwd": shell_out("pwd"), "touch": shell_out("touch resumed")}

    repl(monkeypatch, ["-C", str(root)], ["resumed"])

    after = turns.results[-1]
    assert after["pwd"].startswith(f"{extra.resolve()}\n")
    assert "[exit 0, " in after["touch"]
    assert (extra / "resumed").exists()
    assert jail.active().added == [jail.Bind(extra, True)]


def test_a_resume_restores_the_working_directory(monkeypatch, places, turns):
    root, _extra = places
    repl(monkeypatch, [], [f"/cd {root / 'sub'}", "set up"])
    # A new launch starts wherever it is started.
    monkeypatch.chdir(root.parent)
    runtime.T.STOCK_CONTEXT.cwd = root.parent
    turns.probes = {"pwd": shell_out("pwd")}

    repl(monkeypatch, [], ["resumed"])

    assert turns.results[-1]["pwd"].startswith(f"{(root / 'sub').resolve()}\n")


@needs_bwrap
def test_drop_keeps_the_path_the_working_directory_is_in(monkeypatch, places, turns):
    root, extra = places
    turns.probes = {"pwd": shell_out("pwd")}

    repl(monkeypatch, ["-C", str(root)], [f"/jail add {extra}", f"/cd {extra}", f"/jail drop {extra}", "where"])

    assert turns.results[0]["pwd"].startswith(f"{extra.resolve()}\n")
    assert snippets.render('jail-path-removed', PATH=extra) not in turns.sent[0]
    assert jail.active().added == [jail.Bind(extra, False)]


def test_cd_into_a_jail_hidden_path_is_refused(tmp_path, monkeypatch, capsys):
    """A path the jail shows as an empty tmpfs is not somewhere to be: /cd
    refuses it even when a /jail add bind covers it."""
    from js import repl_state, repl_workspace_commands
    from js.config import Config

    root = tmp_path / "foo"
    hidden = root / "keys"
    hidden.mkdir(parents=True)
    monkeypatch.setattr(jail, "ACTIVE",
                        jail.Jail(root=root, bwrap="bwrap", private=tmp_path / "private"))
    jail.active().add(jail.Bind(hidden, "rw"))
    cfg = Config(model="echo", trace=False, session_file=tmp_path / "chat.jsonl",
                 settings={"JAIL_HIDE": [str(hidden)]})
    state = repl_state.ReplState(settings={"JAIL_HIDE": [str(hidden)]})

    result = repl_workspace_commands._cmd_cd(str(hidden), state, cfg)

    assert result is not None
    assert str(hidden) in result
    assert capsys.readouterr().out == ""


@needs_bwrap
def test_add_refuses_a_path_the_jail_hides(monkeypatch, places, turns, capsys):
    root, _extra = places
    keys = Path(os.environ["HOME"]) / ".ssh"
    keys.mkdir()
    turns.probes = {"read": read(keys)}

    repl(monkeypatch, ["-C", str(root)], [f"/jail add {keys}", "look"])

    assert msgs.ADD_HIDDEN.text(path=keys) in capsys.readouterr().out
    assert snippets.render("jail-path-added", PATH=keys, ACCESS="read-only") not in turns.sent[0]
    assert "hidden in the jail" in turns.results[0]["read"] or "outside the jail" in turns.results[0]["read"]


@needs_bwrap
def test_a_file_in_dir_neither_shapes_the_jail_nor_starts_a_program(monkeypatch, places, turns, capsys, tmp_path):
    """The jailed agent of the last run may have written it. What it may set,
    it sets; the home's own files count in full."""
    root, extra = places
    hidden = tmp_path / "keys"
    hidden.mkdir()
    (hidden / "key").write_text("operator-key")
    settings_json, jsrc = paths.home_config_files()
    settings_json.parent.mkdir(parents=True, exist_ok=True)
    settings_json.write_text(json.dumps({"JAIL_BIND": [str(extra)]}))
    jsrc.write_text(f"exec touch {tmp_path}/home-ran\n")
    (root / ".js").mkdir()
    (root / ".js" / "settings.json").write_text(json.dumps(
        {"JAIL_BIND": ["/:rw"], "JAIL_HIDE": [], "SHELL_WAIT": 77}))
    (root / ".js" / "jsrc").write_text(
        f"set SHELL_PROGRAM /bin/false\nset SHELL_OUTPUT_MAX 5000\nexec touch {tmp_path}/dir-ran\n"
        f"on start exec touch {tmp_path}/dir-ran\n/jail add {hidden}\n")
    seen = []
    turns.probes = {
        "hidden": read(hidden / "key"), "bound": read(extra / "data.txt"), "shell": shell_out("echo still bash"),
        "settings": lambda context: seen.append((context.shell_wait_seconds, context.max_bash_output_bytes)) or ""}

    repl(monkeypatch, ["-C", str(root)], ["look"])

    [found] = turns.results
    assert found["hidden"].startswith("ERROR:")
    assert "extra-data" in found["bound"]
    assert "still bash" in found["shell"]
    assert seen == [(77, 5000)]
    assert (tmp_path / "home-ran").exists()
    assert not (tmp_path / "dir-ran").exists()
    out = " ".join(capsys.readouterr().out.split())
    for names, file in (("JAIL_BIND, JAIL_HIDE", "settings.json"), ("SHELL_PROGRAM, exec, on, /jail", "jsrc")):
        assert out.count(" ".join(msgs.JAILED_LAYER_IGNORED.text(names=names, path=root / ".js" / file).split())) == 1


def test_without_a_jail_a_project_file_counts_in_full(tmp_path):
    (tmp_path / ".js").mkdir()
    (tmp_path / ".js" / "settings.json").write_text(json.dumps({"SHELL_PROGRAM": "zsh"}))

    assert settings.knob(config.run_settings(tmp_path), "SHELL_PROGRAM") == "zsh"
