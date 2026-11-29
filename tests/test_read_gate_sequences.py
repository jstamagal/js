"""Read -> patch -> write -> read-range -> undo sequences through the real tool
functions: which edits the read gate admits, and which it refuses and why."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

import pytest

from js.toolkit import ToolContext, call_tool, fs, patch
from js.toolkit.registry import build_default_registry
from js.toolkit.subagents import _child_context


def _lines(count: int) -> str:
    return "".join(f"line {n}\n" for n in range(1, count + 1))


def _outcome(result: str) -> str:
    if not result.startswith("ERROR"):
        return "accepted"
    if "must read the file" in result:
        return "unread"
    if "must read the target line" in result:
        return "unseen lines"
    if "since it was read" in result:
        return "changed since read"
    return result


def _patch(context: ToolContext, path, old: str, new: str) -> str:
    return _outcome(patch.patch(file_path=str(path), old_string=old, new_string=new, context=context))


def _read(context: ToolContext, path, start: int | None = None, end: int | None = None) -> None:
    result = fs.fs_read(file_path=str(path), start_line=start, end_line=end, context=context)
    assert not result.startswith("ERROR"), result


def _overwrite(context: ToolContext, path, content: str) -> str:
    return _outcome(fs.write(file_path=str(path), content=content, overwrite=True, context=context))


def _session_context(tmp_path, session: str) -> ToolContext:
    context = ToolContext(cwd=tmp_path)
    context.configure_snapshot_store(tmp_path / "sessions" / session / "session.jsonl")
    return context


def test_an_unread_file_refuses_patch_and_overwrite(tmp_path):
    target = tmp_path / "f.txt"
    target.write_text(_lines(10))
    context = ToolContext(cwd=tmp_path)

    assert _patch(context, target, "line 2\n", "line two\n") == "unread"
    assert _overwrite(context, target, "new\n") == "unread"
    assert target.read_text() == _lines(10)


def test_a_ranged_read_admits_edits_to_its_lines_only(tmp_path):
    target = tmp_path / "f.txt"
    target.write_text(_lines(10))
    context = ToolContext(cwd=tmp_path)

    _read(context, target, 1, 3)
    assert _patch(context, target, "line 2\n", "line two\n") == "accepted"
    assert _patch(context, target, "line 8\n", "line eight\n") == "unseen lines"
    _read(context, target, 6, 10)
    assert _patch(context, target, "line 8\n", "line eight\n") == "accepted"
    assert _patch(context, target, "line 5\n", "line five\n") == "unseen lines"


def test_a_long_old_string_is_its_own_proof(tmp_path):
    target = tmp_path / "f.txt"
    target.write_text("a line long enough to prove what it replaces\n" + _lines(3))
    context = ToolContext(cwd=tmp_path)

    assert _patch(context, target, "a line long enough to prove what it replaces\n", "short\n") == "accepted"


def test_any_page_admits_an_overwrite_and_the_written_file_counts_as_read(tmp_path):
    target = tmp_path / "f.txt"
    target.write_text(_lines(10))
    context = ToolContext(cwd=tmp_path)

    _read(context, target, 1, 2)
    assert _overwrite(context, target, _lines(5)) == "accepted"
    assert _patch(context, target, "line 4\n", "line four\n") == "accepted"


def test_a_new_file_written_by_the_model_counts_as_read(tmp_path):
    target = tmp_path / "new.txt"
    context = ToolContext(cwd=tmp_path)

    assert _outcome(fs.write(file_path=str(target), content=_lines(4), context=context)) == "accepted"
    assert _patch(context, target, "line 3\n", "line three\n") == "accepted"


def test_undo_restores_the_coverage_of_the_restored_content(tmp_path):
    target = tmp_path / "f.txt"
    target.write_text(_lines(10))
    context = ToolContext(cwd=tmp_path)

    _read(context, target, 1, 3)
    assert _patch(context, target, "line 2\n", "line two\n") == "accepted"
    assert _outcome(fs.undo(str(target), context=context)) == "accepted"
    assert target.read_text() == _lines(10)
    assert _patch(context, target, "line 3\n", "line three\n") == "accepted"
    assert _patch(context, target, "line 8\n", "line eight\n") == "unseen lines"


def test_undo_of_an_overwrite_brings_back_the_partial_coverage(tmp_path):
    target = tmp_path / "f.txt"
    target.write_text(_lines(10))
    context = ToolContext(cwd=tmp_path)

    _read(context, target, 1, 2)
    assert _overwrite(context, target, "fresh\n") == "accepted"
    assert _outcome(fs.undo(str(target), context=context)) == "accepted"
    assert _patch(context, target, "line 1\n", "line one\n") == "accepted"
    assert _patch(context, target, "line 9\n", "line nine\n") == "unseen lines"


def test_a_change_on_disk_refuses_once_then_the_retry_goes_through(tmp_path):
    target = tmp_path / "f.txt"
    target.write_text(_lines(40))
    context = ToolContext(cwd=tmp_path)

    _read(context, target)
    target.write_text(_lines(40).replace("line 5\n", "line five, edited elsewhere\n"))
    assert _patch(context, target, "line 30\n", "line thirty\n") == "changed since read"
    assert _patch(context, target, "line 30\n", "line thirty\n") == "accepted"
    assert _overwrite(context, target, "mine\n") == "accepted"


def test_an_overwrite_after_a_change_on_disk_is_refused_once(tmp_path):
    target = tmp_path / "f.txt"
    target.write_text(_lines(3))
    context = ToolContext(cwd=tmp_path)

    _read(context, target, 1, 1)
    target.write_text("moved\n")
    assert _overwrite(context, target, "mine\n") == "changed since read"
    assert _overwrite(context, target, "mine\n") == "accepted"


def test_appended_lines_count_as_seen(tmp_path):
    target = tmp_path / "f.txt"
    target.write_text(_lines(5))
    context = ToolContext(cwd=tmp_path)

    _read(context, target, 1, 2)
    appended = fs.write(file_path=str(target), content="added\n", append=True, context=context)
    assert _outcome(appended) == "accepted"
    assert _patch(context, target, "added\n", "grown\n") == "accepted"
    assert _patch(context, target, "line 2\n", "line two\n") == "accepted"
    assert _patch(context, target, "line 4\n", "line four\n") == "unseen lines"


def test_append_keeps_changes_made_since_the_read(tmp_path):
    target = tmp_path / "f.txt"
    target.write_text("before\n")
    context = ToolContext(cwd=tmp_path)
    _read(context, target)
    target.write_text("changed\n")

    appended = fs.write(file_path=str(target), content="added\n", append=True, context=context)

    assert _outcome(appended) == "accepted"
    assert _overwrite(context, target, "new\n") == "changed since read"
    assert target.read_text() == "changed\nadded\n"


def test_append_reports_observed_hash_without_granting_concurrent_coverage(tmp_path, monkeypatch):
    target = tmp_path / "f.txt"
    target.write_bytes("before é\r\n".encode())
    context = ToolContext(cwd=tmp_path)
    _read(context, target)
    prior = context.reads.coverage(target)
    snapshot = context.snapshot

    def concurrent_append(path):
        with path.open("ab") as stream:
            stream.write("external Ω\r\n".encode())
        return snapshot(path)

    monkeypatch.setattr(context, "snapshot", concurrent_append)
    result = fs.write(file_path=str(target), content="added 😀\n", append=True, context=context)

    actual = "before é\r\nexternal Ω\r\nadded 😀\r\n".encode()
    assert target.read_bytes() == actual
    assert fs.file_bytes.hash_bytes(actual) in result
    assert context.reads.coverage(target) == prior
    assert _patch(context, target, "external Ω", "changed") == "changed since read"


def test_append_to_concurrently_created_file_does_not_grant_whole_coverage(tmp_path, monkeypatch):
    target = tmp_path / "f.txt"
    context = ToolContext(cwd=tmp_path)
    monkeypatch.setattr(context, "snapshot", lambda path: path.write_bytes(b"external\n"))

    result = fs.write(file_path=str(target), content="added\n", append=True, context=context)

    assert target.read_bytes() == b"external\nadded\n"
    assert fs.file_bytes.hash_bytes(target.read_bytes()) in result
    assert _patch(context, target, "external", "changed") == "unread"


def test_append_extends_a_partially_read_file_without_marking_unseen_tail(tmp_path):
    target = tmp_path / "f.txt"
    target.write_bytes(b"seen\nunseen")
    context = ToolContext(cwd=tmp_path)
    _read(context, target, 1, 1)

    result = fs.write(file_path=str(target), content=" joined\nnew\n", append=True, context=context)

    assert target.read_bytes() == b"seen\nunseen joined\nnew\n"
    assert fs.file_bytes.hash_bytes(target.read_bytes()) in result
    assert _patch(context, target, "new\n", "updated\n") == "accepted"
    assert _patch(context, target, "unseen joined\n", "changed\n") == "unseen lines"


def test_append_readback_error_preserves_success_and_prior_coverage(tmp_path, monkeypatch):
    target = tmp_path / "f.txt"
    target.write_bytes(b"before\n")
    context = ToolContext(cwd=tmp_path)
    _read(context, target)
    prior = context.reads.coverage(target)
    read_bytes = fs.file_bytes.read_regular_bytes

    def cannot_read_after_append(path, **kwargs):
        data = read_bytes(path, **kwargs)
        if data.endswith(b"added\n"):
            raise OSError("readback failed")
        return data

    monkeypatch.setattr(fs.file_bytes, "read_regular_bytes", cannot_read_after_append)
    result = fs.write(file_path=str(target), content="added\n", append=True, context=context)

    assert _outcome(result) == "accepted"
    assert prior.content_hash not in result
    assert context.reads.coverage(target) == prior
    assert target.read_bytes() == b"before\nadded\n"


@pytest.mark.parametrize("remove_during_append", [False, True])
def test_guarded_append_does_not_recreate_a_removed_file(tmp_path, monkeypatch, remove_during_append):
    target = tmp_path / "f.txt"
    target.write_bytes(b"before\n")
    context = ToolContext(cwd=tmp_path)
    _read(context, target)
    expected_hash = context.reads.coverage(target).content_hash
    if remove_during_append:
        check_target = fs._check_append_target

        def unlink_before_check(fd, path, expected):
            path.unlink()
            check_target(fd, path, expected)

        monkeypatch.setattr(fs, "_check_append_target", unlink_before_check)
    else:
        target.unlink()

    result = fs.write(file_path=str(target), content="added\n", append=True,
                      expected_hash=expected_hash, context=context)

    assert result.startswith("ERROR")
    assert not target.exists()
    assert context.undo.count(target) == 0


def test_guarded_append_refuses_same_inode_edit_before_writing(tmp_path, monkeypatch):
    target = tmp_path / "f.txt"
    target.write_bytes(b"before\n")
    context = _session_context(tmp_path, "one")
    expected = fs.file_bytes.hash_bytes(target.read_bytes())
    check_target = fs._check_append_target

    def change_before_check(fd, path, expected):
        path.write_bytes(b"update\n")
        check_target(fd, path, expected)

    monkeypatch.setattr(fs, "_check_append_target", change_before_check)
    result = fs.write(file_path=str(target), content="added\n", append=True, expected_hash=expected, context=context)
    assert result.startswith("ERROR")
    assert target.read_bytes() == b"update\n"
    assert _session_context(tmp_path, "one").undo.count(target) == 0


def test_guarded_append_undo_restores_the_validated_bytes(tmp_path, monkeypatch):
    target = tmp_path / "f.txt"
    original = b"before\n"
    target.write_bytes(original)
    context = _session_context(tmp_path, "one")
    capture = context.snapshot

    def capture_after_append(path, **kwargs):
        assert path.read_bytes() == original + b"added\n"
        return capture(path, **kwargs)

    monkeypatch.setattr(context, "snapshot", capture_after_append)
    result = fs.write(file_path=str(target), content="added\n", append=True,
                      expected_hash=fs.file_bytes.hash_bytes(original), context=context)
    assert not result.startswith("ERROR")
    assert target.read_bytes() == original + b"added\n"
    assert not fs.undo(str(target), context=_session_context(tmp_path, "one")).startswith("ERROR")
    assert target.read_bytes() == original


def test_guarded_append_refuses_replacement_before_writing(tmp_path, monkeypatch):
    target = tmp_path / "f.txt"
    original = b"before\n"
    target.write_bytes(original)
    context = ToolContext(cwd=tmp_path)
    _read(context, target)
    expected_hash = context.reads.coverage(target).content_hash
    moved = tmp_path / "moved.txt"

    check_target = fs._check_append_target

    def replace_before_check(fd, path, expected):
        path.rename(moved)
        path.write_bytes(original)
        check_target(fd, path, expected)

    monkeypatch.setattr(fs, "_check_append_target", replace_before_check)
    result = fs.write(file_path=str(target), content="added\n", append=True,
                      expected_hash=expected_hash, context=context)

    assert result.startswith("ERROR")
    assert target.read_bytes() == moved.read_bytes() == original


@pytest.mark.parametrize("saved", [False, True])
@pytest.mark.parametrize("other_writer", [False, True])
def test_refused_guarded_append_preserves_other_snapshots(tmp_path, monkeypatch, saved, other_writer):
    target = tmp_path / "f.txt"
    target.write_bytes(b"before\n")
    context = _session_context(tmp_path, "one") if saved else ToolContext(cwd=tmp_path)
    _read(context, target)
    expected_hash = context.reads.coverage(target).content_hash
    check_target = fs._check_append_target
    moved = tmp_path / "moved.txt"

    def replace_before_check(fd, path, expected):
        path.rename(moved)
        path.write_bytes(b"replacement\n")
        if other_writer:
            context.snapshot(path)
        check_target(fd, path, expected)

    monkeypatch.setattr(fs, "_check_append_target", replace_before_check)
    result = fs.write(file_path=str(target), content="added\n", append=True,
                      expected_hash=expected_hash, context=context)

    assert result.startswith("ERROR")
    assert context.undo.count(target) == int(other_writer)
    if saved:
        context = _session_context(tmp_path, "one")
        assert context.undo.count(target) == int(other_writer)
    if other_writer:
        target.write_bytes(b"other writer's edit\n")
        assert _outcome(fs.undo(str(target), context=context)) == "accepted"
        assert target.read_bytes() == b"replacement\n"
    later = b"later external edit\n"
    target.write_bytes(later)
    assert fs.undo(str(target), context=context).startswith("ERROR")
    assert target.read_bytes() == later


@pytest.mark.parametrize("older_entry", [False, True])
def test_refused_append_cannot_publish_undo_even_if_drop_write_fails(
    tmp_path, monkeypatch, older_entry,
):
    target = tmp_path / "f.txt"
    target.write_bytes(b"before\n")
    context = _session_context(tmp_path, "one")
    if older_entry:
        context.snapshot(target)
    check_target = fs._check_append_target
    write_fd = os.write
    drop_attempts = []

    def replace_before_check(fd, path, expected):
        path.rename(path.with_suffix(".moved"))
        path.write_bytes(b"external\n")
        check_target(fd, path, expected)

    def refuse_drop(fd, data):
        if bytes(data).startswith(b'{"op":"drop"'):
            drop_attempts.append(True)
            raise OSError("injected undo cancellation write failure")
        return write_fd(fd, data)

    monkeypatch.setattr(fs, "_check_append_target", replace_before_check)
    with monkeypatch.context() as fault:
        fault.setattr(os, "write", refuse_drop)
        result = fs.write(str(target), "added\n", append=True,
                          expected_hash=fs.file_bytes.hash_bytes(b"before\n"), context=context)

    assert result.startswith("ERROR")
    assert target.read_bytes() == b"external\n"
    reopened = _session_context(tmp_path, "one")
    assert reopened.undo.count(target) == int(older_entry)
    assert not drop_attempts
    if older_entry:
        assert _outcome(fs.undo(str(target), context=reopened)) == "accepted"
        assert target.read_bytes() == b"before\n"
    else:
        assert fs.undo(str(target), context=reopened).startswith("ERROR")
        assert target.read_bytes() == b"external\n"


@pytest.mark.parametrize("partial", [b"", b"ad"])
def test_guarded_append_only_publishes_undo_if_the_write_changes_bytes(tmp_path, monkeypatch, partial):
    target = tmp_path / "f.txt"
    target.write_bytes(b"older\n")
    context = _session_context(tmp_path, "one")
    context.snapshot(target)
    original = b"before\n"
    target.write_bytes(original)
    identity = target.stat()
    write_fd = os.write
    remaining = partial

    def fail_file_write(fd, data):
        nonlocal remaining
        if os.path.samestat(os.fstat(fd), identity):
            if not remaining:
                raise OSError("injected append write failure")
            data, remaining = remaining, b""
        return write_fd(fd, data)

    with monkeypatch.context() as fault:
        fault.setattr(os, "write", fail_file_write)
        result = fs.write(str(target), "added\n", append=True,
                          expected_hash=fs.file_bytes.hash_bytes(original), context=context)

    assert result.startswith("ERROR")
    assert target.read_bytes() == original + partial
    reopened = _session_context(tmp_path, "one")
    assert reopened.undo.count(target) == 1 + bool(partial)
    if partial:
        assert _outcome(fs.undo(str(target), context=reopened)) == "accepted"
        assert target.read_bytes() == original
    assert _outcome(fs.undo(str(target), context=reopened)) == "accepted"
    assert target.read_bytes() == b"older\n"


def test_concurrent_guarded_appends_undo_in_write_order(tmp_path, monkeypatch):
    target = tmp_path / "f.txt"
    original = b"before"
    target.write_bytes(original)
    first = _session_context(tmp_path, "one")
    second = _session_context(tmp_path, "one")
    write_fd = os.write
    first_wrote = Event()
    second_started = Event()
    release = Event()

    def pause_after_first_write(fd, data):
        count = write_fd(fd, data)
        if bytes(data) == b"A":
            first_wrote.set()
            assert release.wait(5)
        return count

    def append(instance, content, expected):
        return fs.write(str(target), content, append=True,
                        expected_hash=fs.file_bytes.hash_bytes(expected), context=instance)

    def append_second():
        second_started.set()
        return append(second, "B", original + b"A")

    monkeypatch.setattr(os, "write", pause_after_first_write)
    with ThreadPoolExecutor(2) as pool:
        first_result = pool.submit(append, first, "A", original)
        try:
            assert first_wrote.wait(5)
            second_result = pool.submit(append_second)
            assert second_started.wait(5)
            with pytest.raises(TimeoutError):
                second_result.result(timeout=0.25)
        finally:
            release.set()
        assert _outcome(first_result.result(timeout=5)) == "accepted"
        assert _outcome(second_result.result(timeout=5)) == "accepted"

    assert target.read_bytes() == original + b"AB"
    reopened = _session_context(tmp_path, "one")
    for expected in (original + b"A", original):
        assert _outcome(fs.undo(str(target), context=reopened)) == "accepted"
        assert target.read_bytes() == expected


@pytest.mark.parametrize("boundary", ["before-write", "before-index", "after-index"])
def test_guarded_append_sigkill_reopen_boundary(tmp_path, boundary):
    target = tmp_path / "f.txt"
    target.write_bytes(b"older")
    _session_context(tmp_path, "one").snapshot(target)
    target.write_bytes(b"before")
    script = """
