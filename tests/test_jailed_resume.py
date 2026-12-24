"""Named resumes and printed recipes retain the session's jail."""

import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from jail_probe import needs_bwrap
from test_agent_messages import _agent, _model, _repeat_cli, _repeats, js
from test_continue_recipe import _command, _requests

from js import (
    cli,
    command_line,
    jail,
    loop_controller,
    memory,
    prompt_run,
    runtime,
    session_catalog,
    session_picker,
    session_store,
)


@pytest.mark.parametrize("named", [True, False])
@pytest.mark.parametrize("jailed,override", [(True, None), (True, "override"), (False, None)])
def test_named_session_restores_recorded_jail(tmp_path, monkeypatch, named, jailed, override):
    root = tmp_path / "original root"
    root.mkdir()
    other = tmp_path / "override"
    other.mkdir()
    monkeypatch.chdir(root)
    path = session_store.claim(session_store.project_folder(root), "repl")
    session_catalog.record_session_start(path, cwd=root, command=["js", "-C", str(root)] if jailed else ["js"])
    entered = []
    monkeypatch.setattr(cli, "enter_run_directory", lambda cd: entered.append(cd) or 1)
    args = ["--session", path.parent.name if named else str(path)]
    if override:
        args += ["-C", str(other)]
    assert cli.main(args) == 1
    assert entered == [str(other) if override else str(root) if jailed else None]


def test_continue_uses_jail_root_not_current_directory(tmp_path, monkeypatch, capsys):
    root = tmp_path / "jail root"
    root.mkdir()
    nested = root / "nested"
    nested.mkdir()
    monkeypatch.chdir(nested)
    monkeypatch.setattr(jail, "active", lambda: SimpleNamespace(root=root))
    prompt_run.say_continue(runtime.Telemetry(None), "session", resume_prefix=None, agent=None, model=None)
    recipe = _command(capsys.readouterr().err)
    assert recipe[recipe.index("-C") + 1] == str(root)


def test_jailed_prompt_and_named_resume_reuse_the_same_session(tmp_path, monkeypatch, capsys):
    root = tmp_path / "project root"
    root.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    _requests(monkeypatch)
    active = []

    def enter(path, **kwargs):
        active[:] = [jail.Jail(root=path.resolve(), bwrap="bwrap", private=tmp_path / "private")]
        return active[0]

    monkeypatch.setattr(jail, "enter", enter)
    monkeypatch.setattr(jail, "active", lambda: active[0] if active else None)
    monkeypatch.setattr(runtime.T.STOCK_CONTEXT, "cwd", runtime.T.STOCK_CONTEXT.cwd)
    assert cli.main(["-C", str(root), "--session", "jail-test", "-p", "first"]) == 0
    recipe = _command(capsys.readouterr().err)
    assert recipe[recipe.index("-C") + 1] == str(root)
    path = session_store.project_folder(root) / "jail-test" / "session.jsonl"
    assert path.is_file()

    active.clear()
    monkeypatch.chdir(elsewhere)
    assert cli.main(["--session", "jail-test", "-p", "second"]) == 0
    recipe = _command(capsys.readouterr().err)
    assert recipe[recipe.index("-C") + 1] == str(root)
    assert active[0].root == root

    active.clear()
    monkeypatch.chdir(elsewhere)
    assert cli.main([*recipe[1:], "-p", "third"]) == 0
    assert active[0].root == root
    users = [msg["content"] for msg in memory.load_replay_messages(path) if msg["role"] == "user"]
    assert users == ["first", "second", "third"]


def test_continue_of_unjailed_run_has_no_c(monkeypatch, capsys):
    monkeypatch.setattr(jail, "active", lambda: None)
    prompt_run.say_continue(runtime.Telemetry(None), "session", resume_prefix=None, agent=None, model=None)
    assert "-C" not in _command(capsys.readouterr().err)


