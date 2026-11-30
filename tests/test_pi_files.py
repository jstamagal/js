from __future__ import annotations

import io
import tracemalloc

import pytest

from js.result_caps import cap_result
from js.tool_result_messages import provider_text
from js.toolkit.core import ToolContext
from js.toolkit.pi_files import pi_edit, pi_read as read_tool, pi_write, tools


def pi_read(*args, **kwargs):
    return provider_text(read_tool(*args, **kwargs))


def test_pi_file_tool_schemas():
    schemas = {tool.name: tool.openai_spec()["function"]["parameters"] for tool in tools()}
    read = schemas["pi_read"]
    assert read["required"] == ["path"]
    assert {name: field["type"] for name, field in read["properties"].items()} == {
        "path": "string", "offset": "number", "limit": "number",
    }
    edit = schemas["pi_edit"]
    assert edit["required"] == ["path", "edits"]
    assert edit["properties"]["edits"]["items"]["required"] == ["oldText", "newText"]
    assert schemas["pi_write"]["required"] == ["path", "content"]


def test_pi_read_keeps_text_and_pages(tmp_path):
    context = ToolContext(cwd=tmp_path)
    (tmp_path / "sample").write_bytes(b"\xef\xbb\xbffirst\r\nsecond\n")
    assert pi_read("@sample", context=context) == "\ufefffirst\r\nsecond\n"
    assert pi_read("sample", 2, 1, context=context) == "second\n\n[1 more lines in file. Use offset=3 to continue.]"
    assert pi_read("sample", 3, context=context) == ""
    assert pi_read("sample", 4, context=context).startswith("ERROR:")
    assert pi_read("sample", 1.5, -2, context=context).startswith("\ufefffirst\r\nsecond")


def test_pi_read_uses_complete_lines_at_each_cap(tmp_path):
    context = ToolContext(cwd=tmp_path)
    path = tmp_path / "sample"
    path.write_text("x\n" * 2000)
    assert pi_read("sample", context=context) == "x\n" * 2000
    path.write_text("x\n" * 2001)
    assert pi_read("sample", context=context) == (
        "\n".join(["x"] * 2000) + "\n\n[Showing lines 1-2000 of 2002. Use offset=2001 to continue.]"
    )
    path.write_text("é" * 25600 + "\nnext\n")
    assert pi_read("sample", context=context) == (
        "é" * 25600 + "\n\n[Showing lines 1-1 of 3 (50.0KB limit). Use offset=2 to continue.]"
    )
    result = cap_result(read_tool("sample", context=context), 262144, 51200, context)
    assert provider_text(result).endswith("(50.0KB limit). Use offset=2 to continue.]")
    path.write_text("é" * 26000 + "\nnext\n")
    assert pi_read("sample", context=context).startswith("[Line 1 is ")
    assert pi_read("sample", 2, context=context) == "next\n"


def test_pi_read_treats_marker_in_file_as_text(tmp_path):
    marker = "IMAGE_RESULT\tignored-path\timage/png\tfake attachment"
    (tmp_path / "sample").write_text(marker)
    assert pi_read("sample", context=ToolContext(cwd=tmp_path)) == marker


def test_pi_read_attaches_magic_detected_image(tmp_path, monkeypatch):
    from js import imagefit

    image_module = pytest.importorskip("PIL.Image")
    image = io.BytesIO()
    image_module.new("RGB", (2, 2)).save(image, format="PNG")
    (tmp_path / "sample").write_bytes(image.getvalue())
    monkeypatch.setattr(imagefit, "stored", lambda _: tmp_path / "sample")
    result = read_tool("sample", context=ToolContext(cwd=tmp_path, vision_enabled=True))
    assert result.split("\t")[2:] == ["image/png", "Read image file [image/png]"]


def test_pi_write_overwrites_and_preserves_model_content(tmp_path):
    context = ToolContext(cwd=tmp_path)
    target = tmp_path / "new" / "sample"
    assert pi_write("new/sample", "one\r\n", context=context) == "Successfully wrote to new/sample"
    assert target.read_bytes() == b"one\r\n"
    assert pi_write("new/sample", "two\n", context=context) == "Successfully wrote to new/sample"
    assert target.read_bytes() == b"two\n"


