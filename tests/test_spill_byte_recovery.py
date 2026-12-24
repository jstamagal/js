"""A spilled tool result is recoverable through the read call its notice names,
including a single-line payload, by byte range."""
from __future__ import annotations

import json
import re
from itertools import takewhile
from pathlib import Path

import pytest
from turn_driver import config, registry, run

from js import result_caps
from js.tool_result_messages import provider_text
from js.toolkit import fs, fs_tools, patch
from js.toolkit.core import Tool, ToolContext

# The parts of the notices a next read is made from: the file, and JSON arguments.
_SPILL_FILE = re.compile(r"/\S+/result-\w+\.txt")
_RANGE = re.compile(r'\{"start_(?:byte|line)": \d+\}')
_CONTINUE = re.compile(r'\{"file_path": .*\}')


@pytest.fixture
def context(tmp_path, monkeypatch):
    ctx = ToolContext(cwd=tmp_path, max_tool_result_inline_bytes=4_000)
    real_spill = result_caps.spill_oversized_result
    monkeypatch.setattr(
        result_caps,
        "spill_oversized_result",
        lambda text, cap, **kwargs: real_spill(text, cap, **{**kwargs, "spill_dir": tmp_path / "spill"}),
    )
    return ctx


@pytest.fixture
def in_turn(context, tmp_path, monkeypatch):
    """The result the model gets for one call of ``tool`` with ``args``, in a
    turn under the context's inline limit."""
    cfg = config(tmp_path, max_tool_result_inline_bytes=context.max_tool_result_inline_bytes,
                 max_tool_result_bytes=0)

    def call(tool: Tool, args: dict) -> str:
        turn = run(tmp_path, monkeypatch, registry(tool), [[("c", tool.name, json.dumps(args))]],
                   cfg=cfg, context=context)
        return turn.results()["c"]

    return call


@pytest.fixture
def model_read(in_turn):
    """The result of the model's read call with ``args``."""
    read = next(tool for tool in fs_tools.tools() if tool.name == "read")
    return lambda args: in_turn(read, args)


def test_a_byte_range_has_a_structured_view_of_the_actual_utf8_window(context):
    from js.toolkit.core import call_scope, call_view

    path = context.cwd / "utf8.txt"
    path.write_text("aé\nbeta\n", encoding="utf-8")
    with call_scope("byte-read"):
        result = fs.fs_read(file_path=str(path), start_byte=2, end_byte=6, context=context)
        shown = call_view()

    assert result.startswith("é\nbe\n")
    assert shown == {"path": str(path), "start_byte": 1, "end_byte": 6,
                     "total_bytes": 9, "text": "é\nbe"}


def _spill(in_turn, payload: str) -> tuple[str, str, list[dict]]:
    """The spill file, the preview and the recovery ranges the model gets for
    a tool result of ``payload``."""
    spilled = in_turn(Tool("emit", "emit", lambda: payload, {}), {})
    pointer = _SPILL_FILE.search(spilled)
    assert pointer is not None, spilled
    preview = "".join(want for want, _ in takewhile(lambda pair: pair[0] == pair[1], zip(payload, spilled)))
    ranges = [json.loads(found) for found in _RANGE.findall(spilled)]
    return pointer.group(), preview, ranges


def _read_bytes_to_end(model_read, path: str, first_range: dict) -> str:
    collected: list[str] = []
    args = {"file_path": path, "range": first_range}
    for _ in range(1_000):
        page = model_read(args)
        assert not page.startswith("ERROR"), page
        assert list(Path(path).parent.iterdir()) == [Path(path)], "a page of a spill spilled again"
        body, _, footer = page.rpartition("\n")
        collected.append(body)
        more = _CONTINUE.search(footer)
        if more is None:
            return "".join(collected)
        args = json.loads(more.group())
    raise AssertionError("byte pages never reached the end of the file")


def test_single_line_payload_is_recovered_whole_by_the_named_byte_range(context, in_turn, model_read):
    instructions = "\n# Driving a pane — é ü 漢字\n\nstep one, step two\n" * 600
    payload = json.dumps({"id": "skill:tuios", "instructions": instructions}, ensure_ascii=False)
    assert "\n" not in payload and len(payload.encode("utf-8")) > 5 * context.max_tool_result_inline_bytes

    path, preview, ranges = _spill(in_turn, payload)

    assert ranges == [{"start_byte": len(preview.encode("utf-8"))}]
    assert preview + _read_bytes_to_end(model_read, path, ranges[0]) == payload


