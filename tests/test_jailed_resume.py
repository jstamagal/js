"""Named resumes and printed recipes retain the session's jail."""

from types import SimpleNamespace

import pytest
from test_continue_recipe import _command, _requests

from js import cli, jail, memory, prompt_run, runtime, session_catalog, session_store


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
