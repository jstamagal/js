"""remove deletes a file or a whole directory outright."""
from __future__ import annotations

from js.toolkit import ToolContext, call_tool
from js.toolkit.registry import build_default_registry


def _remove(path, context) -> str:
    return call_tool(build_default_registry().resolve("remove"), {"path": str(path)}, context)


def test_remove_takes_only_a_path():
    tool = build_default_registry().resolve("remove")
    assert set(tool.params) == {"path"}
    assert tool.required == ("path",)


def test_remove_deletes_a_file(tmp_path):
    target = tmp_path / "notes.txt"
    target.write_bytes(b"gone\n")

    assert _remove(target, ToolContext(cwd=tmp_path)) == f"removed {target}"
    assert not target.exists()


def test_remove_deletes_a_directory_tree(tmp_path):
    tree = tmp_path / "tree"
    (tree / "nested").mkdir(parents=True)
    (tree / "nested" / "child.txt").write_bytes(b"child\n")

    assert _remove(tree, ToolContext(cwd=tmp_path)) == f"removed {tree}"
    assert not tree.exists()


def test_remove_says_a_missing_path_is_missing(tmp_path):
    assert _remove(tmp_path / "none", ToolContext(cwd=tmp_path)).startswith("ERROR: no such path")
