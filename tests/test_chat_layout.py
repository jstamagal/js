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

import ai
import ai.types.usage
import pytest
from turn_driver import js

from js import (
    config,
    media,
    memory,
    paths,
    runtime,
    session_catalog,
    session_store,
    session_text,
)
from js.model_client import ModelStreamResult, ModelToolCall
from js.swarm_run import AgentSpec, _member_session, swarm_chat
from js.toolkit import ToolContext, fs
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
        tool_calls = [ModelToolCall(id=f"c{i}", name=name, arguments=json.dumps(args))
                      for i, (name, args) in enumerate(calls)]
        parts = [ai.types.messages.ToolCallPart(tool_call_id=call.id, tool_name=call.name, tool_args=call.arguments)
                 for call in tool_calls] or [ai.types.messages.TextPart(text=text)]
        if text:
            kwargs["on_text"](text)
        return ModelStreamResult(
            text=text, tool_calls=tool_calls, reasoning="",
            usage=ai.types.usage.Usage(input_tokens=1, output_tokens=1),
            finish_reason="tool_calls" if tool_calls else "stop",
            assistant_message=ai.messages.Message(role="assistant", parts=parts),
        )

    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream)


# --- the mapping ---------------------------------------------------------------


def test_the_mapping_names_paths_and_touches_nothing(tmp_path):
    home = paths.home()
    assert not home.exists()
    project = Path("/home/me/my_proj")
    assert paths.chat_dir(project, "repl", STARTED) == home / "var" / "sessions" / "-home-me-my-proj" / "repl-2026-11-28-15-35"
    assert paths.chat_dir(project, "prompt", STARTED, 3).name == "prompt-2026-11-28-15-35-3"
    chat = paths.chat_dir(project, "repl", STARTED)
    assert paths.subagent_dir(chat, "meta/creator", 2) == chat / "agents" / "meta__creator-02"
    login = paths.user_home() / "js" / "js" / "login.py"
    assert paths.undo_copy_path(chat, login, STARTED) == chat / "undo" / "js" / "js" / "login.py" / "15.35.49.py"
    assert paths.undo_copy_path(chat, Path("/etc/hosts"), STARTED, 2) == chat / "undo" / "@" / "etc" / "hosts" / "15.35.49-2"
    digest = "a" * 64
    assert paths.image_path(chat, digest) == chat / "images" / digest
    assert paths.shared_image_path(digest).parent == home / "var" / "cache" / "images"
    assert paths.tool_results_dir(chat) == chat / "tool-results"
    assert not home.exists()


def test_a_fresh_home_has_the_layout_and_nothing_else(tmp_path):
    paths.ensure_home()
    home = paths.home()
    made = {path.relative_to(home) for path in home.rglob("*")}
    skeleton = {directory.relative_to(home) for directory in paths.layout_dirs()}
    assert made == skeleton | {parent for rel in skeleton for parent in rel.parents if parent != Path(".")} | {
        Path("agents"), Path("skills")}
    assert sorted(entry.name for entry in home.iterdir()) == [
        "agents", "bin", "etc", "home", "lib", "skills", "tmp", "var"]
    assert os.readlink(home / "agents") == "etc/agents" and os.readlink(home / "skills") == "lib/skills"
    assert sorted(entry.name for entry in (home / "var").iterdir()) == ["cache", "lib", "log", "sessions"]


# --- names ---------------------------------------------------------------------


def test_chats_of_one_kind_in_one_minute_are_numbered(tmp_path):
    folder = tmp_path / "sessions" / "-p"
    now = STARTED.timestamp()
    names = [session_store.claim(folder, "prompt", now).parent.name for _ in range(3)]
    assert names == ["prompt-2026-11-28-15-35", "prompt-2026-11-28-15-35-2", "prompt-2026-11-28-15-35-3"]
    assert session_store.claim(folder, "repl", now).parent.name == "repl-2026-11-28-15-35"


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
    assert created == project / "troop-1-kivu.v2" / "session.jsonl"
    assert created.is_file()
    assert config.resolve_session_file(project, "troop-1-kivu.v2") == created
    # From any other project's directory too.
    assert config.resolve_session_file(paths.sessions_root() / "-q", "troop-1-kivu.v2") == created


