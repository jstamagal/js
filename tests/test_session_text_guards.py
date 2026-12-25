"""One bad record must not poison a session's `.txt` (js.session_text).
Every test runs in the tmp HOME the conftest installs."""
from __future__ import annotations

import json
from pathlib import Path

import index_entries
import pytest

from js import memory, session_store, session_text


def _session(tmp_path: Path) -> Path:
    cwd = tmp_path / "proj"
    cwd.mkdir(exist_ok=True)
    path = session_store.claim(session_store.folder_for(cwd), "repl")
    memory.append_message(path, {"role": "user", "content": "hi"})
    return path


def _staging(path: Path) -> list[str]:
    txt = session_store.text_path(path)
    return sorted(p.name for p in path.parent.glob(f".{txt.name}.*.tmp"))


def test_a_lone_surrogate_is_written_and_later_appends_keep_working(tmp_path):
    path = _session(tmp_path)
    memory.append_message(path, {"role": "assistant", "content": "kept\udcff"})
    memory.append_message(path, {"role": "user", "content": "again"})

    text = session_store.text_path(path).read_text(encoding="utf-8")
    assert "kept" in text and "again" in text
    assert _staging(path) == []


@pytest.mark.parametrize("bad_calls", [5, "calls", {"id": "bad"},
                                           [{"id": "bad", "function": "shell"}],
                                           [None, 5, {"id": "bad", "function": ["shell"]}]])
def test_malformed_tool_calls_do_not_break_transcript_or_later_records(tmp_path, bad_calls):
    path = _session(tmp_path)
    memory.append_message(path, {"role": "assistant", "content": "malformed call", "tool_calls": bad_calls})
    valid = {"id": "good", "function": {"name": "shell", "arguments": '{"command":"pwd"}'}}
    memory.append_message(path, {"role": "assistant", "content": "valid call",
                                 "tool_calls": [None, {"function": "bad"}, valid]})
    memory.append_message(path, {"role": "tool", "tool_call_id": "good", "content": "/tmp"})
    memory.append_message(path, {"role": "user", "content": "later prompt"})

    transcript = session_text.parse(path)
    text = transcript.text().decode()
    assert "malformed call" in text
    assert "valid call" in text and "pwd" in text and "shell" in text
    assert "later prompt" in text
    assert transcript.replay[1].get("tool_calls", []) == []
    assert transcript.replay[2]["tool_calls"] == [{"id": "good", "function": {"name": "shell"}}]
    assert str(path.resolve()) in index_entries.by_path()


def test_a_changed_transcript_of_a_long_chat_is_made_anew(tmp_path, monkeypatch):
    monkeypatch.setattr(session_text, "_LONG", 0)
    monkeypatch.setattr(session_text, "_COMPARED", 2)
    path = _session(tmp_path)
    for number in range(8):
        memory.append_message(path, {"role": "user", "content": f"word {number}"})
    text = session_store.text_path(path)
    written = text.read_text(encoding="utf-8")
    text.write_text(written.replace("word 1", "WRONG"), encoding="utf-8")
    session_text._parsed.clear()    # another js opens the chat
    assert session_text.current(path).count == 9
    session_text.refresh(path)
    assert text.read_text(encoding="utf-8") == written


def test_a_failed_write_leaves_no_staging_file(tmp_path, monkeypatch):
    path = _session(tmp_path)
    target = session_store.text_path(path)
    target.unlink()
    monkeypatch.setattr(session_text.os, "replace", lambda *a: (_ for _ in ()).throw(OSError("full")))
    session_text.refresh(path)
    assert _staging(path) == []
    assert not target.exists()


@pytest.mark.parametrize("ts", [1.7e12, 1e20, float("nan"), float("inf"), True, "noon"])
def test_a_timestamp_no_clock_can_show_renders_as_no_timestamp_does(ts):
    def text(**stamp) -> str:
        transcript = session_text._Transcript()
        transcript.feed({"kind": "session_metadata", **stamp})
        transcript.feed({"kind": "message", **stamp, "message": {"role": "user", "content": "kept"}})
        return transcript.text().decode()

    assert "kept" in text(ts=ts)
    assert text(ts=ts) == text() != text(ts=1.7e9)


@pytest.mark.parametrize("keep_from", [None, "abc", 1.5, True])
def test_a_compaction_mark_with_a_bad_keep_from_is_inert(keep_from):
    transcript = session_text._Transcript()
    for n in range(3):
        transcript.feed({"kind": "message", "version": 1, "ts": 0, "message": {"role": "user", "content": f"m{n}"}})
    before = list(transcript.replay)
    assert len(before) == 3
    marker = "compaction:" + json.dumps({"summary": "s", "keep_from": keep_from})
    transcript.feed({"kind": "mark", "version": 1, "ts": 0, "marker": marker})
    assert transcript.replay == before
    transcript.text()


def test_a_valid_compaction_mark_still_cuts():
    transcript = session_text._Transcript()
    for n in range(3):
        transcript.feed({"kind": "message", "version": 1, "ts": 0, "message": {"role": "user", "content": f"m{n}"}})
    transcript.feed({"kind": "mark", "version": 1, "ts": 0, "marker": 'compaction:{"summary":"s","keep_from":2}'})
    assert len(transcript.replay) == 2  # summary + the one kept


@pytest.mark.parametrize("marker", ["rollback_to:1", 'compaction:{"summary":"s","keep_from":2}', "session_reset"])
def test_a_transcript_written_as_it_grows_is_the_one_written_at_once(tmp_path, marker):
    records = [{"kind": "message", "version": 1, "ts": n * 3600, "message": {"role": role, "content": f"m{n}\nmore"}}
               for n, role in enumerate(("user", "assistant", "user", "assistant", "user"))]
    records.insert(3, {"kind": "mark", "version": 1, "ts": 0, "marker": marker})
    growing, whole = session_text._Parsed(), session_text._Transcript()
    for record in records:
        growing.transcript.feed(record)
        growing.show(tmp_path / "session.txt")
        whole.feed(record)
    assert (tmp_path / "session.txt").read_bytes() == whole.text()


def test_a_raw_line_separator_inside_a_record_does_not_split_it(tmp_path):
    # An ensure_ascii=False writer leaves U+2028 raw; refresh() fed
    # splitlines() halves and lost the message from the .txt.
    path = _session(tmp_path)
    record = {"kind": "message", "id": "r2", "parent": None, "ts": 0,
              "message": {"role": "assistant", "content": "a\u2028b"}}
    with open(path, "a", encoding="utf-8") as stream:
        stream.write(json.dumps(record, ensure_ascii=False) + "\n")
    session_text.refresh(path)
    assert "a\u2028b" in session_store.text_path(path).read_text(encoding="utf-8")


def test_registered_setting_can_stop_automatic_text_refresh(tmp_path):
    from js import settings

    path = _session(tmp_path)
    text_path = session_store.text_path(path)
    before = text_path.read_bytes()
    settings.bind_live_settings({"SESSION_TEXT_AUTO_REFRESH": False})
    memory.append_message(path, {"role": "assistant", "content": "new reply"})
    assert text_path.read_bytes() == before
    assert "new reply" in path.read_text()
