"""The session catalog and search index under ~/.js/var/cache: kept in step as
sessions are written, caught up from the files before a listing, rebuilt when
missing, and searchable with BM25 over what the operator and the model wrote.
Every test runs in the tmp HOME the conftest installs."""

from __future__ import annotations

import json
import os
from pathlib import Path

import index_entries
import pytest

from js import memory as M, session_index, session_store, session_text
from js.session_catalog import append_title, record_model_switch, record_session_start

STAMP = M.stamp_for("deepseek-v4-flash", "deepseek", "high")


def _session(cwd: Path, *, agent: str = "defaultagent", mode: str = "repl") -> Path:
    cwd.mkdir(parents=True, exist_ok=True)
    path = session_store.claim(session_store.folder_for(cwd), "repl")
    record_session_start(path, cwd=cwd, agent=agent, model="deepseek-v4-flash", mode=mode)
    return path


def _say(path: Path, user: str, reply: str) -> None:
    M.append_message(path, {"role": "user", "content": user})
    M.append_message(path, {"role": "assistant", "content": reply}, STAMP)


def _call(path: Path, label: str, command: str, output: str, call_id: str = "c1") -> None:
    M.append_message(path, {"role": "assistant", "content": label, "tool_calls": [
        {"id": call_id, "type": "function",
         "function": {"name": "shell", "arguments": json.dumps({"command": command})}}]}, STAMP)
    M.append_message(path, {"role": "tool", "tool_call_id": call_id, "content": f"{output}\n[exit 0, 0.1s]"})


def _key(path: Path) -> str:
    return str(path.resolve())


_by_path = index_entries.by_path
_search = index_entries.search


def test_every_write_keeps_the_index_entry_current_without_a_reparse(tmp_path, monkeypatch):
    path = _session(tmp_path / "proj")
    _say(path, "first", "one")
    _call(path, "look", "ls", "out")
    _say(path, "second", "two")

    def no_parse(_path):
        raise AssertionError("catalog parsed a session the index already held")

    monkeypatch.setattr(session_text, "parse", no_parse)
    entry = _by_path()[_key(path)]
    assert (entry["turns"], entry["tool_calls"], entry["agent"], entry["mode"]) == (2, 1, "defaultagent", "repl")
    assert entry["cwd"] == str((tmp_path / "proj").resolve())
    assert entry["replied"] is True
    assert entry["models"] == ["deepseek-v4-flash"]


def test_the_picker_model_tracks_a_switch_before_the_next_reply(tmp_path):
    path = _session(tmp_path / "proj")
    _say(path, "hello", "reply")
    switched = M.stamp_for("other-model", "other-provider", "low")
    record_model_switch(path, stamp=switched, previous=STAMP)

    entry = _by_path()[_key(path)]
    assert entry["last_stamp"] == switched


def test_picker_rebuilds_model_state_cached_before_switches_were_parsed(tmp_path):
    path = _session(tmp_path / "proj")
    _say(path, "hello", "reply")
    switched = M.stamp_for("other-model", "other-provider", "low")
    record_model_switch(path, stamp=switched, previous=STAMP)
    transcript = session_text.parse(path)
    old_summary = transcript.summary()
    old_summary["last_stamp"] = STAMP
    info = path.stat()
    session_index.store(path, old_summary, transcript.search_lines(), transcript.message_rows(),
                        size=info.st_size, mtime_ns=info.st_mtime_ns)
    with sqlite3.connect(session_index.db_path()) as connection:
        connection.execute("PRAGMA user_version = 1")
    session_index.close()

    entry = _by_path()[_key(path)]
    assert entry["last_stamp"] == switched


def test_a_file_written_behind_the_index_is_caught_up_on_open(tmp_path):
    path = _session(tmp_path / "proj")
    _say(path, "first", "one")
    with path.open("a", encoding="utf-8") as stream:
        for role, text in (("user", "second"), ("assistant", "two")):
            stream.write(json.dumps({"kind": "message", "version": 1, "ts": 1.0,
                                     "message": {"role": role, "content": text}}) + "\n")
    assert _by_path()[_key(path)]["turns"] == 2


