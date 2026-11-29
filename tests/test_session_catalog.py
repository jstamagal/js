from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

from js import memory, paths
from js.session_catalog import (
    acquire_session,
    branch_session,
    catalog_sessions,
    last_stamp,
    record_session_start,
    release_session,
    session_in_flight,
)


def _message(path: Path, role: str, content: str) -> None:
    memory.append_message(path, {"role": role, "content": content})


def test_branch_carries_results_referenced_in_markdown(tmp_path):
    chat = tmp_path / "sessions" / "-project" / "parent" / "session.jsonl"
    results = chat.parent / paths.TOOL_RESULTS_DIR
    results.mkdir(parents=True)
    names = ["result.txt", "inner`mark.txt", "bare`mark.txt", "two``marks.txt"]
    for name in names:
        (results / name).write_text(name)
    _message(chat, "tool", f"Read `{results / names[0]}`, then ``{results / names[1]}`` and {results / names[2]} or `{results / names[3]}`")
    message_id = json.loads(chat.read_text().splitlines()[-1])["id"]

    branch = branch_session(chat, message_id, cwd=tmp_path)

    for name in names:
        assert (branch.parent / paths.TOOL_RESULTS_DIR / name).read_text() == name


def test_catalog_lists_chats_subagent_runs_and_swarm_members_with_exact_stats(tmp_path):
    root = tmp_path / "sessions"
    chat = root / "-proj" / "repl-2026-01-01-00-00" / "session.jsonl"
    nested = root / "-proj" / "repl-2026-01-01-00-00" / "agents" / "explore-01" / "session.jsonl"
    member = root / "-proj" / "swarm-2026-01-01-00-00" / "kivu" / "session.jsonl"

    record_session_start(chat, cwd=tmp_path, agent="alpha")
    _message(chat, "user", "one")
    _message(chat, "assistant", "answer")
    _message(nested, "user", "two")
    memory.append_mark(nested, "session_reset")
    _message(nested, "user", "three")
    record_session_start(member, cwd=tmp_path, agent="worker")
    _message(member, "assistant", "worker answer")
    # The prompt history beside the projects is not a chat.
    (root / "history.jsonl").write_text("{}\n", encoding="utf-8")

    expected = {
        path: (path.stat().st_size, path.stat().st_mtime)
        for path in (chat, nested, member)
    }
    records = catalog_sessions(root)
    by_key = {(record["agent"], record["name"]): record for record in records}

    assert set(by_key) == {
        ("alpha", "repl-2026-01-01-00-00"),
        (None, "repl-2026-01-01-00-00/agents/explore-01"),
        ("worker", "swarm-2026-01-01-00-00/kivu"),
    }
    assert by_key[("alpha", "repl-2026-01-01-00-00")]["user_turns"] == 1
    assert by_key[(None, "repl-2026-01-01-00-00/agents/explore-01")]["user_turns"] == 2
    assert by_key[("worker", "swarm-2026-01-01-00-00/kivu")]["user_turns"] == 0
    for record in records:
        size, mtime = expected[Path(record["path"])]
        assert record["size"] == size
        assert record["mtime"] == mtime
        assert record["in_flight"] is False


def test_metadata_round_trips_without_becoming_a_model_message(tmp_path):
    root = tmp_path / "sessions"
    session = root / "-proj" / "derived-key" / "session.jsonl"
    _message(session, "user", "hello")
    record_session_start(
        session,
        cwd=tmp_path / "project" / "missing" / "..",
        caller_key="caller/channel/42",
        job_id=17,
    )
    _message(session, "assistant", "world")

    before = session.read_bytes()
    record = catalog_sessions(root)[0]

    assert record["cwd"] == str((tmp_path / "project").resolve(strict=False))
    assert record["caller_key"] == "caller/channel/42"
    assert record["job_id"] == 17
    assert record["user_turns"] == 1
    assert memory.load_messages(session) == [
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": "world"},
    ]
    assert session.read_bytes() == before


def test_a_session_without_a_start_record_lists_with_empty_metadata(tmp_path):
    session = tmp_path / "sessions" / "-proj" / "bare" / "session.jsonl"
    _message(session, "user", "legacy")

    record = catalog_sessions(tmp_path / "sessions")[0]

    assert record["cwd"] is None
    assert record["caller_key"] is None
    assert record["job_id"] is None


def test_invalid_utf8_keeps_surrounding_records_available_to_catalog_and_resume(tmp_path):
    root = tmp_path / "sessions"
    path = root / "-proj" / "damaged" / "session.jsonl"
    record_session_start(path, cwd=tmp_path, agent="agent", model="original")
    with path.open("ab") as stream:
        stream.write(b"\xff\n")
    memory.append_message(path, {"role": "user", "content": "question"})
    stamp = memory.stamp_for("resumed-model", "provider", "high")
    memory.append_message(path, {"role": "assistant", "content": "reply"}, stamp)
    source = path.read_bytes()

    assert last_stamp(path) == stamp
    [entry] = catalog_sessions(root)
    assert (entry["agent"], entry["user_turns"]) == ("agent", 1)
    assert path.read_bytes() == source


