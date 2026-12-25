"""A missing path fs_search is given comes back with directions to what exists."""
from __future__ import annotations

from js.toolkit import file_search
from js.toolkit.core import ToolContext


def test_a_missing_path_suggests_the_existing_path_with_the_same_tail(tmp_path):
    real = tmp_path / "to_spec" / "out" / "moonpie" / "README.md"
    real.parent.mkdir(parents=True)
    real.write_text("# moonpie\n", encoding="utf-8")
    context = ToolContext(cwd=tmp_path)

    search_miss = file_search.fs_search("moonpie", path=str(tmp_path / "out" / "moonpie"), context=context)

    assert search_miss.startswith("ERROR")
    assert str(real.parent) in search_miss


def test_a_missing_path_search_skips_vendored_trees(tmp_path):
    vendored = tmp_path / "node_modules" / "pkg" / "index.js"
    vendored.parent.mkdir(parents=True)
    vendored.write_text("", encoding="utf-8")
    context = ToolContext(cwd=tmp_path)

    result = file_search.fs_search("x", path=str(tmp_path / "src" / "pkg" / "index.js"), context=context)

    assert result.startswith("ERROR")
    assert str(vendored) not in result
