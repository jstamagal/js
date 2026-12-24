"""fs_search (ripgrep-backed) + FIFO-safety coverage.

These exercise the rewrite of fs_search onto `rg` and the never-hang guarantees
around non-regular files (findings 63/64). They run offline; they require the
real `rg` binary, which the box provides and `just install` provisions.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading

import pytest

from js.toolkit import ToolContext, file_bytes, file_search
from js.toolkit.file_search import fs_search
from js.toolkit.fs import fs_read

requires_rg = pytest.mark.skipif(shutil.which("rg") is None, reason="ripgrep not installed")


def _call_with_timeout(fn, *args, timeout=10.0, **kwargs):
    """Run fn in a thread and fail if it does not return within `timeout`.

    A regression on the FIFO hole would block forever, so a plain call would
    hang the whole suite; this turns a hang into a test failure instead."""
    box: dict[str, object] = {}

    def run() -> None:
        box["result"] = fn(*args, **kwargs)

    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(timeout)
    assert not t.is_alive(), f"{getattr(fn, '__name__', fn)} did not return within {timeout}s (hang)"
    return box["result"]


def test_rg_stream_drains_large_walk_diagnostics_without_losing_hits():
    diagnostic_line = b"rg: blocked: Permission denied (os error 13)\n"
    diagnostic = diagnostic_line * 8192
    script = (
        "import sys; "
        f"sys.stderr.buffer.write({diagnostic_line!r} * 8192); "
        "sys.stderr.flush(); "
        "print('match.txt:1:needle'); sys.exit(2)"
    )
    lines, code, stderr, timed_out = file_search._rg_stream(
        [sys.executable, "-c", script], want=100, timeout=2, context=ToolContext(),
    )

    assert not timed_out
    assert code == 2
    assert lines == ["match.txt:1:needle"]
    assert stderr.encode() == diagnostic


@requires_rg
def test_fs_search_content_mode_returns_path_line_text(tmp_path):
    context = ToolContext(cwd=tmp_path)
    target = tmp_path / "code.py"
    target.write_text("class TaskRunner:\n    def run_task(self):\n        return 'x'\n", encoding="utf-8")

    actual = fs_search("TaskRunner", path=".", output_mode="content", context=context)

    assert f"{target}:1:class TaskRunner:" in actual


@requires_rg
def test_fs_search_files_with_matches_is_default(tmp_path):
    context = ToolContext(cwd=tmp_path)
    (tmp_path / "a.txt").write_text("needle here\n", encoding="utf-8")
    (tmp_path / "b.txt").write_text("nothing\n", encoding="utf-8")

    actual = fs_search("needle", path=".", context=context)

    assert str(tmp_path / "a.txt") in actual
    assert "b.txt" not in actual


@requires_rg
def test_fs_search_files_mode_finds_a_filename_without_reading_its_contents(tmp_path):
    context = ToolContext(cwd=tmp_path)
    nested = tmp_path / "package"
    nested.mkdir()
    target = nested / "settings.py"
    target.write_text("value = 42\n", encoding="utf-8")

    actual = fs_search(
        "settings.py",
        path=".",
        output_mode="files",
        context=context,
    )

    assert actual == str(target)


@requires_rg
def test_fs_search_slash_glob_is_relative_to_the_search_root(tmp_path):
    """ripgrep matches a slash-bearing glob against paths relative to its own
    working directory, so `src/*.py` needs rg's cwd at the absolute search root."""
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "app.py").write_text("NEEDLE\n", encoding="utf-8")
    (repo / "src" / "notes.txt").write_text("NEEDLE\n", encoding="utf-8")

    actual = fs_search(
        "NEEDLE",
        path=str(repo),
        glob="src/*.py",
        output_mode="content",
        context=ToolContext(cwd=tmp_path),
    )

    assert actual == f"{repo / 'src' / 'app.py'}:1:NEEDLE"


@requires_rg
def test_fs_search_content_keeps_a_bare_cr_inside_one_match_line(tmp_path):
    """A bare CR in a matched line is file content, not a line break; the result
    stays one `path:line:text` line."""
    target = tmp_path / "cr_only.txt"
    target.write_bytes(b"alpha\rbravo\rgamma\r")

    actual = fs_search(
        "alpha", path=str(target), output_mode="content", context=ToolContext(cwd=tmp_path)
    )

    assert actual == f"{target}:1:alpha\rbravo\rgamma\r"