def test_liveness_tracks_acquire_release_and_concurrent_opens(tmp_path):
    session = tmp_path / "sessions" / "-proj" / "named" / "session.jsonl"
    session.parent.mkdir(parents=True)
    session.touch()

    first = acquire_session(session)
    second = acquire_session(session)
    assert session_in_flight(session) is True

    release_session(first)
    assert session_in_flight(session) is True

    second.release()
    assert session_in_flight(session) is False


def _hold_in_subprocess(chat: Path, seconds: float) -> subprocess.Popen:
    """Another process holds ``chat``'s directory shared for ``seconds``."""
    code = f"""
import fcntl, os, time
fd = os.open({str(chat)!r}, os.O_RDONLY | os.O_DIRECTORY)
fcntl.flock(fd, fcntl.LOCK_SH)
print("held", flush=True)
time.sleep({seconds})
"""
    process = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
    assert process.stdout is not None and process.stdout.readline().strip() == "held"
    return process


def test_another_process_holding_the_chat_is_in_flight_until_it_ends(tmp_path):
    session = tmp_path / "sessions" / "-proj" / "held" / "session.jsonl"
    session.parent.mkdir(parents=True)
    session.touch()
    os.utime(session, None)

    process = _hold_in_subprocess(session.parent, 30)
    try:
        assert session_in_flight(session) is True
        assert catalog_sessions(tmp_path / "sessions")[0]["in_flight"] is True
    finally:
        process.kill()
        process.wait(timeout=5)
    # A process that is gone holds nothing, however recently it wrote.
    assert session_in_flight(session) is False


def test_exited_unreaped_opener_is_not_in_flight(tmp_path):
    session = tmp_path / "sessions" / "-proj" / "crashed" / "session.jsonl"
    session.parent.mkdir(parents=True)
    session.touch()
    acquired = tmp_path / "acquired"
    code = """
import os
from pathlib import Path
from js.session_catalog import acquire_session

acquire_session(Path(os.environ["SESSION_FILE"]))
Path(os.environ["ACQUIRED_FILE"]).touch()
"""
    process = subprocess.Popen(
        [sys.executable, "-c", code],
        env={**os.environ, "SESSION_FILE": str(session), "ACQUIRED_FILE": str(acquired)},
    )
    try:
        stat_path = Path(f"/proc/{process.pid}/stat")
        deadline = time.monotonic() + 5
        state = None
        while time.monotonic() < deadline:
            if acquired.exists():
                raw = stat_path.read_text(encoding="utf-8")
                state = raw[raw.rfind(")") + 2 :].split()[0]
                if state == "Z":
                    break
            time.sleep(0.01)
        assert acquired.exists()
        assert state == "Z"
        assert session_in_flight(session) is False
    finally:
        process.wait(timeout=5)


def test_context_manager_releases_liveness(tmp_path):
    session = tmp_path / "session.jsonl"
    session.touch()

    with acquire_session(session):
        assert session_in_flight(session) is True

    assert session_in_flight(session) is False


# --- liveness is a held lock, and leaves no file behind -------------

import pytest  # noqa: E402


@pytest.fixture
def session(tmp_path):
    path = paths.sessions_root() / "-proj" / "s" / "session.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text("")
    return path


def _files_in_home() -> set[Path]:
    return {path for path in paths.home().rglob("*") if path.is_file()}


def test_inspecting_and_holding_a_chat_writes_no_file(session):
    before = _files_in_home()
    assert session_in_flight(session) is False
    with acquire_session(session):
        assert session_in_flight(session) is True
    assert _files_in_home() == before
    assert sorted(path.name for path in session.parent.iterdir()) == ["session.jsonl"]


def test_deleting_the_cache_does_not_make_a_live_chat_look_idle(session):
    import shutil

    with acquire_session(session):
        shutil.rmtree(paths.cache_root(), ignore_errors=True)
        assert session_in_flight(session) is True


def test_a_read_only_directory_lists_and_reports_live(session):
    process = _hold_in_subprocess(session.parent, 30)
    session.parent.chmod(0o555)
    try:
        assert session_in_flight(session) is True
        assert catalog_sessions(session.parent.parent.parent)[0]["in_flight"] is True
    finally:
        session.parent.chmod(0o700)
        process.kill()
        process.wait(timeout=5)


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores file modes")
def test_a_chat_that_cannot_be_opened_is_unknown_and_the_listing_survives(session):
    session.parent.chmod(0)
    try:
        assert session_in_flight(session) is None
    finally:
        session.parent.chmod(0o700)
    assert catalog_sessions(session.parent.parent.parent)[0]["in_flight"] is False


def test_a_symlink_loop_is_unknown_not_a_crash(tmp_path):
    loop = tmp_path / "loop.jsonl"
    loop.symlink_to(loop)
    assert session_in_flight(loop) is False