@pytest.fixture
def jails(tmp_path, monkeypatch):
    """The jail this process is in, in a list, entered without bubblewrap.
    The test starts in `elsewhere`, beside the jail's `root`."""
    active = []

    def enter(path, **_settings):
        active[:] = [jail.Jail(root=Path(path).resolve(strict=True), bwrap="bwrap", private=tmp_path / "private")]
        return active[0]

    monkeypatch.setattr(jail, "enter", enter)
    monkeypatch.setattr(jail, "active", lambda: active[0] if active else None)
    directory = _agent(tmp_path, monkeypatch, {"01-user.md": "%%HALT%%"})
    _model(monkeypatch, [])
    for name in ("root", "elsewhere"):
        (tmp_path / name).mkdir()
    monkeypatch.chdir(tmp_path / "elsewhere")
    active_after = SimpleNamespace(now=active, root=tmp_path / "root", user_file=directory / "01-user.md")
    return active_after


def _jailed_chat(jails, monkeypatch, *naming):
    """A chat started under -C and left empty, so its user files run when it
    is resumed; js is outside the jail again after it."""
    assert js(monkeypatch, "-C", str(jails.root), *naming) == 0
    jails.now.clear()
    monkeypatch.chdir(jails.root.parent / "elsewhere")
    [chat] = session_store.project_folder(jails.root).glob("*/session.jsonl")
    jails.user_file.write_text("%%LOOP%%")
    return chat


def _resume(jails, monkeypatch, naming):
    """The options that resume a jailed chat ``naming`` it, after what else that needs."""
    chat = _jailed_chat(jails, monkeypatch, *(("--session-key", "k") if naming == "--session-key" else ("--session", "jc")))
    if naming == "--session-key":
        monkeypatch.chdir(jails.root)
        return ["--session-key", "k"]
    if naming == "JS_SESSION":
        monkeypatch.setenv("JS_SESSION", str(chat))
    if naming == ".env":
        Path(".env").write_text(f"JS_SESSION={chat}\n")
    if naming == "picker":
        choice = session_picker.Choice(session_picker.RESUME, str(chat), cwd=str(jails.root), agent="voice", jailed=True)
        monkeypatch.setattr(session_picker, "pick_session", lambda cwd: choice)
        monkeypatch.setattr(cli.sys.stdout, "isatty", lambda: True, raising=False)
        return ["--session"]
    return {"--session": ["--session", "jc"], "--last": ["--last"]}.get(naming, [])


NAMINGS = ["--session", "--last", "--session-key", "JS_SESSION", ".env", "picker"]


@pytest.mark.parametrize("naming", NAMINGS)
def test_a_jailed_chat_and_its_repeats_are_jailed_however_it_is_named(jails, monkeypatch, naming):
    options = _resume(jails, monkeypatch, naming)
    repeats = _repeats(monkeypatch)
    assert js(monkeypatch, *options) == 0
    assert [each.root for each in jails.now] == [jails.root]
    [repeat] = repeats
    repeated = command_line.parser().parse_args(repeat["argv"])
    assert repeated.cd == str(jails.root)
    assert repeated.session is None and repeated.session_key is None and not repeated.last
    assert "JS_SESSION" not in repeat["env"]


@pytest.mark.parametrize("naming", NAMINGS)
def test_a_run_under_loop_tells_its_controller_the_jail_it_was_in(jails, tmp_path, monkeypatch, naming):
    options = _resume(jails, monkeypatch, naming)
    told = tmp_path / "told"
    told.write_text("")
    monkeypatch.setenv("JS_LOOP_CHILD", str(told))
    assert js(monkeypatch, *options) == loop_controller.LOOP_EXIT
    assert told.read_text() == str(jails.root)


def test_a_run_under_loop_with_no_jail_tells_its_controller_none(jails, tmp_path, monkeypatch):
    jails.user_file.write_text("%%LOOP%%")
    told = tmp_path / "told"
    told.write_text("")
    monkeypatch.setenv("JS_LOOP_CHILD", str(told))
    assert js(monkeypatch, "--session", "jc") == loop_controller.LOOP_EXIT
    assert told.read_text() == ""


