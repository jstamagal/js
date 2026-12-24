"""Byte-level regressions for write/patch newline and UTF-8 contracts."""

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from js.toolkit import fs, patch
from js.toolkit.core import ToolContext
from js.toolkit.pi_files import pi_edit


@pytest.mark.parametrize("newline", [b"\n", b"\r\n", b"\r"], ids=["lf", "crlf", "cr"])
def test_write_preserves_existing_newlines(tmp_path, newline):
    target = tmp_path / "file.txt"
    original = newline.join([b"a", b"b", b""])
    target.write_bytes(original)
    context = ToolContext(cwd=tmp_path)
    assert not fs.fs_read(str(target), context=context).startswith("ERROR")

    result = fs.write(str(target), "A\nB\n", overwrite=True, context=context)

    assert not result.startswith("ERROR")
    assert target.read_bytes() == newline.join([b"A", b"B", b""])


@pytest.mark.parametrize("newline", [b"\n", b"\r\n", b"\r"], ids=["lf", "crlf", "cr"])
def test_patch_preserves_unedited_bytes(tmp_path, newline):
    target = tmp_path / "file.txt"
    original = newline.join([b"alpha", b"beta", b"gamma", b""])
    target.write_bytes(original)
    context = ToolContext(cwd=tmp_path)
    assert not fs.fs_read(str(target), context=context).startswith("ERROR")

    result = patch.patch(str(target), old_string="beta\n", new_string="BETA\n", context=context)

    assert not result.startswith("ERROR")
    assert target.read_bytes() == original.replace(b"beta", b"BETA")


@pytest.mark.parametrize("original", [b"alpha\rbeta\rgamma\r", b"alpha\r\nbeta\ngamma\r\n"])
def test_cr_patch_requires_read_of_actual_target_line(tmp_path, original):
    target = tmp_path / "file.txt"
    target.write_bytes(original)
    context = ToolContext(cwd=tmp_path, file_require_read=True)
    fs.fs_read(str(target), start_line=1, end_line=1, context=context)

    result = patch.patch(str(target), old_string="gamma", new_string="GAMMA", context=context)

    assert result.startswith("ERROR") and "3" in result
    assert target.read_bytes() == original


def test_cr_patch_tracks_read_ranges_after_inserting_lines(tmp_path):
    target = tmp_path / "file.txt"
    target.write_bytes(b"alpha\rbeta\rgamma\r")
    context = ToolContext(cwd=tmp_path, file_require_read=True)
    fs.fs_read(str(target), start_line=2, end_line=2, context=context)

    result = patch.patch(
        str(target),
        edits=[
            {"old_string": "beta", "new_string": "one\ntwo"},
            {"old_string": "two", "new_string": "TWO"},
        ],
        context=context,
    )

    assert not result.startswith("ERROR")
    assert target.read_bytes() == b"alpha\rone\rTWO\rgamma\r"
    assert context.reads.coverage(target).ranges == [(2, 3)]
    result = patch.patch(str(target), old_string="gamma", new_string="GAMMA", context=context)
    assert result.startswith("ERROR") and "4" in result


@pytest.mark.parametrize("newline", [b"\r\n", b"\r"], ids=["crlf", "cr"])
def test_failed_patch_batch_preserves_bytes_and_snapshot_state(tmp_path, newline):
    target = tmp_path / "file.txt"
    original = newline.join([b"alpha", b"beta", b""])
    target.write_bytes(original)
    context = ToolContext(cwd=tmp_path)
    fs.fs_read(str(target), context=context)
    coverage = context.reads.coverage(target)

    result = patch.patch(
        str(target),
        edits=[
            {"old_string": "alpha\n", "new_string": "ALPHA\n"},
            {"old_string": "missing", "new_string": "replacement"},
        ],
        context=context,
    )

    # It names the edit that failed and what that edit looked for.
    assert result.startswith("ERROR") and "2" in result and "missing" in result
    assert target.read_bytes() == original
    assert context.reads.coverage(target) == coverage