def test_multiline_payload_names_both_byte_and_line_recovery(in_turn, model_read):
    payload = "".join(f"record {n:05d} " + "x" * 60 + "\n" for n in range(400))

    path, preview, ranges = _spill(in_turn, payload)

    by_byte = next(r for r in ranges if "start_byte" in r)
    by_line = next(r for r in ranges if "start_line" in r)
    assert preview + _read_bytes_to_end(model_read, path, by_byte) == payload
    page = model_read({"file_path": path, "range": by_line, "show_line_numbers": False})
    resumed_at = payload.splitlines()[by_line["start_line"] - 1]
    assert page.startswith(resumed_at)
    assert preview.splitlines()[-1] in resumed_at


def test_byte_range_reads_whole_utf8_characters(tmp_path):
    target = tmp_path / "accents.txt"
    target.write_text("é" * 100, encoding="utf-8")
    context = ToolContext(cwd=tmp_path)

    page = fs.fs_read(file_path=str(target), range={"start_byte": 1, "end_byte": 51}, context=context)

    body = page.rpartition("\n")[0]
    assert body and set(body) == {"é"}


def test_byte_range_reads_past_the_file_size_cap(tmp_path):
    target = tmp_path / "huge.log"
    target.write_bytes(b"a" * 4_000 + b"TAIL-MARKER")
    context = ToolContext(cwd=tmp_path, max_file_bytes=1_000)

    page = fs.fs_read(file_path=str(target), range={"start_byte": 4_000}, context=context)

    assert page.startswith("TAIL-MARKER")


def test_lines_a_byte_range_shows_whole_count_as_read(tmp_path):
    target = tmp_path / "f.txt"
    target.write_text("aaa\nbbb\nccc\n", encoding="utf-8")
    context = ToolContext(cwd=tmp_path, file_require_read=True)

    fs.fs_read(file_path=str(target), range={"start_byte": 4, "end_byte": 8}, context=context)
    unseen = patch.patch(file_path=str(target), old_string="ccc", new_string="CCC", context=context)
    seen = patch.patch(file_path=str(target), old_string="bbb", new_string="BBB", context=context)

    assert unseen.startswith("ERROR")
    assert not seen.startswith("ERROR"), seen
    assert target.read_text(encoding="utf-8") == "aaa\nBBB\nccc\n"


def test_line_and_byte_range_together_read_the_lines_and_say_so(tmp_path):
    target = tmp_path / "f.txt"
    target.write_text("aaa\nbbb\n", encoding="utf-8")
    context = ToolContext(cwd=tmp_path)

    result = fs.fs_read(file_path=str(target), range={"start_line": 2, "start_byte": 0},
                        show_line_numbers=False, context=context)

    line, note = result.split("\n", 1)
    assert line == "bbb"
    assert "start_byte" in note and "aaa" not in note


@pytest.mark.parametrize("bad", [{"start_byte": -5}, {"start_byte": True}, {"end_byte": "x"}, {"start_byte": 0, "end_byte": -1}])
def test_an_invalid_byte_offset_is_refused_not_read_as_the_whole_file(tmp_path, bad):
    target = tmp_path / "f.txt"
    target.write_text("abc\ndef\n", encoding="utf-8")
    context = ToolContext(cwd=tmp_path)

    result = fs.fs_read(file_path=str(target), range=bad, context=context)

    assert result.startswith("ERROR")
    assert target not in context.reads.paths()


def test_mixed_pi_surface_can_follow_a_spilled_result(tmp_path):
    from js.toolkit.registry import build_default_registry
    from js.toolkit.results import spill_oversized_result

    registry = build_default_registry().select(["pi_read:eager"], tool_aliases={"pi_read": "read"})
    content = "\n".join(str(i) for i in range(1000))
    preview = spill_oversized_result(content, 1024, spill_dir=tmp_path, registry=registry)
    offset = int(re.search(r"offset=(\d+)", preview)[1])
    saved, = tmp_path.glob("result-*.txt")
    result = registry.resolve("read").handler(str(saved), offset=offset, context=ToolContext(cwd=tmp_path))
    assert provider_text(result).splitlines() == content.splitlines()[offset - 1:]