@requires_rg
def test_fs_search_content_renders_invalid_utf8_as_escapes(tmp_path):
    target = tmp_path / "latin1.txt"
    target.write_bytes(b"caf\xe9 needle\n")

    actual = fs_search(
        "needle", path=str(target), output_mode="content", context=ToolContext(cwd=tmp_path)
    )

    assert actual == f"{target}:1:caf\\xe9 needle"


@requires_rg
def test_fs_search_count_mode_reports_per_file_line_counts(tmp_path):
    context = ToolContext(cwd=tmp_path)
    (tmp_path / "a.txt").write_text("hit\nhit\nmiss\n", encoding="utf-8")

    actual = fs_search("hit", path=".", output_mode="count", context=context)

    assert actual == f"{tmp_path / 'a.txt'}:2"


@requires_rg
def test_fs_search_count_mode_keeps_the_path_for_a_single_file(tmp_path):
    target = tmp_path / "a.txt"
    target.write_text("hit\nhit\n", encoding="utf-8")

    actual = fs_search("hit", path="a.txt", output_mode="count", context=ToolContext(cwd=tmp_path))

    assert actual == f"{target}:2"


@requires_rg
def test_fs_search_rejects_non_positive_head_limit(tmp_path):
    (tmp_path / "a.txt").write_text("hit\n", encoding="utf-8")
    context = ToolContext(cwd=tmp_path)

    for head_limit in (0, -3):
        refused = fs_search("hit", path=".", head_limit=head_limit, context=context)
        assert refused.startswith("ERROR:") and "head_limit" in refused


@requires_rg
def test_fs_search_announces_truncation_at_the_default_cap(tmp_path):
    target = tmp_path / "big.txt"
    target.write_text("".join(f"hit {index}\n" for index in range(10_001)), encoding="utf-8")

    actual = fs_search(
        "hit", path="big.txt", output_mode="content", context=ToolContext(cwd=tmp_path)
    )

    # Every hit is there, or a last line after them names the offset the rest starts at.
    lines = actual.splitlines()
    hits = [line for line in lines if line.startswith(f"{target}:")]
    assert hits
    assert len(hits) == 10_001 or (lines[-1] not in hits and str(len(hits)) in lines[-1])


@requires_rg
def test_fs_search_head_limit_exact_fit_is_not_marked_truncated(tmp_path):
    for index in range(3):
        (tmp_path / f"f{index}.txt").write_text("hit\n", encoding="utf-8")

    actual = fs_search(
        "hit",
        path=".",
        output_mode="files_with_matches",
        head_limit=3,
        context=ToolContext(cwd=tmp_path),
    )

    assert set(actual.splitlines()) == {str(tmp_path / f"f{index}.txt") for index in range(3)}


@requires_rg
def test_fs_search_deduplicates_repeated_search(tmp_path, monkeypatch):
    context = ToolContext(cwd=tmp_path)
    (tmp_path / "a.txt").write_text("token\n", encoding="utf-8")

    first = fs_search("token", path="a.txt", output_mode="content", context=context)
    # The repeat has no ripgrep to run: it is answered from the first.
    monkeypatch.setattr(file_search, "resolve_binary", lambda _cmd: None)
    second = fs_search("token", path="a.txt", output_mode="content", context=context)

    assert f"{tmp_path / 'a.txt'}:1:token" in first
    assert second.startswith(first)


@requires_rg
def test_fs_search_no_matches_is_said_and_is_not_an_error(tmp_path):
    context = ToolContext(cwd=tmp_path)
    (tmp_path / "a.txt").write_text("nothing relevant\n", encoding="utf-8")

    actual = fs_search("zzz_absent_zzz", path=".", context=context)

    assert actual.strip() and not actual.startswith("ERROR")
    assert "a.txt" not in actual


@requires_rg
def test_fs_search_invalid_regex_degrades_without_traceback(tmp_path):
    context = ToolContext(cwd=tmp_path)
    (tmp_path / "a.txt").write_text("data\n", encoding="utf-8")

    actual = fs_search("(", path=".", context=context)

    assert actual.startswith("ERROR:")


@requires_rg
def test_fs_search_regex_error_keeps_the_diagnostic_detail(tmp_path):
    context = ToolContext(cwd=tmp_path)
    (tmp_path / "a.txt").write_text("data\n", encoding="utf-8")

    actual = fs_search("[unclosed", path=".", context=context)

    assert actual.startswith("ERROR:")
    assert "unclosed character class" in actual