def test_patch_refuses_an_ambiguous_overlapping_match(tmp_path):
    target = tmp_path / "file.txt"
    original = "ababa\n"
    target.write_text(original)
    context = ToolContext(cwd=tmp_path)
    fs.fs_read(str(target), context=context)

    result = patch.patch(str(target), old_string="aba", new_string="X", context=context)

    # Unlike a miss, it names the argument that edits every match.
    assert result.startswith("ERROR") and "replace_all" in result
    assert target.read_text() == original


def test_patch_replace_all_rewrites_non_overlapping_occurrences(tmp_path):
    target = tmp_path / "file.txt"
    target.write_text("ababa\n")
    context = ToolContext(cwd=tmp_path)
    fs.fs_read(str(target), context=context)

    result = patch.patch(
        str(target), old_string="aba", new_string="X", replace_all=True, context=context
    )

    assert not result.startswith("ERROR")
    assert target.read_text() == "Xba\n"


def test_patch_batch_skips_an_edit_that_normalizes_to_a_noop(tmp_path):
    target = tmp_path / "file.txt"
    target.write_bytes(b"alpha\nbeta\ngamma\n")
    context = ToolContext(cwd=tmp_path)
    fs.fs_read(str(target), context=context)

    result = patch.patch(
        str(target),
        edits=[
            {"old_string": "beta\r\n", "new_string": "beta\n"},
            {"old_string": "alpha\n", "new_string": "ALPHA\n"},
            {"old_string": "gamma\n", "new_string": "GAMMA\n"},
        ],
        context=context,
    )

    assert not result.startswith("ERROR")
    # What comes before the diff names the edit left out: 1, which is neither
    # the number of edits given nor of those made.
    assert re.search(r"\b1\b", result.partition("\n---")[0].replace(str(target), ""))
    assert target.read_bytes() == b"ALPHA\nbeta\nGAMMA\n"


def test_patch_diff_marks_a_missing_final_newline(tmp_path):
    target = tmp_path / "file.txt"
    target.write_bytes(b"one\ntwo\nthree")
    context = ToolContext(cwd=tmp_path)
    fs.fs_read(str(target), context=context)

    result = patch.patch(str(target), old_string="three", new_string="THREE", context=context)

    body = result.splitlines()
    start = body.index("@@ -1,3 +1,3 @@")
    assert body[start:] == [
        "@@ -1,3 +1,3 @@",
        " one",
        " two",
        "-three",
        "\\ No newline at end of file",
        "+THREE",
        "\\ No newline at end of file",
    ]
    assert target.read_bytes() == b"one\ntwo\nTHREE"


@pytest.mark.parametrize("operation", ["patch", "write"])
def test_utf8_edit_under_ascii_locale(tmp_path, operation):
    script = r'''
import codecs
import locale
import sys
from pathlib import Path
from js.toolkit import fs, patch
from js.toolkit.core import ToolContext
from js.toolkit.pi_files import pi_edit

assert codecs.lookup(locale.getpreferredencoding(False)).name == "ascii"
target = Path(sys.argv[1]) / "file.txt"
target.write_bytes(b"caf\xc3\xa9\r\n")
context = ToolContext(cwd=target.parent)
result = fs.fs_read(str(target), context=context)
assert not result.startswith("ERROR"), ascii(result)
if sys.argv[2] == "patch":
    result = patch.patch(str(target), old_string="caf\u00e9", new_string="th\u00e9", context=context)
    assert not result.startswith("ERROR"), ascii(result)
else:
    result = fs.write(str(target), "th\u00e9\n", overwrite=True, context=context)
    assert not result.startswith("ERROR"), ascii(result)
assert target.read_bytes() == b"th\xc3\xa9\r\n", repr(target.read_bytes())
'''
    result = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path), operation],
        cwd=Path(__file__).resolve().parents[1],
        env={**os.environ, "LC_ALL": "C", "PYTHONUTF8": "0", "PYTHONCOERCECLOCALE": "0"},
        capture_output=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr.decode("utf-8", errors="replace")