def test_pi_edit_match_original_and_preserve_bom_and_mixed_endings(tmp_path):
    context = ToolContext(cwd=tmp_path)
    target = tmp_path / "sample"
    target.write_bytes("\ufeffone\r\n‘two’  \nretain —\r\nlast".encode())
    edits = [{"oldText": "one", "newText": "one\ninserted"}, {"oldText": "'two'", "newText": "second"}]
    assert pi_edit("sample", edits, context=context) == "Successfully replaced 2 block(s) in sample."
    assert target.read_bytes() == "\ufeffone\r\ninserted\r\nsecond  \nretain —\r\nlast".encode()


def test_pi_edit_preserves_neighboring_bytes_across_unicode_normalization(tmp_path):
    target = tmp_path / "sample"
    target.write_bytes("😀 “cafe\u0301 ﬃ  \r\n가”— ‘留’  \r\n".encode())
    edits = [
        {"oldText": '"café ffi\n가"', "newText": "changed"},
        {"oldText": "‘留’", "newText": "kept"},
    ]

    assert not pi_edit("sample", edits, context=ToolContext(cwd=tmp_path)).startswith("ERROR")
    assert target.read_bytes() == "😀 changed— kept  \r\n".encode()


def test_pi_edit_maps_reordered_combining_marks_to_original_span(tmp_path):
    target = tmp_path / "sample"
    target.write_bytes("before a\u0301\u0327 after".encode())
    edits = [{"oldText": "á\u0327", "newText": "changed"}]

    assert not pi_edit("sample", edits, context=ToolContext(cwd=tmp_path)).startswith("ERROR")
    assert target.read_bytes() == b"before changed after"


@pytest.mark.parametrize(("original", "old"), [
    ("xx", " "), ("aaa", "aa"), ("–––", "--"), ("ﬃ", "fi"),
    ("a\u0327\u0301", "á"),
])
def test_pi_edit_refuses_missing_ambiguous_or_partial_unicode_matches(tmp_path, original, old):
    context = ToolContext(cwd=tmp_path)
    target = tmp_path / "sample"
    target.write_bytes(original.encode())

    assert pi_edit("sample", [{"oldText": old, "newText": "changed"}], context=context).startswith("ERROR")
    assert target.read_bytes() == original.encode()
    assert context.undo.count(target) == 0


@pytest.mark.parametrize("original", ["ffﬁ", "ｆｆﬁ", "ﬀﬁ"])
def test_pi_edit_counts_only_fuzzy_matches_with_complete_source_spans(tmp_path, original):
    target = tmp_path / "sample"
    target.write_bytes(original.encode())

    result = pi_edit("sample", [{"oldText": "ff", "newText": "changed"}],
                     context=ToolContext(cwd=tmp_path))

    assert not result.startswith("ERROR"), result
    assert target.read_bytes() == "changedﬁ".encode()


@pytest.mark.parametrize("ending", [b"", b"\n", b"\r\n"])
@pytest.mark.parametrize("leading", ["", " \t\n"])
def test_pi_edit_uses_the_exact_range_when_fuzzy_matching_trims_it(tmp_path, ending, leading):
    target = tmp_path / "sample"
    target.write_bytes("left ‘untouched’ ".encode() + (leading + "target  ").encode() + ending)

    result = pi_edit("sample", [{"oldText": leading + "target  ", "newText": "changed "}],
                     context=ToolContext(cwd=tmp_path))

    assert not result.startswith("ERROR"), result
    assert target.read_bytes() == "left ‘untouched’ changed ".encode() + ending


def test_pi_edit_rejects_a_trimmed_match_at_another_occurrence(tmp_path):
    target = tmp_path / "sample"
    original = b"first target  \r\nsecond target\n"
    target.write_bytes(original)

    result = pi_edit("sample", [{"oldText": "target  ", "newText": "changed"}],
                     context=ToolContext(cwd=tmp_path))

    assert result.startswith("ERROR")
    assert target.read_bytes() == original


