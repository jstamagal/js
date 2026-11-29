"""Crash and storage faults leave a complete committed conversation readable."""

import errno
import json
import os
import selectors
import signal
import stat
import subprocess
import sys

import pytest

from js import memory, session_store, session_text

ORIGINAL = [{"role": "user", "content": "question"}, {"role": "assistant", "content": "original answer"}]
REPLACEMENT = [{"role": "user", "content": "edited question"}, {"role": "assistant", "content": "edited answer"}]


def test_killed_writer_with_rollback_on_disk_keeps_original_chat(tmp_path):
    path = tmp_path / "session.jsonl"
    memory.persist_messages(path, ORIGINAL)
    before = path.read_bytes()
    child = """
import os
import signal
import sys
from pathlib import Path
from js import memory, session_store

opened = session_store._open_locked

class InterruptedWrite:
    def __enter__(self):
        return self

    def __init__(self, stream):
        self.stream = stream

    def __exit__(self, *exc):
        self.stream.close()

    def __getattr__(self, name):
        return getattr(self.stream, name)

    def write(self, data):
        marker, rest = data.split(b"\\n", 1)
        self.stream.write(marker + b"\\n" + rest[:8])
        os.fsync(self.fileno())
        print("ready", flush=True)
        signal.pause()

def interrupt(path, mode, **kwargs):
    stream = opened(path, mode, **kwargs)
    return InterruptedWrite(stream) if mode == "a+b" else stream

session_store._open_locked = interrupt
memory.persist_messages(Path(sys.argv[1]), [{"role": "user", "content": "replacement"}])
"""
    with subprocess.Popen([sys.executable, "-c", child, str(path)], stdout=subprocess.PIPE) as writer:
        try:
            with selectors.DefaultSelector() as ready:
                ready.register(writer.stdout, selectors.EVENT_READ)
                assert ready.select(timeout=10)
                assert writer.stdout.readline() == b"ready\n"
            pending = path.read_bytes()[len(before):].splitlines()
            assert json.loads(pending[0])["marker"] == "rollback_to:0"
            assert len(pending) == 2
        finally:
            writer.kill()
            assert writer.wait(timeout=10) == -signal.SIGKILL

    snapshot = memory.load_replay_messages(path)
    assert snapshot == ORIGINAL
    assert "original answer" in session_text.render(path)
    snapshot[:] = REPLACEMENT
    memory.persist_messages(path, snapshot)
    assert memory.load_replay_messages(path) == REPLACEMENT
    original_last = json.loads(before.splitlines()[-1])
    rollback, user, assistant = map(json.loads, path.read_bytes()[len(before):].splitlines())
    assert rollback["parent"] == original_last["id"]
    assert user["parent"] == rollback["id"]
    assert assistant["parent"] == user["id"]


@pytest.mark.parametrize("rewrite", [False, True], ids=["single-append", "rewrite"])
def test_persistent_sync_and_truncate_failures_hide_tentative_records(tmp_path, monkeypatch, rewrite):
    path = tmp_path / "session.jsonl"
    memory.persist_messages(path, ORIGINAL)
    inode = path.stat()
    live = memory.load_replay_messages(path)
    stamp = memory.stamp_for("uncommitted model", "provider", "high")

    def save():
        if rewrite:
            live[:] = REPLACEMENT
            memory.persist_messages(path, live, stamp)
        else:
            memory.append_message(path, {"role": "assistant", "content": "edited answer"}, stamp)

    sync = os.fsync
    truncate = os.ftruncate

    def no_sync(fd):
        if os.path.samestat(os.fstat(fd), inode):
            raise OSError(errno.ENOSPC, "journal sync failed")
        sync(fd)

    def no_truncate(fd, size):
        if os.path.samestat(os.fstat(fd), inode):
            raise OSError(errno.ENOSPC, "journal truncate failed")
        truncate(fd, size)

    with monkeypatch.context() as faults:
        faults.setattr(os, "fsync", no_sync)
        faults.setattr(os, "ftruncate", no_truncate)
        with pytest.raises(OSError, match="journal sync failed"):
            save()
        leftover = path.read_bytes()
        assert b"edited answer" in leftover
        assert memory.load_replay_messages(path) == ORIGINAL
        assert memory.last_reply_stamp(path) is None
        session_text.refresh(path)
        assert "edited answer" not in session_store.text_path(path).read_text()
        assert "edited answer" not in session_text.render(path)
        with pytest.raises(OSError, match="journal truncate failed"):
            save()
        assert path.read_bytes() == leftover

    save()
    expected = REPLACEMENT if rewrite else [*ORIGINAL, {"role": "assistant", "content": "edited answer"}]
    assert memory.load_replay_messages(path) == expected
    assert memory.last_reply_stamp(path) == stamp
    assert path.read_bytes().count(b"edited answer") == 1


def test_final_directory_sync_failure_keeps_visible_append_owned(tmp_path, monkeypatch, caplog):
    path = tmp_path / "session.jsonl"
    memory.persist_messages(path, ORIGINAL)
    snapshot = memory.load_replay_messages(path)
    before = path.stat().st_size
    sync = os.fsync

    def fail_after_publication(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode) and path.stat().st_size > before:
            raise OSError(errno.ENOSPC, "directory sync failed")
        sync(fd)

    new_message = {"role": "user", "content": "next question"}
    with monkeypatch.context() as faults:
        faults.setattr(os, "fsync", fail_after_publication)
        memory.append_message(path, new_message)
    assert memory.load_replay_messages(path) == [*ORIGINAL, new_message]
    assert "directory sync failed" in caplog.text
    snapshot.extend([new_message, {"role": "assistant", "content": "next answer"}])
    memory.persist_messages(path, snapshot)
    assert memory.load_replay_messages(path) == snapshot


def test_append_keeps_a_legacy_unterminated_record_with_replacement_decoding(tmp_path, monkeypatch):
    from collections import OrderedDict

    path = tmp_path / "session.jsonl"
    legacy = b'{"kind":"message","version":1,"id":"legacy","message":{"role":"user","content":"a\xffb"}}'
    path.write_bytes(legacy)
    previous = memory.load_replay_messages(path)

    title = session_store.append(path, {"kind": "title", "title": "named"})
    assert title["parent"] == "legacy"
    assert path.read_bytes().startswith(legacy + b"\n")
    assert memory.load_replay_messages(path) == previous == [{"role": "user", "content": "a\ufffdb"}]

    # The title is outside the conversation path. A cold chain must recover
    # the same parent from the now newline-terminated legacy record.
    monkeypatch.setattr(session_store, "_chains", OrderedDict())
    reply = session_store.append(path, {"kind": "message", "version": 1,
                                        "message": {"role": "assistant", "content": "reply"}})
    assert reply["parent"] == "legacy"