def test_patch_miss_names_the_closest_line(tmp_path):
    from js.toolkit import ToolContext, fs, patch
    target = tmp_path / "cli.cpp"
    target.write_text('int a;\n" charts examples/revenue.csv -t pie3d -T \'Revenue mix\'\\n"\nint b;\n')
    context = ToolContext(cwd=tmp_path)
    fs.fs_read(str(target), context=context)
    result = patch.patch(
        str(target),
        old_string='" charts example/revenue.csv -t pie3d -T \'Revenue mix\'\\n"',
        new_string="x",
        context=context,
    )
    assert result.startswith("ERROR")
    assert "2" in result and "examples/revenue.csv" in result


def test_registered_setting_can_disable_fuzzy_edits(tmp_path):
    from types import SimpleNamespace

    from js import turn_settings
    from js.toolkit import fs, patch
    from js.toolkit.core import ToolContext

    target = tmp_path / "quotes.txt"
    original = 'say “before”\n'
    target.write_text(original)
    context = ToolContext(cwd=tmp_path)
    turn_settings.install(context, SimpleNamespace(**turn_settings.project({"EDIT_FUZZY": False})))
    fs.fs_read(str(target), context=context)
    patch.patch(str(target), old_string='say "before"', new_string='say "after"', context=context)
    assert target.read_text() == original


def test_a_new_file_is_written_with_the_bytes_the_model_sent(tmp_path):
    """A new file has no line endings to preserve, so its content goes out
    byte-exact: a .bat or a fixture needing CR or CRLF keeps them."""
    target = tmp_path / "run.bat"
    context = ToolContext(cwd=tmp_path)

    result = fs.write(str(target), "progress 10%\rprogress 100%\nend\n", context=context)

    assert not result.startswith("ERROR")
    assert target.read_bytes() == b"progress 10%\rprogress 100%\nend\n"


MIXED = b"a\nb\r\nc\nd\r\n"


def test_write_keeps_each_line_ending_of_a_mixed_file(tmp_path):
    target = tmp_path / "file.txt"
    target.write_bytes(MIXED)
    context = ToolContext(cwd=tmp_path)
    fs.fs_read(str(target), context=context)

    assert not fs.write(str(target), "a\nB\nadded\nc\nd\n", overwrite=True, context=context).startswith("ERROR")

    # A line changed in place keeps its ending; an added one takes the one before it.
    assert target.read_bytes() == b"a\nB\r\nadded\r\nc\nd\r\n"


def test_append_to_a_mixed_file_ends_its_lines_as_the_last_one_does(tmp_path):
    target = tmp_path / "file.txt"
    target.write_bytes(MIXED)

    assert not fs.write(str(target), "e\nf\n", append=True, context=ToolContext(cwd=tmp_path)).startswith("ERROR")

    assert target.read_bytes() == MIXED + b"e\r\nf\r\n"


def test_an_edit_matches_across_the_mixed_endings_of_a_file(tmp_path):
    target = tmp_path / "file.txt"
    context = ToolContext(cwd=tmp_path)
    for edit in (
        lambda: patch.patch(str(target), old_string="a\nb\nc\n", new_string="a\nB\nc\nnew\n", context=context),
        lambda: pi_edit(str(target), [{"oldText": "a\nb\nc\n", "newText": "a\nB\nc\nnew\n"}], context=context),
    ):
        target.write_bytes(MIXED)
        assert not edit().startswith("ERROR")
        assert target.read_bytes() == b"a\nB\r\nc\nnew\nd\r\n"


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes read-only files")
def test_patching_a_file_js_may_not_write_is_an_error_result(tmp_path):
    target = tmp_path / "file.txt"
    target.write_bytes(b"alpha\n")
    target.chmod(0o444)
    context = ToolContext(cwd=tmp_path)
    fs.fs_read(str(target), context=context)
    coverage = context.reads.coverage(target)

    result = patch.patch(str(target), old_string="alpha", new_string="beta", context=context)

    assert result.startswith("ERROR: ") and "Permission denied" in result
    assert target.read_bytes() == b"alpha\n"
    assert context.reads.coverage(target) == coverage