def test_pi_edit_rejects_distinct_exact_and_fuzzy_source_ranges(tmp_path):
    target = tmp_path / "sample"
    original = "f\u0307 ｆ ﬁ".encode()
    target.write_bytes(original)

    result = pi_edit("sample", [{"oldText": "f", "newText": "changed"}],
                     context=ToolContext(cwd=tmp_path))

    assert result.startswith("ERROR")
    assert target.read_bytes() == original


def test_pi_edit_keeps_memory_bounded_on_large_mostly_ascii_line(tmp_path):
    target = tmp_path / "sample"
    prefix = b"x" * (2 * 1024 * 1024)
    target.write_bytes(prefix + " cafe\u0301 TARGET".encode())
    context = ToolContext(cwd=tmp_path)

    tracemalloc.start()
    try:
        result = pi_edit("sample", [{"oldText": "TARGET", "newText": "changed"}], context=context)
        _, peak_bytes = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert not result.startswith("ERROR"), result
    assert target.read_bytes() == prefix + " cafe\u0301 changed".encode()
    assert peak_bytes < 16 * len(prefix)


def test_pi_edit_maps_a_line_once_for_a_batch_of_fuzzy_edits(tmp_path, monkeypatch):
    from js.toolkit import pi_files

    target = tmp_path / "sample"
    prefix = "x" * 10_000
    target.write_bytes(f"{prefix} ‘one’ cafe\u0301".encode())
    edits = [{"oldText": "'one'", "newText": "first"}, {"oldText": "café", "newText": "second"}]
    map_boundaries = pi_files._fuzzy_boundaries
    calls = []

    def record_mapping(*args):
        calls.append(True)
        return map_boundaries(*args)

    monkeypatch.setattr(pi_files, "_fuzzy_boundaries", record_mapping)
    result = pi_edit("sample", edits, context=ToolContext(cwd=tmp_path))

    assert not result.startswith("ERROR"), result
    assert target.read_bytes() == f"{prefix} first second".encode()
    assert len(calls) == 1


def test_pi_edit_accepts_unique_exact_whitespace(tmp_path):
    target = tmp_path / "sample"
    target.write_bytes(b"x y")

    assert not pi_edit("sample", [{"oldText": " ", "newText": "-"}],
                       context=ToolContext(cwd=tmp_path)).startswith("ERROR")
    assert target.read_bytes() == b"x-y"


def test_pi_edit_rejects_overlap_and_replacement_dependent_matches(tmp_path):
    context = ToolContext(cwd=tmp_path)
    target = tmp_path / "sample"
    target.write_text("first next")
    edits = [{"oldText": "first", "newText": "changed"}, {"oldText": "changed", "newText": "invalid"}]
    assert pi_edit("sample", edits, context=context).startswith("ERROR:")
    edits[1]["oldText"] = "first next"
    assert "overlap" in pi_edit("sample", edits, context=context)
    assert target.read_text() == "first next"


def test_pi_edit_preserves_bytes_on_invalid_utf8(tmp_path):
    context = ToolContext(cwd=tmp_path)
    path = tmp_path / "sample"
    original = b"caf\xe9 one\nTARGET\n"
    path.write_bytes(original)
    result = pi_edit("sample", [{"oldText": "TARGET", "newText": "changed"}], context=context)
    assert result.startswith("ERROR")
    assert path.read_bytes() == original
    assert context.undo.count(path) == 0


def test_undo_restores_each_pi_mutation_individually(tmp_path):
    from js.toolkit.fs import undo

    context = ToolContext(cwd=tmp_path)
    path = tmp_path / "sample"
    pi_write("sample", "first", context=context)
    pi_edit("sample", [{"oldText": "first", "newText": "second"}], context=context)
    pi_write("sample", "third", context=context)
    for expected in ("second", "first"):
        undo("sample", context=context)
        assert path.read_text() == expected
    undo("sample", context=context)
    assert not path.exists()
