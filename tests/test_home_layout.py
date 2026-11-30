"""The home's Unix layout: where js writes what it records, the two links, a
home or project `.js/` of an earlier shape left unread, and what a run that
saves no chat writes."""
from __future__ import annotations

import json
import os
from types import SimpleNamespace

from js import capped_process, cli, home, paths, settings
from js.toolkit import ToolContext, plan


def _write(path, text=""):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_a_home_agent_is_listed_once_through_its_link(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    paths.ensure_home()
    _write(paths.home() / "agents" / "mine" / "01-prompt.md", "mine\n")
    assert (paths.global_agents_dir() / "mine" / "01-prompt.md").is_file()
    assert cli.main(["--list-agents", "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)
    rows = listed if isinstance(listed, list) else listed.get("agents", [])
    names = [row["name"] if isinstance(row, dict) else row for row in rows]
    assert names.count("mine") == 1


def test_the_links_are_left_alone_when_their_names_are_taken(tmp_path):
    (paths.home() / "agents").mkdir(parents=True)
    _write(paths.home() / "skills")
    paths.ensure_home()
    assert not (paths.home() / "agents").is_symlink() and (paths.home() / "skills").is_file()
    assert home.previous_layout() == ["agents"]


def test_a_fresh_home_is_not_of_a_previous_layout(tmp_path):
    paths.ensure_home()
    assert home.previous_layout() == []


def test_a_home_of_the_layout_before_etc_and_var_is_noted_once_and_not_read(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    _write(paths.home() / "agents" / "old" / "01-prompt.md", "old\n")
    _write(paths.home() / "sessions" / "-p" / "repl-2026-01-01-00-00" / "session.jsonl", "{}\n")
    _write(paths.home() / "auth" / "logins.toml")
    paths.ensure_home()
    home.note_old_layout()
    lines = [line for line in capsys.readouterr().err.splitlines() if str(paths.home()) in line]
    assert len(lines) == 1 and all(name in lines[0] for name in ("agents", "sessions", "auth"))
    assert "old" not in paths.agent_names(paths.agent_roots(tmp_path))


def _current_home():
    paths.ensure_home()
    _write(paths.home() / "var" / "sessions" / "-p" / "repl-2026-01-01-00-00" / "session.jsonl", "{}\n")


def test_an_empty_old_layout_directory_in_a_current_home_is_removed_and_js_starts(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    _current_home()
    (paths.home() / "work").mkdir()
    (paths.home() / "logs" / "deeper").mkdir(parents=True)

    assert cli.main(["--list-agents", "--json"]) == 0

    assert not (paths.home() / "work").exists() and not (paths.home() / "logs").exists()
    assert str(paths.home()) not in capsys.readouterr().err


def test_an_old_layout_directory_with_files_in_a_current_home_is_named_once_and_js_starts(
        tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    _current_home()
    kept = _write(paths.home() / "work" / "me" / "chat" / "notes.md", "notes\n")
    (paths.home() / "work" / "empty").mkdir()

    assert cli.main(["--list-agents", "--json"]) == 0

    assert kept.read_text(encoding="utf-8") == "notes\n"
    named = [line for line in capsys.readouterr().err.splitlines() if str(paths.home() / "work") in line]
    assert len(named) == 1
    assert home.previous_layout() == [] and home.settle_strays() == ["work"]


def test_a_home_wholly_in_the_old_layout_does_not_start(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _write(paths.home() / "sessions" / "-p" / "repl-2026-01-01-00-00" / "session.jsonl", "{}\n")
    (paths.home() / "work").mkdir()

    assert cli.main(["--list-agents", "--json"]) == 2

    assert (paths.home() / "work").is_dir() and home.previous_layout() == ["sessions", "work"]


def test_a_project_js_of_the_old_shape_is_noted_and_its_agents_are_not_read(tmp_path, monkeypatch, capsys):
    project = tmp_path / "project"
    (project / ".git").mkdir(parents=True)
    _write(project / ".js" / "agents" / "oldshape" / "01-prompt.md", "old\n")
    _write(project / ".js" / "etc" / "agents" / "newshape" / "01-prompt.md", "new\n")
    monkeypatch.chdir(project)
    assert paths.old_shape_layers() == (project / ".js",)
    home.note_old_layout()
    assert str(project / ".js") in capsys.readouterr().err
    names = paths.agent_names()
    assert "newshape" in names and "oldshape" not in names


def test_a_project_js_whose_old_names_are_the_links_is_of_the_new_shape(tmp_path, monkeypatch):
    project = tmp_path / "project"
    (project / ".git").mkdir(parents=True)
    (project / ".js" / "etc" / "agents").mkdir(parents=True)
    (project / ".js" / "lib" / "skills").mkdir(parents=True)
    paths.make_layer_links(project / ".js")
    monkeypatch.chdir(project)
    assert paths.old_shape_layers() == ()


def test_a_plan_goes_into_the_chat_that_wrote_it(tmp_path):
    chat = paths.sessions_root() / "-p" / "repl-2026-01-01-00-00"
    chat.mkdir(parents=True)
    context = ToolContext(cwd=tmp_path)
    context.configure_snapshot_store(chat / paths.SESSION_FILE)
    plan.plan(plan_name="rollout", version="v1", content="# r\n", context=context)
    assert (chat / "plans" / "rollout-v1.md").read_text() == "# r\n"


def test_a_killed_command_is_logged_under_var_log_by_default(monkeypatch):
    monkeypatch.setattr(settings, "live_value", lambda key: None)
    capped_process._log_kill(SimpleNamespace(args=["sleep", "9"], pid=os.getpid()), [os.getpid()])
    assert "sleep 9" in paths.kill_log_file().read_text()
    assert paths.kill_log_file() == paths.home() / "var" / "log" / "kill.log"


def test_events_of_a_saved_chat_go_into_it(tmp_path):
    from js import config
    session = paths.sessions_root() / "-p" / "repl-2026-01-01-00-00" / paths.SESSION_FILE
    assert config.events_log(session, "a") == session.parent / paths.EVENTS_LOG


def test_nothing_is_made_at_the_top_of_the_home_but_the_layout(tmp_path):
    paths.ensure_home()
    assert sorted(entry.name for entry in paths.home().iterdir()) == [
        "agents", "bin", "etc", "home", "lib", "skills", "tmp", "var"]
    for name in paths.PREVIOUS_LAYOUT_DIRS:
        assert not (paths.home() / name).is_dir() or (paths.home() / name).is_symlink()


def test_a_workspace_recorded_outside_home_is_replaced_and_nothing_is_made_there(tmp_path):
    from js import session_store
    chat = paths.sessions_root() / "-p" / "repl-2026-01-01-00-00"
    chat.mkdir(parents=True)
    (chat / paths.WORKSPACE_FILE).write_text("work/slim/repl-2026-01-01-00-00\n")
    workspace = session_store.work_dir("slim", chat / paths.SESSION_FILE)
    assert workspace == paths.chat_work_dir("slim", "repl-2026-01-01-00-00") and workspace.is_dir()
    assert not (paths.home() / "work").exists()
    assert (chat / paths.WORKSPACE_FILE).read_text() == "home/slim/repl-2026-01-01-00-00\n"
    assert session_store.work_dir("slim", chat / paths.SESSION_FILE) == workspace


def test_an_agents_link_to_elsewhere_is_noted(tmp_path, capsys):
    elsewhere = tmp_path / "my-agents"
    _write(elsewhere / "mine" / "01-prompt.md", "mine\n")
    paths.home().mkdir(parents=True, exist_ok=True)
    (paths.home() / "agents").symlink_to(elsewhere)
    paths.ensure_home()
    home.note_old_layout()
    err = capsys.readouterr().err
    assert str(paths.home() / "agents") in err and str(elsewhere) in err