def test_a_missing_index_is_rebuilt_from_the_sessions(tmp_path):
    first = _session(tmp_path / "a")
    _say(first, "hello niri", "hi")
    second = _session(tmp_path / "b")
    _say(second, "other", "reply")
    session_index.db_path().unlink()
    assert set(_by_path()) == {_key(first), _key(second)}
    assert set(_search("niri")) == {_key(first)}


def test_an_unreadable_index_is_rebuilt(tmp_path):
    path = _session(tmp_path / "a")
    _say(path, "hello", "hi")
    session_index.db_path().write_bytes(b"not a database at all" * 100)
    assert set(_by_path()) == {_key(path)}


def test_rebuilding_the_index_keeps_sessions_with_lone_surrogates_searchable(tmp_path):
    path = _session(tmp_path / "proj")
    _say(path, "question", "needle\udcff")
    source = path.read_bytes()
    session_index.reset()

    assert set(_by_path()) == {_key(path)}
    assert set(_search("needle")) == {_key(path)}
    assert path.read_bytes() == source


def test_a_deleted_session_leaves_the_catalog(tmp_path):
    kept = _session(tmp_path / "a")
    _say(kept, "hello", "hi")
    deleted = _session(tmp_path / "b")
    _say(deleted, "bye", "ok")
    assert set(_by_path()) == {_key(kept), _key(deleted)}
    deleted.unlink()
    assert set(_by_path()) == {_key(kept)}


def test_subagent_runs_and_titles_are_catalogued(tmp_path):
    parent = _session(tmp_path / "proj")
    _say(parent, "fan out", "done")
    child = session_store.claim_subagent(session_store.chat_of(parent), "worker")
    record_session_start(child, cwd=tmp_path / "proj", agent="worker", mode="subagent", parent=parent)
    append_title(parent, "the fan-out")
    entries = _by_path()
    assert entries[_key(child)]["mode"] == "subagent"
    assert entries[_key(child)]["parent"] == _key(parent)
    assert entries[_key(parent)]["title"] == "the fan-out"


def test_words_rank_by_bm25_over_operator_model_and_tool_label_text_never_tool_output(tmp_path):
    operator = _session(tmp_path / "a")
    _say(operator, "the motherboard died, the motherboard is dead, motherboard gone", "sorry")
    model = _session(tmp_path / "b")
    _say(model, "what broke", "probably the motherboard, and a lot of other words here too")
    label = _session(tmp_path / "c")
    _say(label, "check it", "ok")
    _call(label, "sniff the motherboard sensors", "sensors", "nothing")
    output = _session(tmp_path / "d")
    _say(output, "run it", "ok")
    _call(output, "", "dmesg", "motherboard firmware bug")
    scores = _search("motherboard")
    assert set(scores) == {_key(operator), _key(model), _key(label)}
    assert min(scores, key=scores.get) == _key(operator)


def test_the_command_line_of_a_call_is_searchable(tmp_path):
    path = _session(tmp_path / "a")
    _say(path, "temps", "ok")
    _call(path, "", "nvidia-smi --query", "70C")
    assert set(_search("nvidia")) == {_key(path)}


def test_every_word_is_required_and_a_word_matches_as_a_prefix(tmp_path):
    both = _session(tmp_path / "a")
    _say(both, "niri on the motherboard", "ok")
    one = _session(tmp_path / "b")
    _say(one, "niri only", "ok")
    assert set(_search("niri mother")) == {_key(both)}