@pytest.fixture
def unreadable_dir(tmp_path):
    """A tree with a tagged file and a subdirectory nobody can open."""
    if os.geteuid() == 0:
        pytest.skip("root reads any directory")
    (tmp_path / "open").mkdir()
    (tmp_path / "open" / "tag.txt").write_text("tag here\n", encoding="utf-8")
    locked = tmp_path / "locked"
    locked.mkdir()
    (locked / "tag.txt").write_text("tag here\n", encoding="utf-8")
    locked.chmod(0)
    yield locked
    locked.chmod(0o755)


@requires_rg
@pytest.mark.parametrize("mode", ["files", "files_with_matches", "content", "count"])
def test_fs_search_keeps_its_hits_and_names_an_unreadable_directory(tmp_path, unreadable_dir, mode):
    context = ToolContext(cwd=tmp_path)
    pattern = "*tag*" if mode == "files" else "tag"

    actual = fs_search(pattern, path=".", output_mode=mode, context=context)

    assert not actual.startswith("ERROR:")
    assert str(tmp_path / "open" / "tag.txt") in actual
    assert str(unreadable_dir) in actual


@requires_rg
def test_fs_search_with_only_an_unreadable_directory_is_no_matches_not_an_error(tmp_path, unreadable_dir):
    context = ToolContext(cwd=tmp_path)

    actual = fs_search("zzz_absent_zzz", path=".", context=context)

    assert not actual.startswith("ERROR:")
    assert str(unreadable_dir) in actual


@requires_rg
def test_fs_search_head_limit_and_offset_slice_results(tmp_path):
    context = ToolContext(cwd=tmp_path)
    (tmp_path / "a.txt").write_text("m\n" * 5, encoding="utf-8")

    page = fs_search("m", path="a.txt", output_mode="content", head_limit=2, offset=1, context=context)

    lines = page.splitlines()
    assert lines[:2] == [f"{tmp_path / 'a.txt'}:2:m", f"{tmp_path / 'a.txt'}:3:m"]
    # What follows the page names the offset the next one starts at.
    assert "3" in "\n".join(lines[2:])
    assert ":4:m" not in page


@requires_rg
def test_fs_search_offset_pages_cover_every_entry_once(tmp_path):
    repo = tmp_path / "m"
    repo.mkdir()
    for index in range(50):
        (repo / f"f{index:03d}.txt").write_text("hit\n", encoding="utf-8")
    context = ToolContext(cwd=repo)

    seen: list[str] = []
    for offset in range(0, 50, 10):
        page = fs_search(
            pattern="hit",
            path=str(repo),
            output_mode="files_with_matches",
            head_limit=10,
            offset=offset,
            context=context,
        )
        seen += [line for line in page.splitlines() if line.startswith(str(repo))]

    assert sorted(seen) == [str(repo / f"f{index:03d}.txt") for index in range(50)]


@requires_rg
def test_fs_search_respects_gitignore_in_git_repo(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / ".gitignore").write_text("ignored.txt\n", encoding="utf-8")
    (tmp_path / "kept.txt").write_text("needle\n", encoding="utf-8")
    (tmp_path / "ignored.txt").write_text("needle\n", encoding="utf-8")
    context = ToolContext(cwd=tmp_path)

    actual = fs_search("needle", path=".", context=context)

    assert str(tmp_path / "kept.txt") in actual
    assert "ignored.txt" not in actual


@requires_rg
def test_fs_search_positive_glob_overrides_gitignore(tmp_path):
    """A positive glob is a ripgrep whitelist that outranks ignore rules; the
    description states this instead of pretending the two intersect."""
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / ".gitignore").write_text("secret.txt\n", encoding="utf-8")
    (tmp_path / "secret.txt").write_text("NEEDLE\n", encoding="utf-8")
    (tmp_path / "kept.txt").write_text("NEEDLE\n", encoding="utf-8")
    context = ToolContext(cwd=tmp_path)

    actual = fs_search("NEEDLE", path=".", glob="*.txt", output_mode="content", context=context)

    assert str(tmp_path / "secret.txt") in actual
    assert str(tmp_path / "kept.txt") in actual


@requires_rg
def test_fs_search_rejects_a_positive_glob_with_file_type(tmp_path):
    (tmp_path / "a.txt").write_text("NEEDLE\n", encoding="utf-8")
    (tmp_path / "a.py").write_text("NEEDLE\n", encoding="utf-8")
    context = ToolContext(cwd=tmp_path)

    content = fs_search(
        "NEEDLE", path=".", glob="*.txt", file_type="py", output_mode="content", context=context
    )
    files = fs_search("*.txt", path=".", file_type="py", output_mode="files", context=context)

    assert content.startswith("ERROR:")
    assert files.startswith("ERROR:")


