"""Read -> patch -> write -> read-range sequences through the real tool
functions: which edits the read gate admits, and which it refuses and why."""

from __future__ import annotations

import re

from js.toolkit import ToolContext, file_bytes, fs, patch
from js.toolkit.subagents import _child_context


def _lines(count: int) -> str:
    return "".join(f"line {n}\n" for n in range(1, count + 1))


def _context(tmp_path) -> ToolContext:
    """A gated context, where an old string of 24 characters needs no read."""
    return ToolContext(cwd=tmp_path, file_require_read=True, edit_read_bypass_characters=24)


def _outcome(context: ToolContext, path, tool, **arguments) -> str:
    """What the gate made of a call of ``tool`` on ``path``: let through, or
    refused with the file as it was for the model before the call."""
    seen = context.reads.coverage(path).content_hash
    changed = path.exists() and seen != file_bytes.hash_bytes(path.read_bytes())
    result = tool(file_path=str(path), context=context, **arguments)
    if not result.startswith("ERROR"):
        return "accepted"
    if seen is None:
        return "unread"
    if changed:
        return "changed since read"
    # The model has to be told which lines.
    return "unseen lines" if re.search(r"\d", result.replace(str(path), "")) else result


def _patch(context: ToolContext, path, old: str, new: str) -> str:
    return _outcome(context, path, patch.patch, old_string=old, new_string=new)


def _read(context: ToolContext, path, start: int | None = None, end: int | None = None) -> None:
    result = fs.fs_read(file_path=str(path), start_line=start, end_line=end, context=context)
    assert not result.startswith("ERROR"), result


def _overwrite(context: ToolContext, path, content: str) -> str:
    return _outcome(context, path, fs.write, content=content, overwrite=True)


def _session_context(tmp_path, session: str) -> ToolContext:
    context = _context(tmp_path)
    context.attach_chat(tmp_path / "sessions" / session / "session.jsonl")
    return context


def test_an_unread_file_refuses_patch_and_overwrite(tmp_path):
    target = tmp_path / "f.txt"
    target.write_text(_lines(10))
    context = _context(tmp_path)

    assert _patch(context, target, "line 2\n", "line two\n") == "unread"
    assert _overwrite(context, target, "new\n") == "unread"
    assert target.read_text() == _lines(10)


def test_a_ranged_read_admits_edits_to_its_lines_only(tmp_path):
    target = tmp_path / "f.txt"
    target.write_text(_lines(10))
    context = _context(tmp_path)

    _read(context, target, 1, 3)
    assert _patch(context, target, "line 2\n", "line two\n") == "accepted"
    assert _patch(context, target, "line 8\n", "line eight\n") == "unseen lines"
    _read(context, target, 6, 10)
    assert _patch(context, target, "line 8\n", "line eight\n") == "accepted"
    assert _patch(context, target, "line 5\n", "line five\n") == "unseen lines"


def test_a_long_old_string_is_its_own_proof(tmp_path):
    target = tmp_path / "f.txt"
    target.write_text("a line long enough to prove what it replaces\n" + _lines(3))
    context = _context(tmp_path)

    assert _patch(context, target, "a line long enough to prove what it replaces\n", "short\n") == "accepted"


def test_any_page_admits_an_overwrite_and_the_written_file_counts_as_read(tmp_path):
    target = tmp_path / "f.txt"
    target.write_text(_lines(10))
    context = _context(tmp_path)

    _read(context, target, 1, 2)
    assert _overwrite(context, target, _lines(5)) == "accepted"
    assert _patch(context, target, "line 4\n", "line four\n") == "accepted"


def test_a_new_file_written_by_the_model_counts_as_read(tmp_path):
    target = tmp_path / "new.txt"
    context = _context(tmp_path)

    assert _outcome(context, target, fs.write, content=_lines(4)) == "accepted"
    assert _patch(context, target, "line 3\n", "line three\n") == "accepted"


def test_a_change_on_disk_refuses_once_then_the_retry_goes_through(tmp_path):
    target = tmp_path / "f.txt"
    target.write_text(_lines(40))
    context = _context(tmp_path)

    _read(context, target)
    target.write_text(_lines(40).replace("line 5\n", "line five, edited elsewhere\n"))
    assert _patch(context, target, "line 30\n", "line thirty\n") == "changed since read"
    assert _patch(context, target, "line 30\n", "line thirty\n") == "accepted"
    assert _overwrite(context, target, "mine\n") == "accepted"


def test_an_overwrite_after_a_change_on_disk_is_refused_once(tmp_path):
    target = tmp_path / "f.txt"
    target.write_text(_lines(3))
    context = _context(tmp_path)

    _read(context, target, 1, 1)
    target.write_text("moved\n")
    assert _overwrite(context, target, "mine\n") == "changed since read"
    assert _overwrite(context, target, "mine\n") == "accepted"


def test_appended_lines_count_as_seen(tmp_path):
    target = tmp_path / "f.txt"
    target.write_text(_lines(5))
    context = _context(tmp_path)

    _read(context, target, 1, 2)
    assert _outcome(context, target, fs.write, content="added\n", append=True) == "accepted"
    assert _patch(context, target, "added\n", "grown\n") == "accepted"
    assert _patch(context, target, "line 2\n", "line two\n") == "accepted"
    assert _patch(context, target, "line 4\n", "line four\n") == "unseen lines"


def test_append_keeps_changes_made_since_the_read(tmp_path):
    target = tmp_path / "f.txt"
    target.write_text("before\n")
    context = _context(tmp_path)
    _read(context, target)
    target.write_text("changed\n")

    assert _outcome(context, target, fs.write, content="added\n", append=True) == "accepted"
    assert _overwrite(context, target, "new\n") == "changed since read"
    assert target.read_text() == "changed\nadded\n"


def test_coverage_survives_a_restart_on_the_same_session(tmp_path):
    target = tmp_path / "f.txt"
    target.write_text(_lines(10))
    first = _session_context(tmp_path, "one")
    _read(first, target, 1, 3)
    assert _patch(first, target, "line 1\n", "line one\n") == "accepted"

    restarted = _session_context(tmp_path, "one")
    assert _patch(restarted, target, "line 2\n", "line two\n") == "accepted"
    assert _patch(restarted, target, "line 8\n", "line eight\n") == "unseen lines"


def test_another_session_starts_without_coverage(tmp_path):
    target = tmp_path / "f.txt"
    target.write_text(_lines(10))
    context = _session_context(tmp_path, "one")
    _read(context, target)

    context.attach_chat(tmp_path / "sessions" / "two" / "session.jsonl")
    assert _patch(context, target, "line 2\n", "line two\n") == "unread"


def test_reads_before_the_first_session_carry_into_it(tmp_path):
    target = tmp_path / "f.txt"
    target.write_text(_lines(10))
    context = _context(tmp_path)
    _read(context, target, 1, 3)

    context.attach_chat(tmp_path / "sessions" / "one" / "session.jsonl")
    assert _patch(context, target, "line 2\n", "line two\n") == "accepted"
    assert _patch(context, target, "line 8\n", "line eight\n") == "unseen lines"


def test_a_subagent_has_its_own_reads(tmp_path):
    parents_file = tmp_path / "parent.txt"
    parents_file.write_text(_lines(5))
    childs_file = tmp_path / "child.txt"
    childs_file.write_text(_lines(5))
    parent = _context(tmp_path)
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
