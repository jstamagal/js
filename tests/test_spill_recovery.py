"""The notice of a spilled tool result leads to the rest of it: a `read` with
the offset it names, or, for a text of one line, the command it names."""
from __future__ import annotations

import json
import re
import subprocess
from itertools import takewhile

import pytest
from turn_driver import config, run

from js.toolkit.core import Tool, ToolContext
from js.toolkit.registry import ToolRegistry, build_default_registry

_INLINE_CAP = 4_000


def _spilled(tmp_path, monkeypatch, payload: str) -> tuple[str, str, str]:
    """The file a tool result of ``payload`` is spilled to, the start of it
    the model gets, and all the model gets."""
    emit = ToolRegistry(tools=(Tool("emit", "emit", lambda: payload, {}),), aliases={"emit": "emit"})
    got = run(tmp_path, monkeypatch, emit, [[("c", "emit", "{}")]],
              cfg=config(tmp_path, max_tool_result_inline_bytes=_INLINE_CAP)).results()["c"]
    shown = "".join(want for want, _ in takewhile(lambda pair: pair[0] == pair[1], zip(payload, got)))
    return re.search(r"/\S+/result-\w+\.txt", got).group(), shown, got


def test_a_spilled_text_is_read_on_at_the_line_its_notice_names(tmp_path, monkeypatch):
    payload = "".join(f"record {n:05d} {'é' * 30}\n" for n in range(400))
    path, shown, notice = _spilled(tmp_path, monkeypatch, payload)
    offset = re.search(r"offset=(\d+)", notice)[1]
    whole_lines = shown[:shown.rfind("\n") + 1]

    rest = run(tmp_path, monkeypatch, build_default_registry().select(["read:eager"]),
               [[("c", "read", json.dumps({"path": path, "offset": int(offset)}))]],
               cfg=config(tmp_path), context=ToolContext(cwd=tmp_path)).results()["c"]

    assert shown and whole_lines + rest == payload


@pytest.mark.parametrize("character", ["x", "漢"])
def test_a_spilled_line_is_read_on_with_the_command_its_notice_names(tmp_path, monkeypatch, character):
    payload = json.dumps({"text": character * 20_000}, ensure_ascii=False)
    path, shown, notice = _spilled(tmp_path, monkeypatch, payload)
    command = re.search(rf"tail -c \+\d+ {re.escape(path)}", notice).group()

    rest = subprocess.run(["sh", "-c", command], capture_output=True, check=True, timeout=60).stdout.decode()

    assert shown and shown + rest == payload