@requires_rg
def test_fs_search_negated_glob_with_file_type_still_filters(tmp_path):
    (tmp_path / "a.py").write_text("NEEDLE\n", encoding="utf-8")
    (tmp_path / "a.txt").write_text("NEEDLE\n", encoding="utf-8")
    context = ToolContext(cwd=tmp_path)

    actual = fs_search(
        "NEEDLE", path=".", glob="!*.txt", file_type="py", output_mode="content", context=context
    )

    assert str(tmp_path / "a.py") in actual
    assert str(tmp_path / "a.txt") not in actual


@requires_rg
def test_fs_search_respects_dot_ignore_file_without_git(tmp_path):
    (tmp_path / ".ignore").write_text("ignored.txt\n", encoding="utf-8")
    (tmp_path / "kept.txt").write_text("needle\n", encoding="utf-8")
    (tmp_path / "ignored.txt").write_text("needle\n", encoding="utf-8")
    context = ToolContext(cwd=tmp_path)

    actual = fs_search("needle", path=".", context=context)

    assert str(tmp_path / "kept.txt") in actual
    assert "ignored.txt" not in actual


@requires_rg
def test_fs_search_skips_binary_files(tmp_path):
    context = ToolContext(cwd=tmp_path)
    (tmp_path / "good.txt").write_text("needle here\n", encoding="utf-8")
    (tmp_path / "bad.bin").write_bytes(b"needle\x00binary\n")

    actual = fs_search("needle", path=".", context=context)

    assert str(tmp_path / "good.txt") in actual
    assert "bad.bin" not in actual


@requires_rg
def test_fs_search_over_directory_with_fifo_does_not_hang(tmp_path):
    context = ToolContext(cwd=tmp_path)
    (tmp_path / "real.txt").write_text("needle\n", encoding="utf-8")
    os.mkfifo(tmp_path / "pipe")

    actual = _call_with_timeout(fs_search, "needle", path=".", context=context, timeout=10.0)

    assert str(tmp_path / "real.txt") in actual


def test_fs_search_explicit_fifo_path_refuses_without_hanging(tmp_path):
    context = ToolContext(cwd=tmp_path)
    os.mkfifo(tmp_path / "pipe")

    actual = _call_with_timeout(fs_search, "needle", path="pipe", context=context, timeout=10.0)

    assert actual.startswith("ERROR:") and str(tmp_path / "pipe") in actual


def test_fs_search_missing_rg_binary_degrades_cleanly(tmp_path, monkeypatch):
    context = ToolContext(cwd=tmp_path)
    (tmp_path / "a.txt").write_text("needle\n", encoding="utf-8")
    monkeypatch.setattr(file_search, "resolve_binary", lambda _cmd: None)

    actual = fs_search("needle", path=".", context=context)

    assert actual == file_search._RG_MISSING


def test_fs_read_of_fifo_refuses_without_hanging(tmp_path):
    context = ToolContext(cwd=tmp_path)
    os.mkfifo(tmp_path / "pipe")

    actual = _call_with_timeout(fs_read, path="pipe", context=context, timeout=10.0)

    assert actual.startswith("ERROR:") and str(tmp_path / "pipe") in actual


def test_fs_read_empty_file_message_uses_resolved_path(tmp_path):
    context = ToolContext(cwd=tmp_path)
    empty = tmp_path / "empty.txt"
    empty.write_text("", encoding="utf-8")

    # Read via the `path=` alias: the empty-file message must name the resolved
    # target, never the literal "None" that file_path holds on this path.
    actual = fs_read(path="empty.txt", context=context)

    assert str(empty) in actual and file_bytes.hash_bytes(b"") in actual
    assert "None" not in actual


def _hidden_tree(tmp_path):
    (tmp_path / "visible.txt").write_text("secret\n", encoding="utf-8")
    (tmp_path / ".hidden.txt").write_text("secret\n", encoding="utf-8")
    (tmp_path / ".env").write_text("secret\n", encoding="utf-8")
    nested = tmp_path / ".hiddendir"
    nested.mkdir()
    (nested / "inner.txt").write_text("secret\n", encoding="utf-8")
    return tmp_path


@requires_rg
def test_fs_search_files_mode_skips_hidden_entries_like_content_mode(tmp_path):
    """files mode passed `pattern` as a whitelist --glob, which outranks ripgrep's
    hidden filter — so it behaved like `rg --files --hidden` and dumped .git
    internals, contradicting the tool description. Every mode skips them now."""
    _hidden_tree(tmp_path)

    actual = fs_search("*", path=".", output_mode="files", context=ToolContext(cwd=tmp_path))

    assert actual.splitlines() == [str(tmp_path / "visible.txt")]