@pytest.mark.parametrize("root", ["", "/the/jail"])
def test_loop_gives_a_fresh_run_the_jail_of_the_run_that_asked_for_it(monkeypatch, root):
    codes = iter([loop_controller.LOOP_EXIT, loop_controller.HALT_EXIT])
    commands = []

    def start(command, env, **_kwargs):
        commands.append(command[3:])
        if len(commands) == 1:
            Path(env["JS_LOOP_CHILD"]).write_text(root)
        return SimpleNamespace(communicate=lambda **_kw: None, returncode=next(codes))

    monkeypatch.setattr(loop_controller.subprocess, "Popen", start)
    monkeypatch.setattr(loop_controller.sys, "stdin", SimpleNamespace(isatty=lambda: True))
    argv = ["--session", "jc", "-q", "--loop", "3"]
    assert loop_controller.run(argv, "3", bench=None, prompt="go", settings={}) == 0
    assert commands == [["--session", "jc", "-q"], [*(["-C", root] if root else []), "-q"]]


def test_a_repeat_under_a_relative_c_names_the_whole_path(jails, monkeypatch):
    jails.user_file.write_text("%%LOOP%%")
    repeats = _repeats(monkeypatch)
    assert js(monkeypatch, "-C", "../root") == 0
    assert repeats[0]["argv"] == ["-C", str(jails.root)]


def test_the_env_file_in_the_jail_does_not_configure_the_run_that_resumes_it(jails, monkeypatch):
    _resume(jails, monkeypatch, "--session-key")
    _repeats(monkeypatch)
    (jails.root / ".env").write_text("JS_JAIL_BIND=/\n")
    (jails.root.parent / ".env").write_text("ABOVE=read\n")
    assert js(monkeypatch, "--session-key", "k") == 0
    assert "JS_JAIL_BIND" not in os.environ
    assert os.environ["ABOVE"] == "read"
    monkeypatch.delenv("ABOVE")


@pytest.mark.parametrize("options", [["--bench", "voice"], ["--list-agents"]])
def test_a_mode_that_opens_no_chat_does_not_enter_the_jail_of_js_session(jails, monkeypatch, options):
    _resume(jails, monkeypatch, "JS_SESSION")
    js(monkeypatch, *options)
    assert jails.now == []


def test_last_keeps_its_agent_where_the_jails_own_settings_name_another(jails, monkeypatch):
    _resume(jails, monkeypatch, "--last")
    _repeats(monkeypatch)
    monkeypatch.delenv("JS_DEFAULT_AGENT")
    for directory, agent in ((Path.cwd(), "voice"), (jails.root, "other")):
        (directory / ".js").mkdir()
        (directory / ".js" / "settings.json").write_text(f'{{"DEFAULT_AGENT": "{agent}"}}')
    ran = []
    original = prompt_run.run
    monkeypatch.setattr(prompt_run, "run", lambda *a, **kw: ran.append(kw["agent"]) or original(*a, **kw))
    assert js(monkeypatch, "--last") == 0
    assert ran == ["voice"] and [each.root for each in jails.now] == [jails.root]


def test_last_beside_the_name_of_a_jailed_chat_is_refused(jails, monkeypatch, capsys):
    _resume(jails, monkeypatch, "--session")
    assert js(monkeypatch, "--session", "jc", "--last") == 2
    assert cli.msgs.LAST_WITH_SESSION.text(option="--session") in capsys.readouterr().err


@needs_bwrap
def test_every_run_of_a_loop_over_a_jailed_chat_is_jailed(tmp_path, monkeypatch):
    """Real processes and a real jail: each run's user file looks for a file outside it."""
    root, outside = tmp_path / "root", tmp_path / "outside"
    root.mkdir()
    outside.write_text("")
    directory = _agent(tmp_path, monkeypatch, {"01-user.md": "%%HALT%%"})
    _repeat_cli("-C", "root", "--session", "jc")
    log = root / "log"
    (directory / "01-user.md").write_text(
        f"!{{sh test -e '{outside}' && echo host >> '{log}' || echo jailed >> '{log}'; "
        f"[ $(wc -l < '{log}') -lt 3 ] && echo '%%LOOP%%' || echo '%%HALT%%'}}")
    _repeat_cli("--last", "--loop", "5")
    assert log.read_text() == "jailed\n" * 3