import os
import signal
import sys
from pathlib import Path
from unittest.mock import patch

from js.toolkit import ToolContext, fs

target = Path(sys.argv[1])
boundary = sys.argv[2]
context = ToolContext(cwd=target.parent)
context.configure_snapshot_store(target.parent / "sessions/one/session.jsonl")

def kill():
    os.kill(os.getpid(), signal.SIGKILL)

def replace_before_write(fd, path, expected):
    path.rename(path.with_suffix(".moved"))
    path.write_bytes(b"external")
    kill()

def before_index(fd, entry, *, new_copy):
    assert entry["op"] == "copy" and new_copy.is_file()
    kill()

capture = context.snapshot

def after_index(path, **kwargs):
    capture(path, **kwargs)
    kill()

hook = {
    "before-write": (fs, "_check_append_target", replace_before_write),
    "before-index": (context.undo, "_write_line", before_index),
    "after-index": (context, "snapshot", after_index),
}[boundary]
with patch.object(*hook):
    fs.write(str(target), "A", append=True,
             expected_hash=fs.file_bytes.hash_bytes(b"before"), context=context)
"""
    child = subprocess.run([sys.executable, "-c", script, str(target), boundary],
                           cwd=Path(fs.__file__).parents[2], timeout=10, check=False)

    assert child.returncode == -signal.SIGKILL
    reopened = _session_context(tmp_path, "one")
    assert reopened.undo.count(target) == (2 if boundary == "after-index" else 1)
    if boundary == "before-write":
        assert target.read_bytes() == b"external"
        assert target.with_suffix(".moved").read_bytes() == b"before"
    else:
        assert target.read_bytes() == b"beforeA"
        if boundary == "before-index":
            target.write_bytes(b"external after restart")
            assert _session_context(tmp_path, "one").undo.count(target) == 1
            assert target.read_bytes() == b"external after restart"
        else:
            assert _outcome(fs.undo(str(target), context=reopened)) == "accepted"
            assert target.read_bytes() == b"before"
            assert _outcome(fs.undo(str(target), context=reopened)) == "accepted"
            assert target.read_bytes() == b"older"


def test_append_readback_stops_at_the_observed_size(tmp_path, monkeypatch):
    target = tmp_path / "f.txt"
    target.write_bytes(b"before\n")
    observed = b"before\nadded\n"
    context = ToolContext(cwd=tmp_path)
    _read(context, target)
    real_read = os.read
    inode = target.stat().st_ino
    read_calls = 0

    def grow_during_readback(fd, size):
        nonlocal read_calls
        info = os.fstat(fd)
        if info.st_ino == inode and info.st_size >= len(observed):
            read_calls += 1
            if read_calls <= 3:
                with target.open("ab") as stream:
                    stream.write(b"more\n")
        return real_read(fd, size)

    monkeypatch.setattr(os, "read", grow_during_readback)
    result = fs.write(file_path=str(target), content="added\n", append=True,
                      context=context)

    observed_hash = fs.file_bytes.hash_bytes(observed)
    assert observed_hash in result
    assert target.read_bytes() == observed + b"more\n"
    assert read_calls == 1
    assert context.reads.coverage(target).content_hash == observed_hash
    monkeypatch.setattr(os, "read", real_read)
    assert _patch(context, target, "more\n", "changed\n") == "changed since read"


def test_coverage_and_undo_survive_a_restart_on_the_same_session(tmp_path):
    target = tmp_path / "f.txt"
    target.write_text(_lines(10))
    first = _session_context(tmp_path, "one")
    _read(first, target, 1, 3)
    assert _patch(first, target, "line 1\n", "line one\n") == "accepted"

    restarted = _session_context(tmp_path, "one")
    assert _patch(restarted, target, "line 2\n", "line two\n") == "accepted"
    assert _patch(restarted, target, "line 8\n", "line eight\n") == "unseen lines"
    assert _outcome(fs.undo(str(target), context=restarted)) == "accepted"
    assert _outcome(fs.undo(str(target), context=restarted)) == "accepted"
    assert target.read_text() == _lines(10)


def test_another_session_starts_without_coverage(tmp_path):
    target = tmp_path / "f.txt"
    target.write_text(_lines(10))
    context = _session_context(tmp_path, "one")
    _read(context, target)

    context.configure_snapshot_store(tmp_path / "sessions" / "two" / "session.jsonl")
    assert _patch(context, target, "line 2\n", "line two\n") == "unread"
    assert _outcome(fs.undo(str(target), context=context)) != "accepted"


def test_reads_before_the_first_session_carry_into_it(tmp_path):
    target = tmp_path / "f.txt"
    target.write_text(_lines(10))
    context = ToolContext(cwd=tmp_path)
    _read(context, target, 1, 3)

    context.configure_snapshot_store(tmp_path / "sessions" / "one" / "session.jsonl")
    assert _patch(context, target, "line 2\n", "line two\n") == "accepted"
    assert _patch(context, target, "line 8\n", "line eight\n") == "unseen lines"


def test_a_subagent_has_its_own_reads(tmp_path):
    parents_file = tmp_path / "parent.txt"
    parents_file.write_text(_lines(5))
    childs_file = tmp_path / "child.txt"
    childs_file.write_text(_lines(5))
    parent = ToolContext(cwd=tmp_path)
    _read(parent, parents_file)
    child = _child_context(parent, None, "worker")

    assert _patch(child, parents_file, "line 2\n", "line two\n") == "unread"
    _read(child, childs_file)
    assert _patch(parent, childs_file, "line 2\n", "line two\n") == "unread"
    assert _patch(child, childs_file, "line 2\n", "line two\n") == "accepted"


def test_with_file_require_read_off_nothing_is_gated(tmp_path):
    target = tmp_path / "f.txt"
    target.write_text(_lines(10))
    context = ToolContext(cwd=tmp_path, file_require_read=False)

    assert _patch(context, target, "line 2\n", "line two\n") == "accepted"
    assert _overwrite(context, target, "new\n") == "accepted"


def test_a_notebook_cell_edit_needs_a_read_of_the_notebook(tmp_path):
    target = tmp_path / "nb.ipynb"
    target.write_text(json.dumps({
        "cells": [{"cell_type": "markdown", "id": "a1", "metadata": {}, "source": ["old"]}],
        "metadata": {}, "nbformat": 4, "nbformat_minor": 5,
    }))
    context = ToolContext(cwd=tmp_path)
    registry = build_default_registry()

    def edit() -> str:
        return _outcome(call_tool(registry.resolve("notebook_edit"),
                                  {"file_path": str(target), "cell_id": "a1", "new_source": "new"}, context))

    assert edit() == "unread"
    call_tool(registry.resolve("read"), {"file_path": str(target)}, context)
    assert edit() == "accepted"
    assert edit() == "accepted"