@requires_rg
def test_fs_search_content_mode_glob_does_not_reopen_hidden_files(tmp_path):
    """The same whitelist-override hole reached content mode through `glob`."""
    _hidden_tree(tmp_path)

    actual = fs_search(
        "secret", path=".", glob="*", output_mode="content", context=ToolContext(cwd=tmp_path)
    )

    assert str(tmp_path / ".hidden.txt") not in actual
    assert str(tmp_path / "visible.txt") in actual


@requires_rg
def test_fs_search_dot_leading_glob_still_reaches_hidden_files(tmp_path):
    """Naming a dot-prefixed component is an explicit ask, in either mode."""
    _hidden_tree(tmp_path)

    listed = fs_search(".env*", path=".", output_mode="files", context=ToolContext(cwd=tmp_path))
    matched = fs_search(
        "secret", path=".", glob=".hidden*", output_mode="content", context=ToolContext(cwd=tmp_path)
    )

    assert listed.splitlines() == [str(tmp_path / ".env")]
    assert str(tmp_path / ".hidden.txt") in matched


@requires_rg
def test_fs_search_negated_glob_does_not_reopen_hidden_files(tmp_path):
    """A negated glob filters results; it never broadens the search to hidden
    paths the caller did not ask for."""
    _hidden_tree(tmp_path)

    actual = fs_search(
        "secret",
        path=".",
        glob="!.nope",
        output_mode="files_with_matches",
        context=ToolContext(cwd=tmp_path),
    )

    assert actual.splitlines() == [str(tmp_path / "visible.txt")]


@requires_rg
def test_fs_search_explicit_hidden_path_still_searches_it(tmp_path):
    """The documented escape hatch: point `path` at the hidden file or directory."""
    _hidden_tree(tmp_path)

    listed = fs_search(
        "*", path=str(tmp_path / ".hiddendir"), output_mode="files", context=ToolContext(cwd=tmp_path)
    )
    matched = fs_search(
        "secret",
        path=str(tmp_path / ".hidden.txt"),
        output_mode="content",
        context=ToolContext(cwd=tmp_path),
    )

    assert listed.splitlines() == [str(tmp_path / ".hiddendir" / "inner.txt")]
    assert str(tmp_path / ".hidden.txt") in matched


@pytest.mark.parametrize("glob,asks", [
    (".env", True),
    ("**/.github/*", True),
    ("{.a/**,*.txt}", True),
    ("{src,.github}/*.yml", True),
    ("{src,./lib,..}/*", False),
    ("..data/*", True),
    ("!.env", False),
    ("!.git/**", False),
    ("*.py", False),
    ("./src/*.py", False),
    ("../lib/**", False),
    (None, False),
])
def test_glob_asks_for_hidden_reads_only_dot_prefixed_components(tmp_path, monkeypatch, glob, asks):
    calls = tmp_path / "calls"
    rg = tmp_path / "fake-rg"
    rg.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        f"with open({str(calls)!r}, 'a') as out:\n"
        "    out.write(json.dumps(sys.argv[1:]) + '\\n')\n"
        "sys.exit(1)\n"
    )
    rg.chmod(0o755)
    monkeypatch.setattr(file_search, "resolve_binary", lambda _name: str(rg))
    file_search.fs_search("needle", path=str(tmp_path), glob=glob, output_mode="content",
                          context=ToolContext(cwd=tmp_path))

    [argv] = [json.loads(line) for line in calls.read_text().splitlines()]
    assert ("--hidden" in argv) is asks


def test_fs_search_stays_on_one_file_system_in_every_mode(tmp_path, monkeypatch):
    calls = tmp_path / "calls"
    rg = tmp_path / "fake-rg"
    rg.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        f"with open({str(calls)!r}, 'a') as out:\n"
        "    out.write(json.dumps(sys.argv[1:]) + '\\n')\n"
        "sys.exit(1)\n"
    )
    rg.chmod(0o755)
    monkeypatch.setattr(file_search, "resolve_binary", lambda _name: str(rg))
    context = ToolContext(cwd=tmp_path)
    for mode in ("files", "files_with_matches", "content", "count"):
        file_search.fs_search("needle", path=str(tmp_path), output_mode=mode, context=context)

    seen = [json.loads(line) for line in calls.read_text().splitlines()]
    assert len(seen) == 4
    assert all("--one-file-system" in argv for argv in seen)
