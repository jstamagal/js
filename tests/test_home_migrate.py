"""`js migrate`: a home and a project `.js/` of the layout before etc/, lib/
and var/ moved into the current one, where the current code reads each part;
a dry run that changes nothing; refusal while in use; a run that stopped
finished by the next; and a revert that puts the tree back."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from js import cli, fset, home, home_migrate, oslock, paths, session_store
from js.home_migrate import HOME_RULES, Layer, rule_for

CHAT = ("-p", "repl-2026-01-01-00-00")
DIGEST = "ab" * 32


def _write(path: Path, text: str = "x\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout


def old_home(root: Path) -> Path:
    """A home in the layout before etc/ and var/, half made over by a run of
    the new code: its empty skeleton and a var/cache entry of its own."""
    h = root
    chat = h.joinpath("sessions", *CHAT)
    _write(h / "jsrc", 'fset THEME dark\nset CLEANUP_DIRS ["~/.js/work/*"]\n')
    _write(h / "agents" / "mine" / "01-prompt.md", "Work in ~/.js/work/mine; logs: $HOME/.js/logs/\n")
    (h / "agents" / "mine" / "skill").symlink_to("../../skills/s")
    (h / "agents" / "mine" / "chat.jsonl").symlink_to(chat / "session.jsonl")
    _write(h / "skills" / "s" / "SKILL.md", "---\nname: s\ndescription: s\n---\nbody\n")
    _write(h / "toolbox" / "count_words.py", "def count_words(text):\n    return len(text.split())\n")
    _write(h / "commands" / "go.md", "Go.\n")
    _write(h / "auth" / "logins.toml", "[local]\nprovider_base_url = \"http://127.0.0.1:1\"\n")
    _write(h / "config" / "themes" / "dark", "# dark\n")
    _write(h / "config" / "keybindings", "bind c-t reasoning_toggle\n")
    _write(h / "custom" / "body.md", "")
    _write(chat / "session.jsonl", '{"id":"1","parent":null,"kind":"mark","marker":"session_start"}\n')
    _write(chat / "workspace", "work/mine/repl-2026-01-01-00-00\n")
    _write(h / "cache" / "images" / DIGEST, "png")
    (chat / "images").mkdir()
    os.link(h / "cache" / "images" / DIGEST, chat / "images" / DIGEST)
    _write(h / "sessions" / "history.jsonl", "{}\n")
    _write(h / "logs" / "mine" / "mine-1.log", "log\n")
    _write(h / "state" / "mine" / "latest.json", '{"chat":"-p/repl-2026-01-01-00-00","session_name":"x"}\n')
    _write(h / "state" / "mine" / "debug.log", "{}\n")
    _write(h / "state" / "kill.log", "kill\n")
    _write(h / "state" / "commit-backups" / "1" / "patch", "p\n")
    _write(h / "cache" / "tmp" / "held" / "h1", "held\n")
    _write(h / "cache" / "models-cache.json", "{}\n")
    _write(h / "work" / "mine" / "repl-2026-01-01-00-00" / "notes.md", "n\n")
    _write(h / "work" / "notes" / "n.md", "note\n")
    _write(h / "plans" / "p-v1.md", "plan\n")
    _write(h / "probes" / "terminal" / "main-01.png", "png\n")
    _write(h / "stray.txt", "mine\n")
    for rel in ("etc/agents", "lib/skills", "var/sessions", "var/log", "var/lib", "home", "bin", "tmp"):
        (h / rel).mkdir(parents=True, exist_ok=True)
    _write(h / "var" / "cache" / "models-cache.json", "{new}\n")
    with closing(sqlite3.connect(h / "cache" / "sessions.sqlite")) as db:
        db.execute("CREATE TABLE sessions (id INTEGER PRIMARY KEY, path TEXT UNIQUE NOT NULL)")
        db.execute("INSERT INTO sessions (path) VALUES (?)", (str(chat / "session.jsonl"),))
        db.commit()
    return h


def manifest(root: Path, *, skip: tuple[str, ...] = ()) -> dict[str, tuple]:
    """Every path under ``root``: its kind, mode, link target or bytes, link
    count and mtime."""
    found = {}
    for top, dirs, files in os.walk(root):
        for name in dirs + files:
            path = Path(top, name)
            rel = path.relative_to(root).as_posix()
            if any(rel == s or rel.startswith(s + "/") for s in skip):
                continue
            info = path.lstat()
            if path.is_symlink():
                found[rel] = ("link", os.readlink(path))
            elif path.is_dir():
                found[rel] = ("dir", info.st_mode)
            else:
                found[rel] = ("file", info.st_mode, info.st_nlink, info.st_mtime_ns,
                              hashlib.sha256(path.read_bytes()).hexdigest())
    return found


@pytest.fixture
def layer(tmp_path):
    paths.configure_home(None)
    return Layer(old_home(paths.home()), True)


def test_every_top_level_directory_of_the_layout_before_has_a_place():
    for name in paths.PREVIOUS_LAYOUT_DIRS:
        assert rule_for(HOME_RULES, (name,), True) is not None or home_migrate._deeper(HOME_RULES, (name,)), name


@pytest.mark.parametrize(("old", "new"), [
    (("agents", "a"), lambda: paths.global_agents_dir() / "a"),
    (("skills", "s"), lambda: paths.global_skills_dir() / "s"),
    (("commands", "go.md"), lambda: paths.global_commands_dir() / "go.md"),
    (("toolbox", "t.py"), lambda: paths.global_toolbox_dir() / "t.py"),
    (("auth", "logins.toml"), lambda: paths.login_store_dir() / "logins.toml"),
    (("auth", ".env"), paths.global_env_file),
    (("config", "keybindings"), paths.keybindings_file),
    (("custom", "body.md"), lambda: paths.custom_dir() / "body.md"),
    (("sessions", "history.jsonl"), paths.prompt_history_file),
    (("sessions",), paths.sessions_root),
    (("logs", "transcript"), paths.transcript_root),
    (("state", "kill.log"), paths.kill_log_file),
    (("state", "commit-backups"), paths.commit_backups_dir),
    (("state", "jail"), paths.jail_private_root),
    (("state", "a", "latest.json"), lambda: paths.agent_cache_dir("a") / "latest.json"),
    (("state", "a", "debug.log"), lambda: paths.logs_root() / "a" / paths.EVENTS_LOG),
    (("cache", "tmp"), paths.tmp_root),
    (("cache", "images"), paths.shared_images_dir),
    (("cache", "models-cache.json"), paths.models_cache_file),
    (("cache", "modelsdotdev"), paths.model_catalog_dir),
    (("work", "notes"), paths.notes_dir),
    (("work", "a"), lambda: paths.work_dir() / "a"),
    (("plans",), paths.plans_dir),
    (("probes", "browser"), paths.browser_probes_dir),
    (("archive", "sessions"), lambda: paths.archive_root() / "sessions"),
    (("fset",), lambda: paths.etc_dir() / "fset"),
])
def test_each_old_path_maps_where_the_current_code_reads_it(tmp_path, old, new):
    layer = Layer(paths.home(), True)
    mapped = home_migrate.map_rel(layer, old, named=False)
    assert mapped is not None and paths.home().joinpath(*mapped) == new()


def test_a_dry_run_changes_nothing(layer, capsys):
    before = manifest(layer.root)
    assert home_migrate.run(layer, dry_run=True) == 0
    assert manifest(layer.root) == before
    assert capsys.readouterr().out


def test_after_the_migration_the_current_code_reads_every_part(layer, tmp_path):
    assert home_migrate.run(layer) == 0
    h = layer.root
    assert home.previous_layout() == []
    assert "mine" in paths.agent_names(paths.agent_roots(tmp_path))
    assert (paths.global_skills_dir() / "s" / "SKILL.md").is_file()
    assert (paths.global_toolbox_dir() / "count_words.py").is_file()
    assert (paths.login_store_dir() / "logins.toml").is_file()
    assert fset.theme_path("dark") == paths.etc_dir() / "themes" / "dark"
    chat = paths.sessions_root().joinpath(*CHAT)
    assert session_store.chats() == [chat / paths.SESSION_FILE]
    assert session_store.read_latest(paths.agent_cache_dir("mine")) == chat / paths.SESSION_FILE
    # A resume gets the workspace the chat had, moved with work/.
    workspace = session_store.work_dir("mine", chat / paths.SESSION_FILE)
    assert workspace == paths.work_dir() / "mine" / "repl-2026-01-01-00-00"
    assert (workspace / "notes.md").read_text() == "n\n"
    # The image's two names are still one file.
    assert os.path.samefile(paths.shared_image_path(DIGEST), paths.image_path(chat, DIGEST))
    # Links into the old places reach the same things in the new ones.
    agent = paths.global_agents_dir() / "mine"
    assert (agent / "chat.jsonl").resolve() == (chat / paths.SESSION_FILE).resolve()
    assert (agent / "skill" / "SKILL.md").is_file()
    # Old paths written in files name the new ones; through the links, agents/ still does.
    assert "~/.js/home/mine" in (agent / "01-prompt.md").read_text()
    assert "$HOME/.js/var/log/" in (agent / "01-prompt.md").read_text()
    assert '"~/.js/home/*"' in (h / "jsrc").read_text()
    assert (paths.notes_dir() / "n.md").is_file() and (paths.kill_log_file()).is_file()
    assert (paths.logs_root() / "mine" / paths.EVENTS_LOG).is_file()
    assert (paths.tmp_root() / "held" / "h1").is_file()
    # What the half-made home had in the way is kept in the journal.
    journal = home_migrate.journals(layer)[0].directory
    assert (journal / "displaced" / "var" / "cache" / "models-cache.json").read_text() == "{new}\n"
    assert (paths.models_cache_file()).read_text() == "{}\n"
    with closing(sqlite3.connect(paths.cache_root() / "sessions.sqlite")) as db:
        assert [row[0] for row in db.execute("SELECT path FROM sessions")] == [
            os.path.realpath(chat / paths.SESSION_FILE)]
    # What belongs to neither layout stays where it was.
    assert (h / "stray.txt").read_text() == "mine\n"
    assert home_migrate.run(layer) == 0
    assert len(home_migrate.journals(layer)) == 1


def test_a_revert_puts_every_path_back(layer):
    before = manifest(layer.root)
    assert home_migrate.run(layer) == 0
    assert home_migrate.revert(layer) == 0
    after = manifest(layer.root, skip=("var/lib/migrate",))
    # A rewritten file comes back by a rename: the same bytes, mode and times.
    assert after.keys() == before.keys()
    assert {rel for rel in before if before[rel] != after[rel]} <= {"cache/sessions.sqlite"}


def test_a_migration_that_stopped_is_finished_by_the_next(layer, monkeypatch):
    real_apply = home_migrate.apply
    calls = []

    def stop_after_ten(step, index, journal):
        calls.append(index)
        if len(calls) > 10:
            raise OSError("stopped")
        real_apply(step, index, journal)

    monkeypatch.setattr(home_migrate, "apply", stop_after_ten)
    assert home_migrate.run(layer) == 1
    assert home.previous_layout()
    monkeypatch.setattr(home_migrate, "apply", real_apply)
    assert home_migrate.run(layer) == 0
    assert home.previous_layout() == []
    assert session_store.chats() == [paths.sessions_root().joinpath(*CHAT) / paths.SESSION_FILE]
    assert "~/.js/home/mine" in (paths.global_agents_dir() / "mine" / "01-prompt.md").read_text()


def test_the_dry_run_of_a_migration_that_stopped_lists_each_step_once(layer, monkeypatch, capsys):
    real_apply = home_migrate.apply
    calls = []

    def stop_after_ten(step, index, journal):
        calls.append(index)
        if len(calls) > 10:
            raise OSError("stopped")
        real_apply(step, index, journal)

    monkeypatch.setattr(home_migrate, "apply", stop_after_ten)
    assert home_migrate.run(layer) == 1
    monkeypatch.setattr(home_migrate, "apply", real_apply)
    unfinished = home_migrate.journals(layer)[0]
    remaining = [step for index, step in enumerate(unfinished.steps) if index not in unfinished.done]
    # Written after it stopped: no step of its journal moves it.
    _write(layer.root / "worktrees" / "late" / "notes.md")
    capsys.readouterr()

    assert home_migrate.run(layer, dry_run=True) == 0

    shown = [line for line in capsys.readouterr().out.splitlines() if not line.startswith("***")]
    steps = [line for line in shown if not line.startswith(" ")]
    assert len(steps) == len(set(steps))
    for step in remaining:
        entry, fields = home_migrate.describe(layer, step)[0]
        assert entry.line(**fields) in steps
    assert any("worktrees" in line for line in steps)


def test_records_in_the_configuration_trees_keep_the_paths_they_were_written_with(layer):
    old = "worked in ~/.js/work/mine, logs in ~/.js/logs/\n"
    memory = _write(layer.root / "agents" / "mine" / "memory" / "2026-01-01.md", old)
    log = _write(layer.root / "agents" / "mine" / "runs.log", old)
    staying = _write(layer.root / "etc" / "agents" / "kept" / "memory" / "notes.md", old)

    assert home_migrate.run(layer) == 0

    agent = paths.global_agents_dir() / "mine"
    assert (agent / "memory" / "2026-01-01.md").read_text() == old
    assert (agent / "runs.log").read_text() == old
    assert staying.read_text() == old
    assert memory.resolve() == (agent / "memory" / "2026-01-01.md").resolve() and log.resolve() == (agent / "runs.log").resolve()
    # Its prompt beside them is configuration, and names the new paths.
    assert "~/.js/home/mine" in (agent / "01-prompt.md").read_text()


def test_a_dry_run_ends_with_what_outside_the_home_names_the_layout_before(layer, capsys):
    user = paths.user_home()
    script = _write(user / ".local" / "bin" / "sync-notes",
                    "#!/bin/sh\ncp notes ~/.js/work/notes/\ntail -f $HOME/.js/logs/run.log\nls ~/.js/workspace\n")
    instructions = _write(user / ".claude" / "CLAUDE.md", "Scratch goes in ~/.js/work.\nAgents: ~/.js/agents/x\n")
    binary = user / ".local" / "bin" / "tool"
    binary.write_bytes(b"\x7fELF\0\0~/.js/work/x\n")
    outside = {path: path.read_bytes() for path in (script, instructions, binary)}

    found = home_migrate.outside_references(layer)
    assert [(ref.path, ref.line) for ref in found] == [(script, 2), (script, 3), (instructions, 1)]
    assert [ref.new for ref in found] == ["~/.js/var/lib/notes", "$HOME/.js/var/log/run.log", "~/.js/home"]

    assert home_migrate.run(layer, dry_run=True) == 0
    out = capsys.readouterr().out
    tail = out[out.index(str(script)):]
    assert f"{script}:2" in tail and f"{script}:3" in tail and f"{instructions}:1" in tail
    # After the migration it still says so, and it changed nothing outside the home.
    assert home_migrate.run(layer) == 0
    assert home_migrate.run(layer, dry_run=True) == 0
    assert f"{instructions}:1" in capsys.readouterr().out
    assert {path: path.read_bytes() for path in outside} == outside


def test_a_held_chat_refuses_the_migration_and_nothing_moves(layer):
    before = manifest(layer.root)
    with oslock.hold_chat(layer.root.joinpath("sessions", *CHAT)):
        assert home_migrate.run(layer) == 1
    assert manifest(layer.root) == before


def test_a_linked_worktree_in_the_home_stays_attached_to_its_repository(layer, tmp_path):
    repo = tmp_path / "repo"
    _git("init", "-q", "-b", "main", str(repo))
    _git("-C", str(repo), "-c", "user.email=a@b", "-c", "user.name=a", "commit", "-q", "--allow-empty", "-m", "i")
    _git("-C", str(repo), "worktree", "add", "-q", str(layer.root / "worktrees" / "wt"), "-b", "wt")
    assert home_migrate.run(layer) == 0
    moved = paths.work_dir() / "worktrees" / "wt"
    assert str(moved) in _git("-C", str(repo), "worktree", "list")
    assert _git("-C", str(repo), "worktree", "prune", "-n", "-v") == ""
    assert _git("-C", str(moved), "rev-parse", "--abbrev-ref", "HEAD").strip() == "wt"


def test_a_chats_undo_copies_are_left_and_a_moved_virtualenv_is_named(layer):
    chat = layer.root.joinpath("sessions", *CHAT)
    written = f"gitdir: {layer.root}/work/repo/.git/worktrees/x\n"
    _write(chat / "undo" / "proj" / "12.00.00" / ".git", written)
    _write(chat / "undo" / "proj" / "12.00.00" / ".venv" / "pyvenv.cfg", "home = /usr/bin\n")
    _write(layer.root / "work" / "mine" / ".venv" / "pyvenv.cfg", "home = /usr/bin\n")
    the_plan = home_migrate.plan(layer)
    assert [path for path, _why in the_plan.left if path.name == ".venv"] == [paths.work_dir() / "mine" / ".venv"]
    assert home_migrate.run(layer) == 0
    moved = paths.sessions_root().joinpath(*CHAT, "undo", "proj", "12.00.00", ".git")
    assert moved.read_text() == written


def test_a_rewritten_file_keeps_its_hard_links(layer, tmp_path):
    prompt = layer.root / "agents" / "mine" / "01-prompt.md"
    outside = tmp_path / "prompt-elsewhere.md"
    os.link(prompt, outside)
    assert home_migrate.run(layer) == 0
    assert os.path.samefile(outside, paths.global_agents_dir() / "mine" / "01-prompt.md")
    assert "~/.js/home/mine" in outside.read_text()


@pytest.mark.parametrize(("relative", "inside"), [(".", True), ("work", True), ("../.js-other", False)])
def test_working_directory_guard_checks_the_layer_root_and_descendants(layer, relative, inside):
    directory = (layer.root / relative).resolve()
    directory.mkdir(exist_ok=True)
    before = manifest(layer.root)
    with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"],
                          cwd=directory, stdin=subprocess.PIPE) as process:
        assert (process.pid in home_migrate.working_in(layer.root)) == inside
        if inside:
            assert home_migrate.run(layer) == 1
            assert manifest(layer.root) == before


def test_dot_components_select_the_notes_rule(layer, tmp_path):
    outside = tmp_path / "outside"
    (outside / "nested").mkdir(parents=True)
    external_note = _write(outside / "notes/n.md", "outside")
    (layer.root / "work/link").symlink_to(outside / "nested")
    internal = _write(layer.root / "work/mine/n.md", "internal")
    _write(layer.root / "work/notes/n.md", "notes")
    prompt = _write(layer.root / "agents/mine/paths.md",
                    '"$JS_HOME/work/./notes/n.md"\n$JS_HOME/work/link/../notes/n.md\n'
                    '$JS_HOME/work/./notes/../mine/n.md\n')
    link = prompt.with_name("dots")
    link.symlink_to(f"{layer.root}/work/./notes/n.md")
    command_link = layer.root / "commands/external-note"
    command_link.symlink_to("../work/./link/../notes/n.md")
    assert command_link.resolve(strict=True) == external_note

    assert home_migrate.run(layer) == 0

    moved = paths.global_agents_dir() / "mine"
    assert (moved / prompt.name).read_text() == (
        '"$JS_HOME/var/lib/notes/n.md"\n$JS_HOME/home/link/../notes/n.md\n$JS_HOME/home/mine/n.md\n')
    assert (moved / link.name).resolve() == layer.root / "var/lib/notes/n.md"
    assert (layer.root / "etc/commands/external-note").resolve(strict=True) == external_note
    assert (layer.root / "home/mine/n.md").read_text() == "internal"
    assert not internal.exists()
    assert (layer.root / "home/link/../notes/n.md").read_bytes() == external_note.read_bytes()


def test_dot_components_do_not_select_a_rule_inside_a_moved_symlink(tmp_path):
    root = paths.configure_home(tmp_path / "profile")
    prompt = _write(root / "JS.md", '$JS_HOME/work/./notes/n.md\n')
    external_note = _write(tmp_path / "external/notes/n.md")
    (root / "work").symlink_to(external_note.parent.parent)

    assert home_migrate.run(Layer(root, True)) == 0

    assert prompt.read_text() == "$JS_HOME/home/notes/n.md\n"
    assert (root / "home/notes/n.md").resolve() == external_note


@pytest.mark.parametrize("tail", [
    "../../bin/target.md",
    "../../agents/mine/target.md",
    "../../logs/target.md",
    "../../unmapped/target.md",
    "../../../outside/target.md",
    "../../../outside/link/../target.md",
])
def test_rebased_parent_traversal_reaches_original_bytes_after_apply_and_revert(tmp_path, tail):
    root = paths.configure_home(tmp_path / "profile")
    layer = Layer(root, True)
    original = f"$JS_HOME/work/mine/{tail}"
    prompt = _write(root / "agents/mine/ref.md", original + "\n")
    _write(root / "work/mine/keep", "workspace")
    _write(tmp_path / "outside/target.md", "decoy")
    (tmp_path / "physical/nested").mkdir(parents=True)
    (tmp_path / "outside/link").symlink_to(tmp_path / "physical/nested")
    target = root / "work/mine" / tail
    _write(target.resolve(), "original target bytes")
    absolute = prompt.with_name("absolute")
    absolute.symlink_to(target)

    def contents(reference):
        return Path(reference.replace("$JS_HOME", str(root), 1)).read_bytes()

    assert contents(original) == absolute.read_bytes() == b"original target bytes"
    assert home_migrate.run(layer) == 0
    moved = root / "etc/agents/mine"
    rewritten = (moved / prompt.name).read_text().strip()
    assert rewritten.startswith("$JS_HOME/")
    assert contents(rewritten) == (moved / absolute.name).read_bytes() == b"original target bytes"
    assert not (root / "work").exists()

    assert home_migrate.revert(layer) == 0
    assert prompt.read_text() == original + "\n"
    assert os.readlink(absolute) == str(target)
    assert contents(original) == absolute.read_bytes() == b"original target bytes"


def test_a_home_of_the_layout_before_stops_js_and_gets_no_skeleton(layer, capsys, monkeypatch):
    monkeypatch.chdir(layer.root)
    before = manifest(layer.root)
    assert cli.main(["--list-agents"]) == 2
    assert "js migrate" in capsys.readouterr().err
    assert cli.main(["init"]) == 1
    assert manifest(layer.root) == before


def test_js_migrate_runs_from_the_command_line(layer, capsys):
    assert cli.main(["migrate", "--dry-run"]) == 0
    assert home.previous_layout()
    assert cli.main(["migrate"]) == 0
    assert home.previous_layout() == []
    assert cli.main(["--list-agents"]) == 0
    assert "mine" in capsys.readouterr().out


def test_a_project_js_of_the_old_shape_is_migrated(tmp_path, monkeypatch):
    project = tmp_path / "project"
    (project / ".git").mkdir(parents=True)
    _write(project / ".js" / "agents" / "projagent" / "01-prompt.md", "see ~/.js/work and ~/.js/agents/x\n")
    _write(project / ".js" / "toolbox" / "pt.py", "def pt():\n    return 1\n")
    _write(project / ".js" / "commands" / "go.md", "Go.\n")
    _write(project / ".js" / "jsrc", "set SUBAGENT_WORKERS_MAX 2\n")
    monkeypatch.chdir(project)
    assert paths.old_shape_layers() == (project / ".js",)
    assert cli.main(["migrate", str(project)]) == 0
    assert paths.old_shape_layers() == ()
    assert "projagent" in paths.agent_names()
    assert (project / ".js" / "bin" / "pt.py").is_file()
    assert (project / ".js" / "etc" / "commands" / "go.md").is_file()
    assert (project / ".js" / "etc" / "agents" / "projagent" / "01-prompt.md").read_text() == (
        "see ~/.js/home and ~/.js/agents/x\n")
    assert cli.main(["migrate", str(project), "--revert"]) == 0
    assert paths.old_shape_layers() == (project / ".js",)


def test_revert_conflict_can_be_resolved_and_retried(layer):
    before = manifest(layer.root, skip=("var/lib/migrate",))
    assert home_migrate.run(layer) == 0
    prompt = paths.global_agents_dir() / "mine" / "01-prompt.md"
    migrated = prompt.read_bytes()
    prompt.write_text("edited after migration\n")
    assert home_migrate.revert(layer) == 1
    journal = home_migrate.journals(layer)[0]
    assert not journal.reverted
    assert home_migrate.run(layer) == 1
    assert prompt.read_text() == "edited after migration\n"
    assert cli.main(["--list-agents"]) == 2
    prompt.write_bytes(migrated)
    assert home_migrate.revert(layer) == 0
    after = manifest(layer.root, skip=("var/lib/migrate",))
    assert after.keys() == before.keys()
    assert (layer.root / "agents/mine/01-prompt.md").read_text().startswith("Work in ~/.js/work/")


def test_two_migrations_in_the_same_second_keep_separate_journals(layer, monkeypatch):
    monkeypatch.setattr(home_migrate.time, "strftime", lambda _format: "2026-01-01T00-00-00")
    assert home_migrate.run(layer) == 0
    first = home_migrate.journals(layer)[0]
    _write(layer.root / "help/second.txt", "Second.\n")
    assert home_migrate.run(layer) == 0
    second, original = home_migrate.journals(layer)
    assert original == first
    assert second.directory != first.directory
    assert home_migrate.revert(layer) == 0
    assert (layer.root / "help/second.txt").read_text() == "Second.\n"
    assert home_migrate.revert(layer) == 0
    assert (layer.root / "commands/go.md").read_text() == "Go.\n"


def test_startup_refuses_an_incomplete_migration_after_moves_finish(layer, monkeypatch):
    real_apply = home_migrate.apply

    def stop_at_rewrite(step, index, journal):
        if step.kind == "rewrite":
            raise OSError("stopped after moves")
        real_apply(step, index, journal)

    monkeypatch.setattr(home_migrate, "apply", stop_at_rewrite)
    assert home_migrate.run(layer) == 1
    assert home.previous_layout() == []
    (layer.root / "commands").mkdir()
    before = manifest(layer.root)
    assert cli.main(["--list-agents"]) == 2
    assert cli.main(["init"]) == 2
    assert manifest(layer.root) == before
    monkeypatch.setattr(home_migrate, "apply", real_apply)
    assert cli.main(["migrate"]) == 0
    assert cli.main(["--list-agents"]) == 0


@pytest.mark.parametrize("complete", [False, True])
def test_release_journal_without_source_identities(tmp_path, complete, capsys):
    root = tmp_path / "legacy-release"
    paths.configure_home(root)
    layer = Layer(root, True)
    source = root / "commands"
    target = root / "etc/commands"
    moved = _write(target / "go.md", "original")
    directory = home_migrate.journals_dir() / "2026-11-29T12-00-00"
    # The release writer serialized the layer header and every original Step field.
    header = {"layer": str(root), "home": True}
    step = {"kind": "move", "path": str(source), "target": str(target),
            "before": "", "after": "", "edits": [], "lines": []}
    _write(directory / home_migrate.PLAN_FILE, json.dumps(header) + "\n" + json.dumps(step) + "\n")
    _write(directory / home_migrate.DONE_FILE, "0\ncomplete\n" if complete else "0\n")

    journal, = home_migrate.journals(layer)
    assert journal.complete == complete
    assert journal.done == {0}
    assert (home_migrate.startup_pending(layer) is None) == complete
    if not complete:
        before = manifest(root)
        assert cli.main(["--list-agents"]) == 2
        assert "js migrate --revert" in capsys.readouterr().err
        assert home_migrate.run(layer, dry_run=True) == 0
        assert "js migrate --revert" in capsys.readouterr().out
        assert home_migrate.run(layer) == 1
        assert manifest(root) == before

    before = manifest(root)
    assert home_migrate.revert(layer, dry_run=True) == 0
    assert "would refuse" in capsys.readouterr().out
    assert manifest(root) == before
    assert home_migrate.revert(layer) == 1
    capsys.readouterr()
    assert cli.main(["--list-agents"]) == 2
    recovery = capsys.readouterr().err
    assert "js migrate --revert" in recovery
    assert str(source) in recovery and str(target) in recovery
    assert moved.read_text() == "original"
    assert not source.exists()
    moved.parent.rename(source)  # The operator has identified and restored the original.
    assert home_migrate.revert(layer) == 0
    assert home_migrate.startup_pending(layer) is None
    assert (source / moved.name).read_text() == "original"
    assert home_migrate.run(layer) == 0
    assert moved.read_text() == "original"


@pytest.mark.parametrize("redirect", ["var", "var/lib/migrate", "etc", "var/cache"])
def test_redirected_migration_destination_is_refused_before_writing(tmp_path, redirect, capsys):
    root = paths.configure_home(tmp_path / "profile")
    source = _write(root / "commands/go.md", "original")
    _write(root / "logs/main.log", "original log")
    _write(root / "sessions/project/chat/session.jsonl")
    _write(root / "cache/sessions.sqlite")
    outside = tmp_path / "outside"
    _write(outside / "sentinel", "outside")
    link = root / redirect
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(outside, target_is_directory=True)
    before = manifest(root)
    external = manifest(outside)
    layer = Layer(root, True)

    assert home_migrate.run(layer, dry_run=True) == 0
    assert str(link) in capsys.readouterr().out
    assert home_migrate.run(layer) == 1
    assert manifest(root) == before
    assert manifest(outside) == external
    assert source.read_text() == "original"


def test_destination_orphan_wal_is_kept_separate_from_moved_index(layer, tmp_path):
    old = layer.root / "cache/sessions.sqlite"
    target = layer.root / "var/cache/sessions.sqlite"
    unrelated = tmp_path / "unrelated.sqlite"
    with closing(sqlite3.connect(old)) as db:
        db.execute("PRAGMA journal_mode=WAL")
    shutil.copyfile(old, unrelated)
    with closing(sqlite3.connect(unrelated)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("INSERT INTO sessions (path) VALUES ('unrelated')")
        db.commit()
        orphan_bytes = unrelated.with_suffix(".sqlite-wal").read_bytes()
    wal = target.with_suffix(".sqlite-wal")
    wal.write_bytes(orphan_bytes)

    assert home_migrate.run(layer) == 0
    journal, = home_migrate.journals(layer)
    saved = journal.directory / "displaced/var/cache/sessions.sqlite-wal"
    assert saved.read_bytes() == orphan_bytes
    with closing(sqlite3.connect(target)) as db:
        assert db.execute("SELECT path FROM sessions").fetchall() == [
            (str(layer.root.joinpath("var/sessions", *CHAT, "session.jsonl")),)
        ]
    assert home_migrate.revert(layer) == 0
    assert wal.read_bytes() == orphan_bytes
    assert not target.exists()
    assert old.is_file()


@pytest.mark.parametrize("destination_suffix", ["", "-shm"])
def test_source_orphan_wal_does_not_join_destination_index(layer, destination_suffix):
    source = layer.root / "cache/sessions.sqlite"
    target = layer.root / "var/cache/sessions.sqlite"
    source.rename(target.with_name(target.name + destination_suffix))
    source.with_suffix(".sqlite-wal").write_bytes(b"orphan")
    before = manifest(layer.root)

    assert home_migrate.run(layer) == 1
    assert manifest(layer.root) == before


def test_only_live_chat_workspace_and_links_are_rewritten(layer):
    chat = layer.root.joinpath("sessions", *CHAT)
    copy = _write(chat / "undo/nested/workspace", "work/mine\n")
    link = copy.with_name("link")
    original = layer.root / "work/mine"
    link.symlink_to(original)
    assert home_migrate.run(layer) == 0
    moved = paths.sessions_root().joinpath(*CHAT)
    assert (moved / "workspace").read_text().startswith("home/mine/")
    assert (moved / "undo/nested/workspace").read_text() == "work/mine\n"
    assert os.readlink(moved / "undo/nested/link") == str(original)


def test_quoted_reference_maps_the_full_path(layer):
    _write(layer.root / "state/agent with spaces/debug.log", "log\n")
    prompt = layer.root / "agents/mine/01-prompt.md"
    prompt.write_text('see "$JS_HOME/state/agent with spaces/debug.log"\n')
    assert home_migrate.run(layer) == 0
    assert (paths.global_agents_dir() / "mine/01-prompt.md").read_text() == (
        'see "$JS_HOME/var/log/agent with spaces/events.jsonl"\n'
    )


@pytest.mark.parametrize("wrong_schema", [False, True])
def test_a_malformed_index_does_not_stop_migration_or_revert(layer, wrong_schema):
    index = layer.root / "cache/sessions.sqlite"
    index.unlink()
    if wrong_schema:
        with closing(sqlite3.connect(index)) as db:
            db.execute("CREATE TABLE sessions (wrong_column TEXT)")
    else:
        index.write_bytes(b"not sqlite\x00")
    before = index.read_bytes()
    assert home_migrate.run(layer) == 0
    assert not (paths.cache_root() / "sessions.sqlite").exists()
    journal = home_migrate.journals(layer)[0].directory
    (saved,) = (journal / "invalid-index").glob("*/sessions.sqlite")
    assert saved.read_bytes() == before
    assert home_migrate.revert(layer) == 0
    assert index.read_bytes() == before



def test_revert_resumes_after_a_move_back_before_the_empty_directory_is_restored(layer, monkeypatch):
    assert home_migrate.run(layer) == 0
    mkdir = Path.mkdir
    target = paths.sessions_root()

    def stop_before_mkdir(self, *args, **kwargs):
        if self == target:
            raise OSError("interrupted after move back")
        return mkdir(self, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "mkdir", stop_before_mkdir)
        assert home_migrate.revert(layer) == 1
    assert not target.exists()
    assert (layer.root / "sessions").is_dir()
    assert home_migrate.revert(layer) == 0
    assert target.is_dir() and not list(target.iterdir())


def test_migration_replays_an_unrecorded_move_and_discards_a_torn_mark(layer, monkeypatch):
    def stop_during_mark(journal, word):
        with (journal / home_migrate.DONE_FILE).open("ab") as stream:
            stream.write(word.encode("ascii"))
        raise OSError("interrupted before writing the newline")

    with monkeypatch.context() as patch:
        patch.setattr(home_migrate, "_mark", stop_during_mark)
        assert home_migrate.run(layer) == 1
    journal = home_migrate.journals(layer)[0]
    assert not journal.done
    assert home_migrate.run(layer) == 0
    journal = home_migrate.journals(layer)[0]
    assert journal.done == set(range(len(journal.steps)))
    assert journal.complete
    assert home_migrate.revert(layer) == 0


def test_cache_quarantine_resumes_after_moving_the_database_before_its_sidecar(layer, monkeypatch):
    index = layer.root / "cache/sessions.sqlite"
    index.write_bytes(b"not sqlite\x00")
    _write(index.with_suffix(".sqlite-wal"), "sidecar")
    rename = home_migrate._rename

    def stop_before_sidecar(source, target, **kwargs):
        if source.name == "sessions.sqlite-wal" and "invalid-index" in target.parts:
            raise OSError("interrupted before sidecar move")
        return rename(source, target, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(home_migrate, "_rename", stop_before_sidecar)
        assert home_migrate.run(layer) == 1
    assert not (paths.cache_root() / index.name).exists()
    assert home_migrate.run(layer) == 0
    assert home_migrate.revert(layer) == 0
    assert index.read_bytes() == b"not sqlite\x00"
    assert index.with_suffix(".sqlite-wal").read_text() == "sidecar"


def test_revert_stops_when_an_unmarked_move_has_a_recreated_source(layer, monkeypatch):
    source = layer.root / "commands"
    target = layer.root / "etc/commands"
    apply = home_migrate.apply

    def stop_after_move(step, index, journal):
        apply(step, index, journal)
        if step.kind == "move" and step.path == str(source):
            _write(source / "new.md", "new")
            raise OSError("stopped before marking the move")

    with monkeypatch.context() as patch:
        patch.setattr(home_migrate, "apply", stop_after_move)
        assert home_migrate.run(layer) == 1
    assert home_migrate.revert(layer) == 1
    assert not home_migrate.journals(layer)[0].reverted
    assert (target / "go.md").read_text() == "Go.\n"
    assert (source / "new.md").read_text() == "new"
    source.rename(layer.root / "recreated-commands")
    assert home_migrate.revert(layer) == 0
    assert (source / "go.md").read_text() == "Go.\n"


@pytest.mark.parametrize("action", ["resume", "revert", "edited", "unrecorded", "bad-backup",
                                    "revert-after-complete", "snapshot", "direct"])
def test_recovering_a_recorded_partial_hard_link_rewrite(layer, tmp_path, monkeypatch, action):
    prompt = layer.root / "agents/mine/01-prompt.md"
    if action in ("snapshot", "direct"):
        root = paths.configure_home(tmp_path / "profile")
        layer = Layer(root, True)
        if action == "direct":
            _write(root / "bin/existing")
            prompt = root / "toolbox/prompt.py"
        else:
            prompt = root / "agents/mine/01-prompt.md"
        _write(prompt, "Work in $JS_HOME/work/mine; logs: $JS_HOME/logs/\n")
        monkeypatch.setattr(home_migrate, "_name_to_handle_at", None)
    alias = tmp_path / "alias.md"
    os.link(prompt, alias)
    before = alias.read_bytes()
    info = alias.stat()
    write = os.write
    def short_write(fd, data):
        opened = os.fstat(fd)
        if (opened.st_dev, opened.st_ino) == (info.st_dev, info.st_ino):
            data = data[:20]
            if action == "unrecorded":
                write(fd, data)
                raise OSError("write interrupted without a reported byte count")
        return write(fd, data)

    if action == "revert-after-complete":
        assert home_migrate.run(layer) == 0
    with monkeypatch.context() as patch:
        patch.setattr(os, "write", short_write)
        migrate = home_migrate.revert if action == "revert-after-complete" else home_migrate.run
        assert migrate(layer) == 1
    assert alias.read_bytes() != before
    if action in ("edited", "unrecorded", "bad-backup"):
        if action == "edited":
            alias.write_bytes(alias.read_bytes() + b"\nnew owner edits\n")
        elif action == "bad-backup":
            journal, = home_migrate.journals(layer)
            saved, = (journal.directory / "before").glob(f"*-{prompt.name}")
            saved.write_bytes(b"wrong backup")
        edited = alias.read_bytes()
        assert home_migrate.run(layer) == 1
        assert home_migrate.revert(layer) == 1
        assert alias.read_bytes() == edited
        return
    if action in ("resume", "direct"):
        assert home_migrate.run(layer) == 0
        assert b"/home/mine" in alias.read_bytes()
        moved = layer.root / "bin/prompt.py" if action == "direct" else prompt
        assert os.path.samefile(moved, alias)
    assert home_migrate.revert(layer) == 0
    assert os.path.samefile(prompt, alias)
    assert alias.read_bytes() == before
    assert alias.stat().st_mtime_ns == info.st_mtime_ns


@pytest.mark.parametrize("reverting", [False, True])
def test_short_write_of_already_matching_suffix_restores_mtime(layer, tmp_path, monkeypatch, reverting):
    prompt = _write(layer.root / "agents/mine/01-prompt.md", "$JS_HOME/work/mine with an unchanged suffix\n")
    alias = tmp_path / "alias.md"
    os.link(prompt, alias)
    os.utime(alias, ns=(1_700_000_000_123_456_789, 1_700_000_000_234_567_890))
    info = alias.stat()
    old = b"$JS_HOME/work/mine with an unchanged suffix\n"
    new = old.replace(b"/work/", b"/home/")
    if reverting:
        assert home_migrate.run(layer) == 0
    migrate, expected = (home_migrate.revert, old) if reverting else (home_migrate.run, new)
    write = os.write

    def short_write(fd, data):
        opened = os.fstat(fd)
        if (opened.st_dev, opened.st_ino) == (info.st_dev, info.st_ino):
            data = data[:20]
        return write(fd, data)

    with monkeypatch.context() as patch:
        patch.setattr(os, "write", short_write)
        assert migrate(layer) == 1
    assert alias.read_bytes() == expected
    assert alias.stat().st_mtime_ns != info.st_mtime_ns

    assert migrate(layer) == 0
    assert alias.stat().st_mtime_ns == info.st_mtime_ns
    assert alias.read_bytes() == expected
    moved = prompt if reverting else paths.global_agents_dir() / "mine" / prompt.name
    assert os.path.samefile(moved, alias)


@pytest.mark.parametrize("resume_first", [False, True])
def test_clock_rollback_does_not_hide_an_unfinished_journal(layer, monkeypatch, resume_first):
    monkeypatch.setattr(home_migrate.time, "strftime", lambda _fmt: "2026-11-30T00-00-00")
    assert home_migrate.run(layer) == 0
    _write(layer.root / "help/example", "new help")
    monkeypatch.setattr(home_migrate.time, "strftime", lambda _fmt: "2026-11-29T00-00-00")
    apply = home_migrate.apply

    def stop_after_move(step, index, journal):
        apply(step, index, journal)
        if step.kind == "move":
            raise OSError("stopped after the move")

    with monkeypatch.context() as patch:
        patch.setattr(home_migrate, "apply", stop_after_move)
        assert home_migrate.run(layer) == 1
    assert home.previous_layout() == []
    assert cli.main(["--list-agents"]) == 2
    if resume_first:
        assert home_migrate.run(layer) == 0
    assert home_migrate.revert(layer) == 0
    assert (layer.root / "help/example").read_text() == "new help"
    assert (layer.root / "etc/commands/go.md").is_file()


def test_cache_through_symlink_parent_is_not_quarantined(tmp_path):
    root = tmp_path / "profile"
    paths.configure_home(root)
    outside = tmp_path / "outside"
    index = _write(outside / "sessions.sqlite", "not sqlite")
    _write(root / "sessions/project/chat/session.jsonl")
    (root / "cache").symlink_to(outside, target_is_directory=True)
    assert home_migrate.run(Layer(root, True)) == 0
    assert index.read_text() == "not sqlite"


def test_malformed_wal_index_is_quarantined_byte_for_byte(layer):
    index = layer.root / "cache/sessions.sqlite"
    build = index.with_name("build.sqlite")
    with closing(sqlite3.connect(build)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE sessions (wrong_column TEXT)")
        db.commit()
        original = {}
        for suffix in ("", "-wal", "-shm"):
            source = build.with_name(build.name + suffix)
            dest = index.with_name(index.name + suffix)
            shutil.copyfile(source, dest)
            original[dest.name] = dest.read_bytes()
    assert home_migrate.run(layer) == 0
    journal = home_migrate.journals(layer)[0].directory
    (backup,) = (journal / "invalid-index").iterdir()
    assert {name: (backup / name).read_bytes() for name in original} == original
    assert home_migrate.revert(layer) == 0
    assert {name: index.with_name(name).read_bytes() for name in original} == original


def test_a_displaced_legacy_file_does_not_rewrite_its_winner(layer):
    loser = _write(layer.root / "auth/shared", "$JS_HOME/work/loser\n")
    _write(layer.root / "auth/extra", "extra")
    # The wildcard rule routes this file to the same destination.
    winner = _write(layer.root / "config/auth/shared", "$JS_HOME/work/winner\n")
    before = loser.read_bytes()
    assert home_migrate.run(layer) == 0
    assert (layer.root / "etc/auth/shared").read_text() == "$JS_HOME/home/winner\n"
    assert home_migrate.revert(layer) == 0
    assert loser.read_bytes() == before
    assert winner.read_text() == "$JS_HOME/work/winner\n"


def test_a_quoted_colon_list_rewrites_each_reference(layer):
    _write(layer.root / "state/agent with spaces/debug.log", "log")
    _write(layer.root / "JS.md", 'PATH="/bin:$JS_HOME/commands:$JS_HOME/state/agent with spaces/debug.log:/usr/bin"\n')
    assert home_migrate.run(layer) == 0
    assert (layer.root / "JS.md").read_text() == (
        'PATH="/bin:$JS_HOME/etc/commands:$JS_HOME/var/log/agent with spaces/events.jsonl:/usr/bin"\n'
    )



def test_resumed_quarantine_checks_the_moved_cache_parent(layer, tmp_path, monkeypatch):
    index = layer.root / "cache/sessions.sqlite"
    index.write_bytes(b"not sqlite")
    apply = home_migrate.apply

    def stop_before_index(step, index, journal):
        if step.kind == "index":
            raise OSError("stopped before opening the database")
        apply(step, index, journal)

    with monkeypatch.context() as patch:
        patch.setattr(home_migrate, "apply", stop_before_index)
        assert home_migrate.run(layer) == 1

    cache = paths.cache_root()
    saved = cache.rename(cache.with_name("saved-cache"))
    outside = tmp_path / "outside-cache"
    outside_index = _write(outside / index.name, "another unreadable database")
    cache.symlink_to(outside, target_is_directory=True)
    assert home_migrate.run(layer) == 1
    assert outside_index.read_text() == "another unreadable database"
    assert (saved / index.name).read_bytes() == b"not sqlite"
    cache.unlink()
    saved.rename(cache)
    assert home_migrate.run(layer) == 0


def test_unmarked_move_revert_preserves_a_replacement_destination(layer, monkeypatch):
    source = layer.root / "commands"
    target = layer.root / "etc/commands"
    saved = layer.root / "saved-commands"
    apply = home_migrate.apply

    def stop_after_move(step, index, journal):
        apply(step, index, journal)
        if step.kind == "move" and step.path == str(source):
            target.rename(saved)
            _write(target / "unrelated", "replacement")
            raise OSError("stopped before marking the move")

    with monkeypatch.context() as patch:
        patch.setattr(home_migrate, "apply", stop_after_move)
        assert home_migrate.run(layer) == 1
    assert home_migrate.revert(layer) == 1
    assert (target / "unrelated").read_text() == "replacement"
    assert not source.exists()
    target.rename(layer.root / "replacement-commands")
    saved.rename(target)
    assert home_migrate.revert(layer) == 0
    assert (source / "go.md").read_text() == "Go.\n"


def test_symlinked_index_sidecar_is_refused_before_moving_data(layer, tmp_path):
    outside = _write(tmp_path / "outside-wal", "unrelated")
    (layer.root / "cache/sessions.sqlite-wal").symlink_to(outside)
    before = manifest(layer.root)
    assert home_migrate.run(layer) == 1
    assert manifest(layer.root) == before
    assert outside.read_text() == "unrelated"


@pytest.mark.parametrize("interrupt", ["before-index", "before-commit", "before-mark", "after-mark"])
def test_index_revert_changes_only_rows_this_migration_updated(layer, monkeypatch, interrupt):
    old_index = layer.root / "cache/sessions.sqlite"
    old = str(layer.root / "sessions")
    new = str(layer.root / "var/sessions")
    original = [
        (1, f"{old}/{'/'.join(CHAT)}/session.jsonl"),
        (2, f"{old}/collision"),
        (3, f"{new}/collision"),
        (4, f"{new}/preexisting"),
    ]
    with closing(sqlite3.connect(old_index)) as db, db:
        db.execute("DELETE FROM sessions")
        db.executemany("INSERT INTO sessions VALUES (?, ?)", original)

    apply = home_migrate.apply

    def stop_at_index(step, index, journal):
        if step.kind != "index":
            return apply(step, index, journal)
        if interrupt == "before-mark":
            apply(step, index, journal)
        raise OSError("interrupted index")

    stage = home_migrate._stage_bytes

    def stop_after_record(path, *args):
        stage(path, *args)
        if path.name.startswith("index-") and path.suffix == ".json":
            raise OSError("interrupted before SQLite committed")

    with monkeypatch.context() as patch:
        if interrupt == "after-mark":
            assert home_migrate.run(layer) == 0
        else:
            if interrupt == "before-commit":
                patch.setattr(home_migrate, "_stage_bytes", stop_after_record)
            else:
                patch.setattr(home_migrate, "apply", stop_at_index)
            assert home_migrate.run(layer) == 1

    if interrupt == "before-commit":
        with closing(sqlite3.connect(paths.cache_root() / old_index.name)) as db:
            assert db.execute("SELECT id, path FROM sessions ORDER BY id").fetchall() == original
        assert home_migrate.run(layer) == 0

    if interrupt != "before-index":
        with closing(sqlite3.connect(paths.cache_root() / old_index.name)) as db, db:
            original.append((5, f"{new}/created-later"))
            db.execute("INSERT INTO sessions VALUES (?, ?)", original[-1])
    assert home_migrate.revert(layer) == 0
    with closing(sqlite3.connect(old_index)) as db:
        assert db.execute("SELECT id, path FROM sessions ORDER BY id").fetchall() == original


def test_quoted_path_with_literal_colon_and_path_list_both_migrate(layer):
    _write(layer.root / "state/agent:/debug.log", "log")
    config = _write(layer.root / "JS.md", 'FILE="$JS_HOME/state/agent:/debug.log"\n'
                    'PATH="$JS_HOME/commands:$JS_HOME/toolbox"\n')
    assert home_migrate.run(layer) == 0
    assert config.read_text() == ('FILE="$JS_HOME/var/log/agent:/events.jsonl"\n'
                                  'PATH="$JS_HOME/etc/commands:$JS_HOME/bin"\n')



def test_sidecar_added_after_plan_can_be_reverted_without_opening_the_index(layer, tmp_path, monkeypatch):
    apply = home_migrate.apply
    outside = _write(tmp_path / "late-outside-wal", "unrelated")
    sidecar = paths.cache_root() / "sessions.sqlite-wal"

    def add_sidecar(step, index, journal):
        if step.kind == "index":
            sidecar.symlink_to(outside)
        return apply(step, index, journal)

    with monkeypatch.context() as patch:
        patch.setattr(home_migrate, "apply", add_sidecar)
        assert home_migrate.run(layer) == 1
    assert home_migrate.revert(layer) == 0
    assert (layer.root / "cache/sessions.sqlite").is_file()
    assert outside.read_text() == "unrelated"


def test_legacy_unmarked_move_resume_refuses_a_replacement(layer, monkeypatch):
    source = layer.root / "commands"
    target = layer.root / "etc/commands"
    saved = layer.root / "saved-commands"
    apply = home_migrate.apply
    write_plan = home_migrate._write_plan

    def legacy_plan(plan):
        for step in plan.steps:
            if step.kind == "move" and step.path == str(source):
                step.source_inode = step.source_device = step.source_handle = None
        write_plan(plan)

    def stop_after_move(step, index, journal):
        if step.kind == "move" and step.path == str(source):
            # Reproduce the rename already performed by the older executable.
            source.rename(target)
            target.rename(saved)
            _write(target / "unrelated", "replacement")
            raise OSError("stopped before marking")
        apply(step, index, journal)

    with monkeypatch.context() as patch:
        patch.setattr(home_migrate, "_write_plan", legacy_plan)
        patch.setattr(home_migrate, "apply", stop_after_move)
        assert home_migrate.run(layer) == 1

    assert home_migrate.run(layer) == 1
    assert (target / "unrelated").read_text() == "replacement"
    assert not home_migrate.journals(layer)[0].complete
    target.rename(layer.root / "replacement-commands")
    saved.rename(source)
    assert home_migrate.revert(layer) == 0
    assert home_migrate.run(layer) == 0
    assert (target / "go.md").is_file()


def test_revert_checks_the_identity_of_a_completed_move(layer):
    assert home_migrate.run(layer) == 0
    source = layer.root / "commands"
    target = layer.root / "etc/commands"
    saved = target.rename(layer.root / "saved-commands")
    _write(target / "unrelated", "replacement")

    assert home_migrate.revert(layer) == 1
    assert (target / "unrelated").read_text() == "replacement"
    assert not source.exists()
    target.rename(layer.root / "replacement-commands")
    saved.rename(target)
    assert home_migrate.revert(layer) == 0
    assert (source / "go.md").is_file()


def test_existing_destination_index_sidecar_is_refused_before_moves(layer, tmp_path):
    outside = _write(tmp_path / "outside-wal", "unrelated")
    sidecar = paths.cache_root() / "sessions.sqlite-wal"
    sidecar.symlink_to(outside)
    before = manifest(layer.root)
    assert home_migrate.run(layer) == 1
    assert manifest(layer.root) == before
    sidecar.unlink()
    assert home_migrate.run(layer) == 0
    assert outside.read_text() == "unrelated"


def test_index_sidecar_is_checked_again_after_probe(layer, tmp_path, monkeypatch):
    outside = _write(tmp_path / "outside-wal", "unrelated")
    sidecar = paths.cache_root() / "sessions.sqlite-wal"
    probe = home_migrate._probe_index
    open_index = home_migrate._open_index

    def reject_live_open(database):
        assert database != paths.cache_root() / "sessions.sqlite"
        return open_index(database)

    def add_sidecar(*args):
        probe(*args)
        sidecar.symlink_to(outside)

    with monkeypatch.context() as patch:
        patch.setattr(home_migrate, "_probe_index", add_sidecar)
        patch.setattr(home_migrate, "_open_index", reject_live_open)
        assert home_migrate.run(layer) == 1
    assert sidecar.is_symlink()
    assert outside.read_text() == "unrelated"
    sidecar.unlink()
    assert home_migrate.run(layer) == 0


def test_quoted_existing_path_keeps_colon_dot_directory(layer):
    _write(layer.root / "state/dot:./debug.log", "log")
    config = _write(layer.root / "JS.md", 'FILE="$JS_HOME/state/dot:./debug.log"\n'
                    'PATH="$JS_HOME/state/dot:./debug.log:$JS_HOME/toolbox"\n')
    assert home_migrate.run(layer) == 0
    assert config.read_text() == ('FILE="$JS_HOME/var/log/dot:./events.jsonl"\n'
                                  'PATH="$JS_HOME/var/log/dot:./events.jsonl:$JS_HOME/bin"\n')



@pytest.mark.parametrize("kind", ["rewrite", "relink"])
def test_atomic_replacement_of_a_moved_entry_can_resume_and_revert(layer, monkeypatch, kind):
    source = layer.root / "commands/extra"
    target = layer.root / "etc/commands/extra"
    _write(target.with_name("existing"))
    original = str(layer.root / "work/mine")
    if kind == "rewrite":
        _write(source, original)
    else:
        source.symlink_to(original)
    apply = home_migrate.apply

    def stop_after_replacement(step, index, journal):
        apply(step, index, journal)
        if step.kind == kind and step.path == str(target):
            raise OSError("stopped after atomic replacement")

    with monkeypatch.context() as patch:
        patch.setattr(home_migrate, "apply", stop_after_replacement)
        assert home_migrate.run(layer) == 1
    assert home_migrate.run(layer) == 0
    assert home_migrate.revert(layer) == 0
    assert not os.path.lexists(target)
    restored = source.read_text() if kind == "rewrite" else os.readlink(source)
    assert restored == original


@pytest.mark.parametrize("resume_first", [False, True])
def test_unmarked_legacy_index_warns_and_keeps_rows(layer, monkeypatch, resume_first):
    apply = home_migrate.apply
    write_plan = home_migrate._write_plan
    warn = home_migrate.msgs.warn
    warnings = []

    def legacy_plan(plan):
        for step in plan.steps:
            if step.kind == "index":
                step.index_tracked = False
        write_plan(plan)

    def stop_after_untracked_index(step, index, journal):
        if step.kind == "index":
            with home_migrate._open_index(Path(step.path)) as db:
                home_migrate._reroot(db, step.before, step.target)
            raise OSError("stopped before marking legacy index")
        apply(step, index, journal)

    def remember(message, **fields):
        warnings.append(message)
        warn(message, **fields)

    with monkeypatch.context() as patch:
        patch.setattr(home_migrate, "_write_plan", legacy_plan)
        patch.setattr(home_migrate, "apply", stop_after_untracked_index)
        assert home_migrate.run(layer) == 1

    with closing(sqlite3.connect(paths.cache_root() / "sessions.sqlite")) as db:
        migrated_rows = db.execute("SELECT id, path FROM sessions ORDER BY id").fetchall()
    monkeypatch.setattr(home_migrate.msgs, "warn", remember)
    if resume_first:
        assert home_migrate.run(layer) == 0
        warnings.clear()
    assert home_migrate.revert(layer) == 0
    assert home_migrate.msgs.MIGRATE_INDEX_UNTRACKED in warnings
    with closing(sqlite3.connect(layer.root / "cache/sessions.sqlite")) as db:
        assert db.execute("SELECT id, path FROM sessions ORDER BY id").fetchall() == migrated_rows


@pytest.mark.parametrize("replace", ["cache-directory", "index-file", "commands"])
def test_resume_refuses_replacement_after_a_marked_move(tmp_path, monkeypatch, replace):
    root = paths.configure_home(tmp_path / "profile")
    layer = Layer(root, True)
    _write(root / "sessions/project/chat/session.jsonl")
    _write(root / "commands/go.md")
    old_db = root / "cache/sessions.sqlite"
    old_db.parent.mkdir()
    new_db = root / "var/cache/sessions.sqlite"
    old_path = str(root / "sessions/project/chat/session.jsonl")

    def make_index(path):
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE sessions (id INTEGER PRIMARY KEY, path TEXT UNIQUE NOT NULL)")
            db.execute("INSERT INTO sessions(path) VALUES (?)", (old_path,))

    make_index(old_db)
    apply = home_migrate.apply

    def stop_before_index(step, index, journal):
        if step.kind == "index":
            raise OSError("interrupted before opening the index")
        return apply(step, index, journal)

    with monkeypatch.context() as patch:
        patch.setattr(home_migrate, "apply", stop_before_index)
        assert home_migrate.run(layer) == 1
    target = {"cache-directory": new_db.parent, "index-file": new_db, "commands": root / "etc/commands"}[replace]
    saved = target.rename(root / "saved")
    if replace == "cache-directory":
        target.mkdir()
    if replace == "commands":
        _write(target / "replacement.md")
    else:
        make_index(new_db)
    before = new_db.read_bytes()

    assert home_migrate.run(layer) == 1
    assert not home_migrate.journals(layer)[0].complete
    assert new_db.read_bytes() == before
    target.rename(root / "replacement")
    saved.rename(target)
    assert home_migrate.run(layer) == 0
    assert home_migrate.revert(layer) == 0
    with closing(sqlite3.connect(old_db)) as db:
        assert db.execute("SELECT path FROM sessions").fetchall() == [(old_path,)]


@pytest.mark.parametrize("interruption", ["before-aside", "unmarked-aside", "marked-aside"])
def test_resume_follows_a_moved_entry_into_displaced(layer, monkeypatch, interruption):
    old = _write(layer.root / "auth/shared", "first")
    _write(layer.root / "config/auth/shared", "second")
    apply = home_migrate.apply

    def stop_at_displacement(step, index, journal):
        if interruption != "marked-aside" and step.kind == "aside" and step.path == str(layer.root / "etc/auth/shared"):
            if interruption == "unmarked-aside":
                apply(step, index, journal)
            raise OSError("interrupted while setting aside the first move")
        if interruption == "marked-aside" and step.kind == "move" and step.path == str(layer.root / "config/auth/shared"):
            raise OSError("interrupted after marking the aside")
        return apply(step, index, journal)

    with monkeypatch.context() as patch:
        patch.setattr(home_migrate, "apply", stop_at_displacement)
        assert home_migrate.run(layer) == 1
    journal = home_migrate.journals(layer)[0]
    live = layer.root / "etc/auth/shared"
    aside = next(step for step in journal.steps if step.kind == "aside" and step.path == str(live))
    occupied = live if interruption == "before-aside" else Path(aside.target)
    saved = occupied.rename(layer.root / "saved-original")
    _write(occupied, "replacement")
    assert home_migrate.run(layer) == 1
    assert home_migrate.journals(layer)[0].done == journal.done
    assert occupied.read_text() == "replacement"
    occupied.rename(layer.root / "saved-replacement")
    saved.rename(occupied)
    assert home_migrate.run(layer) == 0
    assert (layer.root / "etc/auth/shared").read_text() == "second"
    assert home_migrate.revert(layer) == 0
    assert old.read_text() == "first"



def test_resume_refuses_a_pending_rewrite_through_an_untracked_completed_move(layer, monkeypatch):
    prompt = layer.root / "agents/mine/01-prompt.md"
    before = prompt.read_bytes()
    write_plan = home_migrate._write_plan
    apply = home_migrate.apply

    def legacy_plan(plan):
        for step in plan.steps:
            if step.kind == "move" and step.path == str(layer.root / "agents"):
                step.source_inode = step.source_device = step.source_handle = None
        write_plan(plan)

    def stop_before_rewrite(step, index, journal):
        if step.kind == "rewrite":
            raise OSError("interrupted before rewriting the prompt")
        return apply(step, index, journal)

    with monkeypatch.context() as patch:
        patch.setattr(home_migrate, "_write_plan", legacy_plan)
        patch.setattr(home_migrate, "apply", stop_before_rewrite)
        assert home_migrate.run(layer) == 1
    assert home_migrate.run(layer) == 1
    assert not home_migrate.journals(layer)[0].complete
    assert prompt.read_bytes() == before


@pytest.mark.parametrize("individual", [False, True])
def test_older_index_step_requires_evidence_for_the_database(tmp_path, monkeypatch, individual):
    root = paths.configure_home(tmp_path / "profile")
    layer = Layer(root, True)
    record = _write(root / "sessions/project/chat/session.jsonl")
    source = root / "cache/sessions.sqlite"
    target = root / "var/cache/sessions.sqlite"
    source.parent.mkdir()
    if individual:
        _write(target.with_name("existing"))

    def seed(path):
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE sessions (path TEXT UNIQUE)")
            db.execute("INSERT INTO sessions VALUES (?)", (str(record),))

    seed(source)
    write_plan = home_migrate._write_plan
    apply = home_migrate.apply

    def old_plan(plan):
        for step in plan.steps:
            if step.kind == "index":
                step.source_inode = step.source_device = step.source_handle = None
        write_plan(plan)

    def stop_at_index(step, index, journal):
        if step.kind == "index":
            raise OSError("interrupted before updating the index")
        apply(step, index, journal)

    with monkeypatch.context() as patch:
        patch.setattr(home_migrate, "_write_plan", old_plan)
        patch.setattr(home_migrate, "apply", stop_at_index)
        assert home_migrate.run(layer) == 1

    saved = target.rename(root / "saved-database")
    seed(target)
    before = target.read_bytes()

    def must_not_open(*args, **kwargs):
        pytest.fail("migration opened the unverified SQLite file")

    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, "connect", must_not_open)
        assert home_migrate.run(layer) == int(individual)
        assert target.read_bytes() == before
        if not individual:
            assert home_migrate.revert(layer) == 0
            assert source.read_bytes() == before
    if individual:
        target.rename(root / "saved-replacement")
        saved.rename(target)
        assert home_migrate.run(layer) == 0
        with closing(sqlite3.connect(target)) as db:
            assert db.execute("SELECT path FROM sessions").fetchall() == [
                (str(root / "var/sessions/project/chat/session.jsonl"),)]
        assert home_migrate.revert(layer) == 0
        with closing(sqlite3.connect(source)) as db:
            assert db.execute("SELECT path FROM sessions").fetchall() == [(str(record),)]


def test_revert_preserves_replacement_in_displaced_files(layer):
    original = _write(layer.root / "auth/shared", "first")
    winner = _write(layer.root / "config/auth/shared", "second")
    assert home_migrate.run(layer) == 0
    journal = home_migrate.journals(layer)[0]
    step = next(step for step in journal.steps if step.kind == "aside" and step.path.endswith("/etc/auth/shared"))
    displaced = Path(step.target)
    saved = displaced.rename(layer.root / "saved-displaced")
    _write(displaced, "unrelated replacement")

    assert home_migrate.revert(layer) == 1
    assert displaced.read_text() == "unrelated replacement"
    assert not original.exists()
    displaced.rename(layer.root / "saved-replacement")
    saved.rename(displaced)
    assert home_migrate.revert(layer) == 0
    assert original.read_text() == "first"
    assert winner.read_text() == "second"


@pytest.mark.parametrize("individual", [False, True])
def test_revert_older_aside_uses_only_exact_earlier_move_identity(layer, individual):
    original = _write(layer.root / "auth/shared", "first")
    _write(layer.root / "config/auth/shared", "second")
    dest = layer.root / "etc/auth/shared"
    if individual:
        _write(dest.with_name("existing"))
    assert home_migrate.run(layer) == 0
    journal = home_migrate.journals(layer)[0]
    plan_file = journal.directory / home_migrate.PLAN_FILE
    lines = plan_file.read_text().splitlines()
    rows = [json.loads(line) for line in lines[1:]]
    aside = next(row for row in rows if row["kind"] == "aside" and row["path"] == str(dest))
    aside.pop("source_inode")
    aside.pop("source_device")
    aside.pop("source_handle")
    plan_file.write_text(lines[0] + "\n" + "".join(json.dumps(row) + "\n" for row in rows))

    assert home_migrate.revert(layer) == int(not individual)
    if not individual:
        backup = Path(aside["target"])
        assert backup.read_text() == "first"
        assert not original.exists()
        backup.rename(dest)
        assert home_migrate.revert(layer) == 0
    assert original.read_text() == "first"


def _reuse_device_inode(monkeypatch, path, original):
    """Use actual handle evidence even on a filesystem whose allocator picks a new inode."""
    identity = home_migrate._identity
    observed = identity(path)
    assert observed[2] != original[2]
    if observed[:2] == original[:2]:
        return

    def same_inode(candidate):
        observed = identity(candidate)
        return original[:2] + observed[2:] if candidate == path else observed

    monkeypatch.setattr(home_migrate, "_identity", same_inode)


@pytest.mark.parametrize("phase", ["apply", "resume", "revert"])
def test_displaced_file_rejects_reused_inode_with_different_contents(layer, monkeypatch, phase):
    _write(layer.root / "auth/shared", "original")
    _write(layer.root / "config/auth/shared", "winner")
    live = layer.root / "etc/auth/shared"
    apply = home_migrate.apply

    def stop_at_aside(step, index, journal):
        if step.kind == "aside" and step.path == str(live):
            if phase == "resume":
                apply(step, index, journal)
            raise OSError("interrupted at displacement")
        return apply(step, index, journal)

    if phase == "revert":
        assert home_migrate.run(layer) == 0
    else:
        with monkeypatch.context() as patch:
            patch.setattr(home_migrate, "apply", stop_at_aside)
            assert home_migrate.run(layer) == 1

    journal = home_migrate.journals(layer)[0]
    aside = next(step for step in journal.steps if step.kind == "aside" and step.path == str(live))
    replaced = live if phase == "apply" else Path(aside.target)
    original = home_migrate._identity(replaced)
    replaced.unlink()
    _write(replaced, "replacement contents")
    _reuse_device_inode(monkeypatch, replaced, original)

    operation = home_migrate.revert if phase == "revert" else home_migrate.run
    assert operation(layer) == 1
    assert replaced.read_text() == "replacement contents"
    after = home_migrate.journals(layer)[0]
    assert after.done == journal.done
    assert not after.reverted


@pytest.mark.parametrize("committed", [False, True])
def test_index_resume_rejects_reused_inode_without_opening_sqlite(tmp_path, monkeypatch, committed):
    root = paths.configure_home(tmp_path / "profile")
    layer = Layer(root, True)
    chat = _write(root / "sessions/project/chat/session.jsonl")
    old_db = root / "cache/sessions.sqlite"
    new_db = root / "var/cache/sessions.sqlite"

    def seed(path, row):
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE sessions (path TEXT UNIQUE)")
            db.execute("INSERT INTO sessions VALUES (?)", (str(row),))

    seed(old_db, chat)
    apply = home_migrate.apply

    def stop_at_index(step, index, journal):
        if step.kind == "index":
            if committed:
                apply(step, index, journal)
            raise OSError("interrupted at index")
        return apply(step, index, journal)

    with monkeypatch.context() as patch:
        patch.setattr(home_migrate, "apply", stop_at_index)
        assert home_migrate.run(layer) == 1
    original = home_migrate._identity(new_db)
    new_db.unlink()
    seed(new_db, root / "sessions/unrelated/session.jsonl")
    replacement = new_db.read_bytes()
    _reuse_device_inode(monkeypatch, new_db, original)

    def must_not_open(*args, **kwargs):
        pytest.fail("SQLite opened a replacement database")

    monkeypatch.setattr(sqlite3, "connect", must_not_open)
    assert home_migrate.run(layer) == 1
    assert new_db.read_bytes() == replacement


@pytest.mark.parametrize("reuse_inode", [False, True])
def test_revert_checks_every_quarantined_sidecar_before_restoring(layer, monkeypatch, reuse_inode):
    index = layer.root / "cache/sessions.sqlite"
    index.write_bytes(b"invalid database")
    wal = index.with_suffix(".sqlite-wal")
    _write(wal, "original WAL")
    assert home_migrate.run(layer) == 0
    journal = home_migrate.journals(layer)[0]
    (backup_wal,) = (journal.directory / "invalid-index").glob("*/sessions.sqlite-wal")
    original = home_migrate._identity(backup_wal)
    saved = backup_wal.rename(layer.root / "saved-wal")
    _write(backup_wal, "replacement WAL")

    with monkeypatch.context() as patch:
        if reuse_inode:
            _reuse_device_inode(patch, backup_wal, original)
        assert home_migrate.revert(layer) == 1
    assert backup_wal.read_text() == "replacement WAL"
    assert backup_wal.with_name(index.name).read_bytes() == b"invalid database"
    assert not (paths.cache_root() / index.name).exists()
    assert not (paths.cache_root() / wal.name).exists()
    backup_wal.rename(layer.root / "saved-replacement")
    saved.rename(backup_wal)
    assert home_migrate.revert(layer) == 0
    assert wal.read_text() == "original WAL"


@pytest.mark.parametrize("interrupt", [False, True])
@pytest.mark.parametrize("whole", [False, True])
def test_live_sqlite_checkpoint_can_consume_original_sidecars(layer, tmp_path, monkeypatch, interrupt, whole):
    if whole:
        (paths.cache_root() / "models-cache.json").unlink()
    old = layer.root / "cache/sessions.sqlite"
    new = paths.cache_root() / old.name
    old_path = str(layer.root.joinpath("sessions", *CHAT, "session.jsonl"))
    with closing(sqlite3.connect(tmp_path / "wal-source.sqlite")) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE sessions (path TEXT UNIQUE)")
        db.execute("INSERT INTO sessions VALUES (?)", (old_path,))
        db.commit()
        for suffix in ("", "-wal", "-shm"):
            shutil.copyfile(tmp_path / ("wal-source.sqlite" + suffix), old.with_name(old.name + suffix))

    apply = home_migrate.apply

    def interrupt_after_checkpoint(step, index, journal):
        apply(step, index, journal)
        if step.kind == "index":
            raise OSError("stopped after committing the index")

    if interrupt:
        with monkeypatch.context() as patch:
            patch.setattr(home_migrate, "apply", interrupt_after_checkpoint)
            assert home_migrate.run(layer) == 1
    assert home_migrate.run(layer) == 0
    assert not new.with_suffix(".sqlite-wal").exists()
    with closing(sqlite3.connect(new)) as db:
        assert db.execute("SELECT path FROM sessions").fetchall() == [(str(paths.sessions_root().joinpath(*CHAT, "session.jsonl")),)]
    assert home_migrate.revert(layer) == 0
    with closing(sqlite3.connect(old)) as db:
        assert db.execute("SELECT path FROM sessions").fetchall() == [(old_path,)]


def test_legacy_index_transaction_with_only_device_and_inode_is_not_replayed(layer, monkeypatch):
    assert home_migrate.run(layer) == 0
    journal = home_migrate.journals(layer)[0]
    (changes,) = journal.directory.glob("index-[0-9]*.json")
    record = json.loads(changes.read_bytes())
    record["database"] = record["database"][:2]
    changes.write_text(json.dumps(record))
    before = (paths.cache_root() / "sessions.sqlite").read_bytes()

    def must_not_open(*args, **kwargs):
        pytest.fail("rollback opened a database from an unverified legacy transaction")

    monkeypatch.setattr(sqlite3, "connect", must_not_open)
    assert home_migrate.revert(layer) == 0
    assert (layer.root / "cache/sessions.sqlite").read_bytes() == before


def test_handle_lookup_retries_with_fid_after_unsupported_default(tmp_path, monkeypatch):
    flags_seen = []

    def lookup(dir_fd, path, buffer, mount, flags):
        flags_seen.append(flags)
        if flags == 0:
            home_migrate.ctypes.set_errno(home_migrate.errno.EOPNOTSUPP)
            return -1
        handle = buffer._obj
        handle.size = 1
        handle.kind = 7
        handle.data[0] = 0xAB
        return 0

    monkeypatch.setattr(home_migrate, "_name_to_handle_at", lookup)
    assert home_migrate._file_handle(tmp_path) == "7:ab"
    assert flags_seen == [0, 0x200]


@pytest.mark.parametrize("libc_symbol", [False, True])
def test_quiescent_migration_and_revert_without_filesystem_handles(layer, monkeypatch, libc_symbol):
    def unsupported(*args):
        home_migrate.ctypes.set_errno(home_migrate.errno.EOPNOTSUPP)
        return -1

    monkeypatch.setattr(home_migrate, "_name_to_handle_at", unsupported if libc_symbol else None)
    _write(layer.root / "etc/commands/stay", "existing")
    launch = _write(layer.root / "commands/launch", "$JS_HOME/commands")
    os.link(launch, layer.root / "stray-hardlink")
    before = manifest(layer.root, skip=("var/lib/migrate",))
    assert home_migrate.run(layer) == 0
    target = layer.root / "etc/commands/launch"
    assert target.read_text() == "$JS_HOME/etc/commands"
    assert os.path.samefile(target, layer.root / "stray-hardlink")
    assert home_migrate.revert(layer) == 0
    assert manifest(layer.root, skip=("var/lib/migrate",)) == before


def test_interrupted_directory_snapshot_refuses_to_resume_but_can_revert(tmp_path, monkeypatch):
    monkeypatch.setattr(home_migrate, "_name_to_handle_at", None)
    root = paths.configure_home(tmp_path / "profile")
    layer = Layer(root, True)
    source = root / "commands"
    dest = root / "etc/commands"
    _write(source / "go.md")
    apply = home_migrate.apply

    def stop_after_move(step, index, journal):
        apply(step, index, journal)
        if step.kind == "move" and step.path == str(source):
            raise OSError("interrupted at directory rename")

    with monkeypatch.context() as patch:
        patch.setattr(home_migrate, "apply", stop_after_move)
        assert home_migrate.run(layer) == 1
    assert home_migrate.run(layer) == 1
    saved = dest.rename(root / "saved")
    _write(dest / "unrelated")
    assert home_migrate.revert(layer) == 1
    assert (dest / "unrelated").is_file()
    dest.rename(root / "replacement")
    saved.rename(dest)
    assert home_migrate.revert(layer) == 0
    assert (source / "go.md").is_file()


@pytest.mark.parametrize("existing_wal,committed", [(False, False), (True, False), (False, True)])
def test_index_resume_preserves_a_new_or_replaced_wal_carried_by_the_cache(tmp_path, monkeypatch, existing_wal, committed):
    root = paths.configure_home(tmp_path / "profile")
    layer = Layer(root, True)
    moved = root / "var/cache/sessions.sqlite"
    legacy = root / "cache/sessions.sqlite"
    chat = _write(root / "sessions/project/chat/session.jsonl")
    legacy.parent.mkdir()
    with closing(sqlite3.connect(legacy)) as db, db:
        db.execute("CREATE TABLE sessions (path TEXT UNIQUE)")
        db.execute("INSERT INTO sessions VALUES (?)", (str(chat),))
    if existing_wal:
        _write(legacy.with_suffix(".sqlite-wal"), "original WAL")
    apply = home_migrate.apply

    def stop_at_index(step, index, journal):
        if step.kind == "index":
            if committed:
                apply(step, index, journal)
            raise OSError("interrupted at SQLite")
        apply(step, index, journal)

    with monkeypatch.context() as patch:
        patch.setattr(home_migrate, "apply", stop_at_index)
        assert home_migrate.run(layer) == 1
    wal = moved.with_suffix(".sqlite-wal")
    if existing_wal:
        wal.rename(root / "saved-wal")
    _write(wal, "unrelated WAL")

    def must_not_open(*args, **kwargs):
        pytest.fail("opened SQLite with an unverified sidecar")

    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, "connect", must_not_open)
        assert home_migrate.run(layer) == 1
    assert wal.read_text() == "unrelated WAL"
    wal.unlink()
    if existing_wal:
        (root / "saved-wal").rename(wal)
    assert home_migrate.run(layer) == 0
    assert home_migrate.revert(layer) == 0


def test_legacy_directory_inode_alone_does_not_authorize_resume_or_revert(tmp_path, monkeypatch):
    root = paths.configure_home(tmp_path / "profile")
    layer = Layer(root, True)
    source = root / "commands"
    dest = root / "etc/commands"
    _write(source / "go.md")
    apply = home_migrate.apply
    write_plan = home_migrate._write_plan

    def inode_only_plan(plan):
        for step in plan.steps:
            if step.kind == "move" and step.path == str(source):
                step.source_handle = None
        write_plan(plan)

    def interrupt(step, index, journal):
        if step.kind == "move" and step.path == str(source):
            source.rename(dest)
        elif index > 1:
            raise OSError("interrupted after marking the directory move")
        else:
            apply(step, index, journal)

    with monkeypatch.context() as patch:
        patch.setattr(home_migrate, "_write_plan", inode_only_plan)
        patch.setattr(home_migrate, "apply", interrupt)
        assert home_migrate.run(layer) == 1
    saved = dest.rename(root / "saved")
    _write(dest / "replacement")
    identity = home_migrate._identity
    original = identity(saved)

    def reused_inode(path):
        actual = identity(path)
        return original[:2] + actual[2:] if path == dest else actual

    monkeypatch.setattr(home_migrate, "_identity", reused_inode)
    assert home_migrate.run(layer) == 1
    assert home_migrate.revert(layer) == 1
    assert (dest / "replacement").is_file()
    dest.rename(root / "replacement")
    saved.rename(source)
    assert home_migrate.revert(layer) == 0
    assert home_migrate.run(layer) == 0
