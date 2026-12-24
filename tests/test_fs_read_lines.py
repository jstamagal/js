"""Read pagination counts file newlines, not Unicode paragraph separators."""

import re

import pytest

from js.toolkit import file_bytes, fs, patch, tool_screen
from js.toolkit.core import ToolContext


@pytest.mark.parametrize("separator", ["\v", "\f", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029"])
def test_read_preserves_non_newline_separators(tmp_path, separator):
    target = tmp_path / "source.txt"
    target.write_text(f"one{separator}two\nthree{separator}four\nfive\n", encoding="utf-8")
    context = ToolContext(cwd=tmp_path)

    result = fs.fs_read(str(target), context=context)

    assert result == f"1|one{separator}two\n2|three{separator}four\n3|five"
    assert context.reads.coverage(target).ranges == [(1, 3)]


@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"])
@pytest.mark.parametrize("ending", ["", "newline", "blank"])
def test_read_counts_only_real_lines(tmp_path, newline, ending):
    target = tmp_path / "source.txt"
    text = newline.join(["one", "two"])
    if ending:
        text += newline
    if ending == "blank":
        text += newline
    target.write_bytes(text.encode("utf-8"))
    context = ToolContext(cwd=tmp_path)

    result = fs.fs_read(str(target), context=context)

    assert result == "1|one\n2|two" + ("\n3|" if ending == "blank" else "")
    assert context.reads.coverage(target).ranges == [(1, 3 if ending == "blank" else 2)]


@pytest.mark.parametrize("text, expected", [("\n", "1|"), ("\n\n", "1|\n2|")])
def test_read_blank_lines(tmp_path, text, expected):
    target = tmp_path / "blank.txt"
    target.write_bytes(text.encode("utf-8"))

    assert fs.fs_read(str(target), context=ToolContext(cwd=tmp_path)) == expected


def test_read_empty_file_has_no_numbered_lines(tmp_path):
    target = tmp_path / "empty.txt"
    target.touch()
    context = ToolContext(cwd=tmp_path)

    result = fs.fs_read(str(target), context=context)

    assert str(target) in result and file_bytes.hash_bytes(b"") in result
    assert "1|" not in result and not result.startswith("ERROR")
    assert not context.reads.coverage(target).ranges


def test_read_ranges_keep_physical_line_numbers(tmp_path):
    target = tmp_path / "source.txt"
    target.write_text("one\ftwo\nthree\u2028four\nfive\n", encoding="utf-8")
    context = ToolContext(cwd=tmp_path, max_read_lines=1)

    result = fs.fs_read(str(target), start_line=2, context=context)

    assert result.startswith("2|three\u2028four\n")
    # The screen reads the file's line count from the paging note.
    assert tool_screen.tool_output("read", result).read[1] == 3
    assert re.search(r"start_line\W+3\b", result)
    assert context.reads.coverage(target).ranges == [(2, 2)]
    assert fs.fs_read(str(target), start_line=3, context=context) == "3|five"


def test_a_text_file_is_read_whatever_its_suffix(tmp_path):
    context = ToolContext(cwd=tmp_path)
    for name in ("mesh.obj", "list.bin", "disk.img", "rows.db"):
        (tmp_path / name).write_text("v 0 0 0\nv 1 0 0\n", encoding="utf-8")
        assert fs.fs_read(name, context=context) == "1|v 0 0 0\n2|v 1 0 0"
        text, _, note = fs.fs_read(name, start_byte=0, end_byte=7, context=context).partition("\n")
        assert text == "v 0 0 0"
        assert re.search(r"start_byte\W+7\b", note) and "16" in note.replace(str(tmp_path), "")


def test_a_file_with_nul_bytes_is_refused_whatever_its_suffix(tmp_path):
    context = ToolContext(cwd=tmp_path)
    (tmp_path / "data.xyz").write_bytes(b"ab\x00cd\n")
    for arguments in ({}, {"start_line": 1}, {"start_byte": 0}):
        assert fs.fs_read("data.xyz", context=context, **arguments).startswith("ERROR: ")
    # A source file may hold one and is still text.
    (tmp_path / "data.py").write_bytes(b"ab\x00cd\n")
    assert fs.fs_read("data.py", context=context) == "1|ab\x00cd"


@pytest.mark.parametrize("max_file_bytes", [10_000, 4])
def test_a_latin_1_file_is_shown_and_says_it_is_not_utf_8(tmp_path, max_file_bytes):
    target = tmp_path / "old.txt"
    target.write_bytes(b"caf\xe9 one\nTARGET\n")
    context = ToolContext(cwd=tmp_path, max_file_bytes=max_file_bytes)

    result = fs.fs_read(str(target), start_line=1, context=context)

    assert result.startswith("1|caf\ufffd one\n2|TARGET\n") and "UTF-8" in result
    assert patch.patch(str(target), old_string="TARGET", new_string="x", context=context).startswith("ERROR: ")
    assert target.read_bytes() == b"caf\xe9 one\nTARGET\n"


def test_a_file_that_holds_the_replacement_character_is_valid_utf_8(tmp_path):
    target = tmp_path / "new.txt"
    target.write_text("a \ufffd b\n", encoding="utf-8")
    for limit in (10_000, 4):
        context = ToolContext(cwd=tmp_path, max_file_bytes=limit)
        assert fs.fs_read(str(target), start_line=1, context=context) == "1|a \ufffd b"