def test_message_rows_preview_and_list_fields_are_stored(tmp_path):
    path = _session(tmp_path / "a")
    _say(path, "<js-reminder>\nnote\n</js-reminder>\nwhat broke?", "first line\n📌 status: fixed\nlast line")
    _call(path, "look at it", "ls -la", "files")
    rows = index_entries.rows(_key(path))
    assert [(number, who, heading) for number, _ts, who, heading, _id in rows] == [
        (1, session_text.USER, "<js-reminder>"), (2, session_text.ASSISTANT, "first line"),
        (4, "tool:shell", "look at it")]
    assert [row[4] for row in rows] == [row.id for row in session_text.rows(path)]
    entry = _by_path()[_key(path)]
    assert entry["preview"] == ["what broke?", "📌 status: fixed"]
    assert entry["start"]["agent"] == "defaultagent" and entry["user_records"] == 1


def test_an_index_of_the_layout_before_is_built_again_with_prefix_search(tmp_path):
    path = _session(tmp_path / "a")
    _say(path, "niri", "ok")
    with sqlite3.connect(session_index.db_path()) as connection:
        connection.execute("PRAGMA user_version = 2")
    session_index.close()
    assert set(_by_path()) == {_key(path)}
    with sqlite3.connect(session_index.db_path()) as connection:
        [(table,)] = connection.execute("SELECT sql FROM sqlite_master WHERE name = 'docs'")
    assert "prefix='1 2 3'" in table
    assert set(_search("n")) == {_key(path)}


def test_rolled_back_rows_leave_the_search_text(tmp_path):
    path = _session(tmp_path / "a")
    M.persist_messages(path, [{"role": "user", "content": "zebra question"},
                              {"role": "assistant", "content": "zebra answer"}], STAMP)
    M.persist_messages(path, [{"role": "user", "content": "giraffe question"}], STAMP)
    assert set(_search("giraffe")) == {_key(path)}
    assert _search("zebra") == {}


# --- recovery must always re-probe --------

import fcntl  # noqa: E402
import sqlite3  # noqa: E402
from unittest.mock import patch  # noqa: E402


def test_recover_keeps_a_healthy_file_even_when_its_identity_matches_the_failed_one(tmp_path):
    # A freed inode number is reused, so (dev, ino) equality does not prove
    # this is the file that failed. Under the lock the file is probed again.
    path = tmp_path / "index.sqlite"
    session_index._open(path).close()
    seen = session_index._identity(path)
    with sqlite3.connect(path) as conn:
        conn.execute("INSERT INTO sessions(path,size,mtime_ns,info) VALUES ('SURVIVOR',0,0,'{}')")
    recovered = session_index._recover(path, seen)
    assert recovered.execute("SELECT count(*) FROM sessions").fetchone()[0] == 1
    recovered.close()


def test_recover_still_rebuilds_a_file_that_is_corrupt_under_the_lock(tmp_path):
    path = tmp_path / "index.sqlite"
    path.write_bytes(b"not a database" * 64)
    recovered = session_index._recover(path)
    assert recovered.execute("SELECT count(*) FROM sessions").fetchone()[0] == 0
    recovered.close()


