"""Every reader of a session file goes through `session_store.records`, so a
line one of them can read is a line all of them read, and a chat is read once."""

import io
import json
from pathlib import Path

import pytest

from js import memory, session_catalog, session_store, session_summary, session_text


def _line(kind="message", **fields):
    return (json.dumps({"kind": kind, "ts": 1.7e9, "version": 1, **fields}, ensure_ascii=False) + "\n").encode()


USER = {"role": "user", "content": "one\u2028two\u0085three"}
ODD = b"".join([
    b"not json\n", b"[1, 2]\n", b"\n", b"\r\n",
    _line("session_metadata", cwd="/work", agent="a"),
    _line(message=USER, id="aaaaaaaa", parent=None),
    # A torn two-byte character inside a string.
    _line(message={"role": "user", "content": "X"}, id="bbbbbbbb", parent="aaaaaaaa").replace(b'"X"', b'"caf\xc3"'),
    _line("title", title="named"),
])


@pytest.fixture
def chat(tmp_path):
    path = tmp_path / "chat" / "session.jsonl"
    path.parent.mkdir()
    path.write_bytes(ODD)
    return path


def test_every_reader_reads_the_same_records_of_an_odd_file(chat):
    contents = [USER["content"], "caf\ufffd"]
    assert [m["content"] for m in memory.load_replay_messages(chat)] == contents
    transcript = session_text.current(chat)
    assert [row.id for row in transcript.rows()] == ["aaaaaaaa", "bbbbbbbb"]
    assert session_catalog.session_title(chat) == "named"
    assert session_catalog.first_metadata(chat)["cwd"] == "/work"
    assert [r["message"]["content"] for r in session_summary._records(chat, 0)[1] if "message" in r] == contents
    branch = session_catalog.branch_session(chat, "bbbbbbbb", cwd=chat.parent)
    assert [m["content"] for m in memory.load_replay_messages(branch)] == contents


@pytest.mark.parametrize("cut", [1, 9, 40])
def test_a_line_still_being_written_is_read_once_it_is_whole(chat, cut):
    whole = _line(message={"role": "user", "content": "later"}, id="cccccccc", parent="bbbbbbbb")
    with chat.open("ab") as stream:
        stream.write(whole[:-cut])
    # Without its LF alone the line is whole: replay and transcript both take it.
    seen = 3 if cut == 1 else 2
    assert len(memory.load_replay_messages(chat)) == len(session_text.current(chat).rows()) == seen
    with chat.open("ab") as stream:
        stream.write(whole[-cut:])
    assert len(memory.load_replay_messages(chat)) == len(session_text.current(chat).rows()) == 3


def test_records_give_the_offset_each_line_ends_at():
    ends = [end for end, _, _ in session_store.records(io.BytesIO(ODD))]
    assert ends == [sum(map(len, ODD.splitlines(keepends=True)[:n + 1])) for n in range(ODD.count(b"\n"))]


def test_a_lookup_reads_only_what_was_appended_since_the_last(chat, monkeypatch):
    memory.append_workspace_mark(chat, Path("/w"))
    memory.record_turn_mode(chat, "yolo")
    assert memory.last_workspace(chat)["cwd"] == "/w"
    read = []
    real = session_store.records

    def counted(stream, start=0):
        for found in real(stream, start):
            read.append(found)
            yield found

    monkeypatch.setattr(session_store, "records", counted)
    for _ in range(3):
        assert memory.last_workspace(chat)["cwd"] == "/w"
        assert memory.last_turn_mode(chat) == "yolo"
        assert memory.load_system_prompt(chat) is None
        assert session_catalog.session_title(chat) == "named"
        assert session_catalog.last_stamp(chat) is None
    assert read == []
    session_catalog.append_title(chat, "renamed")
    assert session_catalog.session_title(chat) == "renamed"
    assert len(read) == 1
