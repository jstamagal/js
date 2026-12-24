"""One directory per chat: where a chat's files land, how chats are named and
found, and that a home of the old layout is left as it was."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import pytest
from turn_driver import js, reply

from js import (
    config,
    media,
    memory,
    messages as msgs,
    paths,
    runtime,
    session_catalog,
    session_store,
    session_text,
)
from js.home import previous_layout
from js.swarm_run import AgentSpec, _member_session, swarm_chat
from js.toolkit import ToolContext
from js.toolkit.subagents import worker_session

STARTED = datetime(2026, 11, 28, 15, 35, 49)


def _files(root: Path) -> dict[Path, bytes]:
    return {path: path.read_bytes() for path in root.rglob("*") if path.is_file() and not path.is_symlink()}


def _project(tmp_path, monkeypatch) -> Path:
    project = tmp_path / "proj"
    (project / ".git").mkdir(parents=True)
    monkeypatch.chdir(project)
    return project


def _scripted_model(monkeypatch, replies):
    replies = iter(replies)

    def stream(**kwargs):
        calls, text = next(replies)
        if text:
            kwargs["on_text"](text)
        return reply(*((f"c{i}", name, json.dumps(args)) for i, (name, args) in enumerate(calls)), text=text)

    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream)


# --- the mapping ---------------------------------------------------------------


def test_the_mapping_names_paths_and_touches_nothing(tmp_path):
    home = paths.home()
    assert not home.exists()
    project = Path("/home/me/my_proj")
    chat = paths.chat_dir(project, "repl", STARTED)
    assert chat.parent == paths.sessions_root() / paths.project_slug(project)
    third = paths.chat_dir(project, "repl", STARTED, 3)
    assert third.parent == chat.parent and third != chat
    # An agent id with a slash is still one directory.
    assert paths.subagent_dir(chat, "meta/creator", 2).parent == chat / paths.AGENTS_DIR
    digest = "a" * 64
    assert paths.image_path(chat, digest).is_relative_to(chat)
    assert paths.shared_image_path(digest).is_relative_to(paths.cache_root())
    # Two images of one chat are two files.
    assert paths.image_path(chat, digest) != paths.image_path(chat, "b" * 64)
    assert paths.tool_results_dir(chat).is_relative_to(chat)
    assert not home.exists()


def test_a_fresh_home_has_the_layout_and_nothing_else(tmp_path):
    paths.ensure_home()
    home = paths.home()
    made = {path.relative_to(home) for path in home.rglob("*")}
    skeleton = {directory.relative_to(home) for directory in paths.layout_dirs()}
    assert made == skeleton | {parent for rel in skeleton for parent in rel.parents if parent != Path(".")} | {
        Path(name) for name, _ in paths.LAYER_LINKS}
    for name, target in paths.LAYER_LINKS:
        assert os.readlink(home / name) == str(target)


# --- names ---------------------------------------------------------------------


def test_chats_of_one_kind_in_one_minute_are_numbered(tmp_path):
    folder = tmp_path / "sessions" / "-p"
    now = STARTED.timestamp()
    names = [session_store.claim(folder, "prompt", now).parent.name for _ in range(3)]
    assert names == [paths.chat_name("prompt", STARTED, number) for number in (1, 2, 3)]
    assert session_store.claim(folder, "repl", now).parent.name == paths.chat_name("repl", STARTED)


def test_two_processes_in_one_minute_never_share_a_chat(tmp_path):
    folder = tmp_path / "sessions" / "-p"
    script = (
        "import sys; from pathlib import Path; from js import session_store\n"
        "print(session_store.claim(Path(sys.argv[1]), 'prompt', float(sys.argv[2])).parent.name)\n"
    )
    children = [subprocess.Popen([sys.executable, "-c", script, str(folder), str(STARTED.timestamp())],
                                 stdout=subprocess.PIPE, text=True) for _ in range(6)]
    names = [child.communicate()[0].strip() for child in children]
    assert all(child.returncode == 0 for child in children)
    assert len(set(names)) == 6
    assert all(session_store.is_generated(name) for name in names)


def test_a_given_name_is_the_directory_as_given_and_resumes(tmp_path):
    project = paths.sessions_root() / "-p"
    created = config.resolve_session_file(project, "troop-1-kivu.v2", create=True)
    assert created == project / "troop-1-kivu.v2" / paths.SESSION_FILE
    assert created.is_file()
    assert config.resolve_session_file(project, "troop-1-kivu.v2") == created
    # From any other project's directory too.
    assert config.resolve_session_file(paths.sessions_root() / "-q", "troop-1-kivu.v2") == created


def test_a_generated_name_that_names_nothing_is_not_created(tmp_path):
    project = paths.sessions_root() / "-p"
    name = paths.chat_name("repl", STARTED)
    with pytest.raises(ValueError):
        config.resolve_session_file(project, name, create=True)
    assert not (project / name).exists()


# --- where a chat's parts live ---------------------------------------------------


def test_a_subagent_lands_inside_the_chat_that_started_it(tmp_path):
    parent = session_store.claim(paths.sessions_root() / "-p", "repl")
    first = session_store.claim_subagent(parent.parent, "explore")
    second = session_store.claim_subagent(parent.parent, "explore")
    assert first == paths.subagent_dir(parent.parent, "explore", 1) / paths.SESSION_FILE
    assert second.parent == paths.subagent_dir(parent.parent, "explore", 2)
    assert first.is_relative_to(parent.parent)
    assert session_store.is_subagent(first) and not session_store.is_subagent(parent)
    session_catalog.record_session_start(first, cwd=tmp_path, agent="explore", mode="subagent", parent=parent)
    start = json.loads(first.read_text(encoding="utf-8").splitlines()[0])
    assert session_store.linked_file(start["parent_session"]) == parent


def test_a_swarm_member_lands_inside_its_swarm(tmp_path, monkeypatch):
    _project(tmp_path, monkeypatch)
    bus = tmp_path / "bus"
    swarm = swarm_chat(bus)
    assert swarm.parent == session_store.project_folder(Path.cwd())
    assert session_store.chat_kind(swarm.name) == "swarm"
    # Another runner of the same bus takes the same directory.
    assert swarm_chat(bus) == swarm
    member = Path(_member_session(AgentSpec(name="kivu", agent="troop", opener="go", session="troop-1-kivu"), swarm))
    assert member == swarm / "troop-1-kivu" / paths.SESSION_FILE
    unnamed = Path(_member_session(AgentSpec(name="mbali", agent="troop", opener="go"), swarm))
    assert unnamed == swarm / "mbali" / paths.SESSION_FILE
    # A member is found by its own name.
    assert config.resolve_session_file(session_store.project_folder(Path.cwd()), "troop-1-kivu") == member


def test_an_image_two_chats_send_is_one_file_on_disk(tmp_path):
    data = b"\x89PNG\r\n\x1a\n" + os.urandom(64)
    part = media.store(data, "image/png")
    chats = [session_store.claim(paths.sessions_root() / "-p", "repl") for _ in range(2)]
    for chat in chats:
        session_store.append(chat, {"kind": "message", "message": {"role": "user", "content": "look",
                                                                   media.MEDIA_KEY: [part]}})
    digest = hashlib.sha256(data).hexdigest()
    linked = [paths.image_path(chat.parent, digest) for chat in chats]
    assert all(path.read_bytes() == data for path in linked)
    assert linked[0].stat().st_ino == linked[1].stat().st_ino == paths.shared_image_path(digest).stat().st_ino


def test_an_image_whose_shared_copy_is_gone_comes_back_from_the_chat(tmp_path):
    data = b"GIF89a" + os.urandom(32)
    part = media.store(data, "image/gif")
    chat = session_store.claim(paths.sessions_root() / "-p", "repl")
    session_store.append(chat, {"kind": "message", "message": {"role": "user", "content": "x", "media": [part]}})
    paths.shared_image_path(part["sha256"]).unlink()
    memory.load_replay_messages(chat)
    assert media.load(part) == data


def test_no_lock_file_sits_in_or_beside_a_chat(tmp_path):
    chat = session_store.claim(paths.sessions_root() / "-p", "repl")
    lease = session_catalog.acquire_session(chat)
    memory.append_mark(chat, "mark")
    session_text.refresh(chat)
    lease.release()
    with worker_session(chat):
        pass
    made = list(paths.home().rglob("*"))
    assert not [path for path in made if "lock" in path.name or path.name.endswith(".tmp")]


# --- a whole chat ---------------------------------------------------------------


def test_a_chat_keeps_its_whole_footprint_in_its_directory(tmp_path, monkeypatch):
    project = _project(tmp_path, monkeypatch)
    monkeypatch.setenv("JS_MODEL", "offline-test-model")
    monkeypatch.setattr(runtime.T, "STOCK_CONTEXT", ToolContext(cwd=project))
    target = project / "notes.py"
    target.write_text("old = 1\n", encoding="utf-8")
    paths.ensure_home()
    home = paths.home()
    editor = home / "etc" / "agents" / "editor"
    editor.mkdir(parents=True)
    (editor / "agent.yaml").write_text("tools:\n  - read:eager\n  - write:eager\n", encoding="utf-8")
    (editor / "01-prompt.md").write_text("Edit files.\n", encoding="utf-8")
    before = set(_files(home))
    _scripted_model(monkeypatch, [
        ([("read", {"file_path": str(target)})], ""),
        ([("write", {"file_path": str(target), "content": "new = 2\n"})], ""),
        ([], "done"),
    ])

    assert js(monkeypatch, "-p", "change it", "--agent", "editor") == 0

    assert target.read_text(encoding="utf-8") == "new = 2\n"
    (chat,) = [path.parent for path in paths.sessions_root().rglob(paths.SESSION_FILE)]
    assert chat.parent == session_store.project_folder(project)
    assert session_store.chat_kind(chat.name) == "prompt"
    assert {paths.SESSION_FILE, paths.TEXT_FILE} <= {entry.name for entry in chat.iterdir()}
    agent = json.loads((chat / paths.SESSION_FILE).read_text(encoding="utf-8").splitlines()[0])["agent"]
    work = paths.chat_work_dir(agent, chat.name)
    elsewhere = [path for path in set(_files(home)) - before
                 if not path.is_relative_to(chat)
                 and not path.is_relative_to(paths.cache_root())
                 and path != paths.agent_cache_dir(agent) / "latest.json"
                 and not path.is_relative_to(work)]
    assert elsewhere == []
    assert not list(paths.logs_root().rglob("*.log"))
    assert work.is_dir()


# --- a home of the old layout ----------------------------------------------------


def _old_home() -> dict[Path, bytes]:
    home = paths.home()
    old = {
        "sessions/-home-me-proj/2026-10-01T1200-ab12.jsonl": b'{"kind":"session_metadata","cwd":"/home/me/proj"}\n',
        "sessions/-home-me-proj/2026-10-01T1200-ab12.txt": b"text\n",
        "sessions/-home-me-proj/.2026-10-01T1200-ab12.jsonl.liveness.lock": b"",
        "sessions/acp/0123/4567/model": b"m",
        "logs/defaultagent/2026-10-01T1200-ab12.log": b"debug\n",
        "logs/transcript/defaultagent/2026-10-01T1200-ab12.log": b"screen\n",
        "state/defaultagent/undo/2026-10-01T1200-ab12-0011223344556677/x/path.json": b"{}",
        "state/defaultagent/history": b"# 2026-10-01\n+hello\n",
        "state/media/" + "b" * 64: b"image",
        "state/tool-results/result-1.txt": b"big",
        "state/history.jsonl": b'{"text":"hi"}\n',
        "logins/logins.toml": b"",
        "logins/models-cache.json": b"{}",
        ".env": b"KEY=1\n",
        "keys": b"bind c-x submit\n",
        "cache/tmp/scratch.txt": b"junk",
    }
    for rel, data in old.items():
        (home / rel).parent.mkdir(parents=True, exist_ok=True)
        (home / rel).write_bytes(data)
    return {home / rel: data for rel, data in old.items()}


def test_an_old_layout_home_stops_js_and_is_left_byte_identical(tmp_path, monkeypatch, capsys):
    project = _project(tmp_path, monkeypatch)
    monkeypatch.setenv("JS_MODEL", "offline-test-model")
    monkeypatch.setattr(runtime.T, "STOCK_CONTEXT", ToolContext(cwd=project))
    old = _old_home()
    os.utime(paths.home() / "cache" / "tmp" / "scratch.txt", (0, 0))
    entries = sorted(paths.home().iterdir())
    _scripted_model(monkeypatch, [([], "done")])

    assert js(monkeypatch, "--list-sessions", "--json") == 2
    assert js(monkeypatch, "-p", "hello") == 2
    err = capsys.readouterr().err

    assert {path: path.read_bytes() for path in old} == old
    assert sorted(paths.home().iterdir()) == entries
    notice = msgs.HOME_PREVIOUS_LAYOUT.words(home=paths.home(), dirs=", ".join(previous_layout()))
    assert err.count(notice) == 2
