"""Notebooks: `read` shows an .ipynb as cells, with ids and summarised
outputs; a ranged read gives the raw JSON, and the cells after its last line."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from js.toolkit import ToolContext, call_tool
from js.toolkit.registry import build_default_registry

PNG_PAYLOAD = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk" * 40


def tool(name: str, context: ToolContext, **args) -> str:
    return call_tool(build_default_registry().resolve(name), args, context)


def modern_notebook() -> dict:
    return {
        "cells": [
            {"cell_type": "code", "execution_count": 3, "id": "a1", "metadata": {},
             "outputs": [
                 {"name": "stdout", "output_type": "stream", "text": [f"line {n}\n" for n in range(1, 31)]},
                 {"data": {"image/png": PNG_PAYLOAD, "text/plain": ["<Figure size 640x480>"]},
                  "execution_count": 3, "metadata": {}, "output_type": "execute_result"},
             ],
             "source": ["import math\n", "print(math.pi)"]},
            {"cell_type": "markdown", "id": "b2", "metadata": {}, "source": ["# Title\n", "prose"]},
            {"cell_type": "code", "execution_count": 4, "id": "c3", "metadata": {},
             "outputs": [{"ename": "NameError", "evalue": "name 'nope' is not defined",
                          "output_type": "error", "traceback": ["\x1b[0;31mTraceback\x1b[0m"]}],
             "source": ["nope"]},
        ],
        "metadata": {"kernelspec": {"display_name": "Python 3", "language": "python", "name": "python3"},
                     "language_info": {"name": "python"}},
        "nbformat": 4,
        "nbformat_minor": 5,
    }


def old_notebook() -> dict:
    notebook = modern_notebook()
    notebook["nbformat_minor"] = 2
    for cell in notebook["cells"]:
        del cell["id"]
    return notebook


def write_notebook(path: Path, notebook: dict) -> None:
    path.write_text(json.dumps(notebook, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")


@pytest.fixture
def nb(tmp_path):
    path = tmp_path / "analysis.ipynb"
    write_notebook(path, modern_notebook())
    return path, ToolContext(cwd=tmp_path)


def names_cell(view: str, cell_id: str) -> bool:
    return re.search(rf"(?<![\w-]){re.escape(cell_id)}(?![\w-])", view) is not None


def test_synthetic_id_does_not_shadow_explicit_id(nb):
    from js.toolkit.notebook import cell_ids

    path, context = nb
    notebook = modern_notebook()
    notebook["cells"] = notebook["cells"][:2]
    notebook["cells"][0]["id"] = "cell-1"
    del notebook["cells"][1]["id"]
    write_notebook(path, notebook)
    ids = cell_ids(notebook["cells"])
    assert len(set(ids)) == 2
    view = tool("read", context, path=str(path))
    assert all(names_cell(view, cell_id) for cell_id in ids)


def test_bom_notebook_reads_as_cells(nb):
    path, context = nb
    path.write_bytes(b"\xef\xbb\xbf" + path.read_bytes())
    original = path.read_bytes()
    view = tool("read", context, path=str(path))
    assert names_cell(view, "a1")
    assert '"cell_type"' not in view
    assert path.read_bytes() == original


def test_read_shows_cells_with_ids_and_summarised_outputs(nb):
    path, context = nb
    context.notebook_output_lines = 10

    view = tool("read", context, path=str(path))

    for cell_id in ("a1", "b2", "c3"):
        assert names_cell(view, cell_id)
    assert "print(math.pi)" in view
    assert "# Title" in view
    assert "line 1" in view
    assert "line 30" not in view
    assert "image/png" in view
    assert PNG_PAYLOAD[:40] not in view
    assert "<Figure size 640x480>" in view
    assert "NameError" in view
    assert "\x1b" not in view
    assert '"cell_type"' not in view


def test_notebook_output_lines_setting_bounds_each_output(nb):
    path, context = nb
    context.notebook_output_lines = 30

    view = tool("read", context, path=str(path))

    assert "line 30" in view


def test_ranged_read_returns_the_raw_json(nb):
    path, context = nb

    raw = tool("read", context, path=str(path), offset=1, limit=5)

    assert '"cells"' in raw


@pytest.mark.parametrize("most", [20_000, 3_000])
@pytest.mark.parametrize("indent", [None, 1], ids=["on one line", "indented"])
def test_the_offsets_a_long_notebook_names_show_every_cell(tmp_path, indent, most):
    cells = [{"cell_type": "markdown", "metadata": {}, "source": [f"text {n}\n", "word " * 100]} for n in range(300)]
    cells[7]["source"] = f"![](data:image/png;base64,{PNG_PAYLOAD * 40})"
    cells[8]["source"] = "a NUL \0 and half a pair \ud83d"
    cells[9]["source"] = "漢" * 1800 + "end"
    (tmp_path / "long.ipynb").write_text(json.dumps({"cells": cells, "metadata": {}, "nbformat": 4}, indent=indent))
    context = ToolContext(cwd=tmp_path, max_tool_result_inline_bytes=most)
    shown, at = "", {}
    while at is not None:
        page = tool("read", context, path="long.ipynb", **at)
        more = re.search(r"\n\n\[[^\n]*offset=(\d+) to continue\.\]$", page)
        shown += page[:more.start()] + "\n" if more else page
        at = {"offset": int(more[1])} if more else None
    assert re.findall(r"^\[cell (\d+) ", shown, re.MULTILINE) == [str(n) for n in range(300)]
    assert [n for n in range(300) if f"\ntext {n}\n" not in shown] == [7, 8, 9]
    assert all(cells[n]["source"] in shown.replace(" [...]\n", "") for n in (7, 9))


def test_a_file_that_is_not_a_notebook_reads_as_text(tmp_path):
    path = tmp_path / "broken.ipynb"
    path.write_text("not json at all\n")

    result = tool("read", ToolContext(cwd=tmp_path), path=str(path))

    assert "not json at all" in result


def test_notebook_without_ids_names_every_cell(tmp_path):
    from js.toolkit.notebook import cell_ids

    path = tmp_path / "old.ipynb"
    write_notebook(path, old_notebook())
    context = ToolContext(cwd=tmp_path)

    view = tool("read", context, path=str(path))

    ids = cell_ids(old_notebook()["cells"])
    assert len(set(ids)) == 3
    assert all(names_cell(view, cell_id) for cell_id in ids)