def test_recover_rebuilds_a_file_whose_table_pages_are_damaged(tmp_path):
    # `_open` counts rows through the small UNIQUE(path) index, so a damaged
    # page of the sessions table passes it while every catalog walk fails.
    path = tmp_path / "index.sqlite"
    session_index._open(path).close()
    connection = sqlite3.connect(path)
    connection.executemany("INSERT INTO sessions(path,size,mtime_ns,info) VALUES (?,0,0,?)",
                           [(f"s{i}", "x" * 1500) for i in range(300)])
    connection.commit()
    connection.execute("PRAGMA journal_mode = DELETE").fetchall()
    page_size = connection.execute("PRAGMA page_size").fetchone()[0]
    leaves = [row[0] for row in connection.execute(
        "SELECT pageno FROM dbstat WHERE name = 'sessions' AND pagetype = 'leaf' ORDER BY pageno")]
    connection.close()
    data = bytearray(path.read_bytes())
    page = leaves[len(leaves) // 2]
    data[(page - 1) * page_size:page * page_size] = b"\xff" * page_size
    path.write_bytes(bytes(data))
    session_index._open(path).close()
    recovered = session_index._recover(path)
    try:
        assert recovered.execute("SELECT path FROM sessions").fetchall() == []
    finally:
        recovered.close()


def test_recover_rebuilds_a_file_whose_search_index_is_damaged(tmp_path):
    # Damage inside the FTS5 shadow tables is reported by quick_check as a
    # row, not raised, and `_open`'s probe never reads those tables.
    path = tmp_path / "index.sqlite"
    session_index._open(path).close()
    connection = sqlite3.connect(path)
    for number in range(1, 51):
        connection.execute("INSERT INTO sessions(path,size,mtime_ns,info) VALUES (?,0,0,'{}')", (f"s{number}",))
        connection.execute("INSERT INTO docs(rowid,text,lines) VALUES (?,?,'[]')", (number, f"hello word{number}"))
    connection.execute("UPDATE docs_data SET block = zeroblob(length(block)) WHERE id > 10")
    connection.commit()
    connection.close()
    recovered = session_index._recover(path)
    try:
        assert recovered.execute("SELECT count(*) FROM sessions").fetchone()[0] == 0
    finally:
        recovered.close()


def test_a_catch_up_that_hits_a_damaged_search_index_rebuilds_it(tmp_path):
    # A write into damaged FTS5 pages can fail at COMMIT, after SQLite has
    # already rolled the transaction back itself.
    first = _session(tmp_path / "a")
    _say(first, "alpha", "beta")
    session_index.catch_up()
    connection = sqlite3.connect(session_index.db_path())
    connection.execute("UPDATE docs_data SET block = zeroblob(length(block)) WHERE id > 10")
    connection.commit()
    connection.close()
    session_index.close()
    second = _session(tmp_path / "b")
    _say(second, "gamma", "delta")
    for number in range(40):
        _say(second, f"line{number} words", f"reply{number} words")
    assert set(_by_path()) == {_key(first), _key(second)}
    assert set(_search("gamma")) == {_key(second)}


def test_a_failed_rebuild_lock_closes_its_descriptor_and_makes_no_file(tmp_path):
    lock = session_index._RebuildLock(tmp_path / "index.sqlite")
    before = set(os.listdir("/proc/self/fd"))
    entries = set(tmp_path.iterdir())

    with patch.object(fcntl, "flock", side_effect=PermissionError("no")):
        with pytest.raises(PermissionError):
            lock.__enter__()
    assert set(os.listdir("/proc/self/fd")) <= before
    assert set(tmp_path.iterdir()) == entries


class _Corrupt(sqlite3.DatabaseError):
    sqlite_errorcode = sqlite3.SQLITE_CORRUPT


class _Busy(sqlite3.OperationalError):
    sqlite_errorcode = sqlite3.SQLITE_BUSY


def test_corrupt_mid_walk_after_a_cached_connection_recovers_once(tmp_path):
    path = tmp_path / "sessions.sqlite"
    calls = []

    def fail_once():
        calls.append(1)
        if len(calls) == 1:
            raise _Corrupt("injected corrupt mid-walk")

    with patch.object(session_index, "db_path", return_value=path), \
            patch.object(session_index, "_catch_up", side_effect=fail_once):
        session_index._connection()
        session_index.catch_up()
        session_index.close()
    assert len(calls) == 2


def test_a_busy_catch_up_is_retried_and_deletes_nothing(tmp_path):
    calls = []

    def busy_twice():
        calls.append(1)
        if len(calls) < 3:
            raise _Busy("database is locked")

    with patch.object(session_index, "_catch_up", side_effect=busy_twice), \
            patch.object(session_index, "_remove", side_effect=AssertionError("deleted")):
        session_index.catch_up()
    assert len(calls) == 3


def test_a_catch_up_busy_three_times_raises_and_deletes_nothing(tmp_path):
    with patch.object(session_index, "_catch_up", side_effect=_Busy("database is locked")), \
            patch.object(session_index, "_remove", side_effect=AssertionError("deleted")):
        with pytest.raises(sqlite3.OperationalError):
            session_index.catch_up()
