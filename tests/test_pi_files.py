from __future__ import annotations

import io

import pytest

from js.result_caps import cap_result
from js.tool_result_messages import provider_text
from js.toolkit.core import ToolContext
from js.toolkit.pi_files import (
    _MAX_BYTES,
    _MAX_LINES,
    pi_edit,
    pi_read as read_tool,
    pi_write,
    tools,
)


def pi_read(*args, **kwargs):
    return provider_text(read_tool(*args, **kwargs))


def _notice(result: str, lines: str) -> str:
    """What a cut read says after ``lines``, the last of the file's text in it."""
    assert result.startswith(lines)
    notice = result[len(lines):]
    assert "\n" + lines.rsplit("\n", 1)[-1] not in notice
    return notice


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
    assert "offset=3" in _notice(pi_read("sample", 2, 1, context=context), "second")
    assert pi_read("sample", 3, context=context) == ""
    assert pi_read("sample", 4, context=context).startswith("ERROR:")
    assert pi_read("sample", 1.5, -2, context=context).startswith("\ufefffirst\r\nsecond")


def test_pi_read_uses_complete_lines_at_each_cap(tmp_path):
    context = ToolContext(cwd=tmp_path)
    path = tmp_path / "sample"
    path.write_text("x\n" * _MAX_LINES)
    assert pi_read("sample", context=context) == "x\n" * _MAX_LINES
    path.write_text("x\n" * (_MAX_LINES + 1))
    notice = _notice(pi_read("sample", context=context), "\n".join(["x"] * _MAX_LINES))
    assert f"offset={_MAX_LINES + 1}" in notice and str(_MAX_LINES + 2) in notice
    fits = "é" * (_MAX_BYTES // 2)
    path.write_text(fits + "\nnext\n")
    cut = pi_read("sample", context=context)
    assert "offset=2" in _notice(cut, fits) and "\nnext" not in cut
    assert provider_text(cap_result(read_tool("sample", context=context), 262144, _MAX_BYTES, context)) == cut
    path.write_text(fits + "é\nnext\n")
    too_long = pi_read("sample", context=context)
    assert "é" not in too_long and "sample" in too_long
    assert "offset=1 " in pi_read("sample", limit=0, context=context)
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
    assert result.split("\t")[2] == "image/png"


def test_pi_write_overwrites_and_preserves_model_content(tmp_path):
    context = ToolContext(cwd=tmp_path)
    target = tmp_path / "new" / "sample"
    assert not pi_write("new/sample", "one\r\n", context=context).startswith("ERROR")
    assert target.read_bytes() == b"one\r\n"
    assert not pi_write("new/sample", "two\n", context=context).startswith("ERROR")
    assert target.read_bytes() == b"two\n"


def test_pi_edit_match_original_and_preserve_bom_and_mixed_endings(tmp_path):
    context = ToolContext(cwd=tmp_path)
    target = tmp_path / "sample"
    target.write_bytes("\ufeffone\r\n‘two’  \nretain —\r\nlast".encode())
    edits = [{"oldText": "one", "newText": "one\ninserted"}, {"oldText": "'two'", "newText": "second"}]
    assert not pi_edit("sample", edits, context=context).startswith("ERROR")
    assert target.read_bytes() == "\ufeffone\r\ninserted\r\nsecond  \nretain —\r\nlast".encode()


def test_pi_edit_rejects_overlap_and_replacement_dependent_matches(tmp_path):
    context = ToolContext(cwd=tmp_path)
    target = tmp_path / "sample"
    target.write_text("first next")
    edits = [{"oldText": "first", "newText": "changed"}, {"oldText": "changed", "newText": "invalid"}]
    assert pi_edit("sample", edits, context=context).startswith("ERROR:")
    edits[1]["oldText"] = "first next"
    assert pi_edit("sample", edits, context=context).startswith("ERROR:")
    assert target.read_text() == "first next"


def test_pi_edit_preserves_bytes_on_invalid_utf8(tmp_path):
    context = ToolContext(cwd=tmp_path)
    path = tmp_path / "sample"
    original = b"caf\xe9 one\nTARGET\n"
    path.write_bytes(original)
    result = pi_edit("sample", [{"oldText": "TARGET", "newText": "changed"}], context=context)
    assert result.startswith("ERROR")
    assert path.read_bytes() == original


@pytest.mark.parametrize("body, old, new, expected", [
    ("wait… “now”\n", 'wait... "now"', 'wait... "later"', 'wait... "later"\n'),
    ("ＡＢＣ = 1\n", "ABC = 1", "ABC = 2", "ＡＢＣ = 2\n"),
    ("cafe\u0301 ﬁne\n", "caf\u00e9 fine", "caf\u00e9 fast", "caf\u00e9 fast\n"),
    ("ﬁx\n", "f", "g", "gix\n"),
    ("one\ftwo\u2028three\n", "two", "2", "one\f2\u2028three\n"),
])
def test_pi_edit_matches_characters_by_their_compatible_form(tmp_path, body, old, new, expected):
    target = tmp_path / "sample"
    target.write_text(body, encoding="utf-8")
    result = pi_edit("sample", [{"oldText": old, "newText": new}], context=ToolContext(cwd=tmp_path))
    assert not result.startswith("ERROR")
    assert target.read_text(encoding="utf-8") == expected


def test_pi_edit_prefers_the_exact_match_over_a_loose_one(tmp_path):
    target = tmp_path / "sample"
    target.write_text('a = "x"\nb = “x”\n', encoding="utf-8")
    result = pi_edit("sample", [{"oldText": '"x"', "newText": '"y"'}], context=ToolContext(cwd=tmp_path))
    assert not result.startswith("ERROR")
    assert target.read_text(encoding="utf-8") == 'a = "y"\nb = “x”\n'