def test_a_generated_name_that_names_nothing_is_not_created(tmp_path):
    project = paths.sessions_root() / "-p"
    with pytest.raises(ValueError):
        config.resolve_session_file(project, "repl-2026-11-28-15-35", create=True)
    assert not (project / "repl-2026-11-28-15-35").exists()


# --- where a chat's parts live ---------------------------------------------------


def test_a_subagent_lands_inside_the_chat_that_started_it(tmp_path):
    parent = session_store.claim(paths.sessions_root() / "-p", "repl")
    first = session_store.claim_subagent(parent.parent, "explore")
    second = session_store.claim_subagent(parent.parent, "explore")
    assert first == parent.parent / "agents" / "explore-01" / "session.jsonl"
    assert second.parent.name == "explore-02"
    assert session_store.is_subagent(first) and not session_store.is_subagent(parent)
    session_catalog.record_session_start(first, cwd=tmp_path, agent="explore", mode="subagent", parent=parent)
    start = json.loads(first.read_text(encoding="utf-8").splitlines()[0])
    assert session_store.linked_file(start["parent_session"]) == parent


def test_a_swarm_member_lands_inside_its_swarm(tmp_path, monkeypatch):
    _project(tmp_path, monkeypatch)
    bus = tmp_path / "bus"
    swarm = swarm_chat(bus)
    assert swarm.parent == session_store.project_folder(Path.cwd())
    assert session_store.is_generated(swarm.name) and swarm.name.startswith("swarm-")
    # Another runner of the same bus takes the same directory.
    assert swarm_chat(bus) == swarm
    member = Path(_member_session(AgentSpec(name="kivu", agent="troop", opener="go", session="troop-1-kivu"), swarm))
    assert member == swarm / "troop-1-kivu" / "session.jsonl"
    unnamed = Path(_member_session(AgentSpec(name="mbali", agent="troop", opener="go"), swarm))
    assert unnamed == swarm / "mbali" / "session.jsonl"
    # A member is found by its own name.
    assert config.resolve_session_file(session_store.project_folder(Path.cwd()), "troop-1-kivu") == member


def test_undo_round_trips_through_the_chat(tmp_path, monkeypatch):
    chat_file = session_store.claim(paths.sessions_root() / "-p", "repl")
    target = paths.user_home() / "code" / "login.py"
    target.parent.mkdir(parents=True)
    target.write_text("before\n", encoding="utf-8")
    first = ToolContext(cwd=target.parent)
    first.configure_snapshot_store(chat_file)
    first.snapshot(target)
    target.write_text("after\n", encoding="utf-8")

    copies = list((chat_file.parent / "undo" / "code" / "login.py").iterdir())
    assert len(copies) == 1 and copies[0].suffix == ".py"
    assert copies[0].read_text(encoding="utf-8") == "before\n"
    assert (chat_file.parent / "undo.jsonl").is_file()

    restarted = ToolContext(cwd=target.parent)
    restarted.configure_snapshot_store(chat_file)
    assert fs.undo(str(target), context=restarted).startswith("restored")
    assert target.read_text(encoding="utf-8") == "before\n"
    assert not copies[0].exists()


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
    assert not [path for path in made if "lock" in path.name or path.name.endswith((".json", ".tmp"))]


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
    (chat,) = [path.parent for path in paths.sessions_root().rglob("session.jsonl")]
    assert chat.parent == session_store.project_folder(project)
    assert chat.name.startswith("prompt-") and session_store.is_generated(chat.name)
    assert {"session.jsonl", "session.txt", "undo", "undo.jsonl"} <= {entry.name for entry in chat.iterdir()}
    agent = json.loads((chat / "session.jsonl").read_text(encoding="utf-8").splitlines()[0])["agent"]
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
    assert sum(1 for line in err.splitlines() if "layout before etc/ and var/" in line) == 2
