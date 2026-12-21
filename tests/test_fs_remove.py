"""remove deletes the path outright, and undo restores it from the snapshot
remove took first, unless the path was over UNDO_SNAPSHOT_BYTES_MAX."""
from __future__ import annotations

import pytest

from js.toolkit import ToolContext, call_tool, fs
from js.toolkit.registry import build_default_registry


def _context(root, *, persistent: bool) -> ToolContext:
    context = ToolContext(cwd=root)
    if persistent:
        context.configure_snapshot_store(root / "sessions" / "remove" / "session.jsonl")
    return context


def _remove_tool():
    return build_default_registry().resolve("remove")


def test_remove_takes_only_a_path():
    tool = _remove_tool()
    assert set(tool.params) == {"path"}
    assert tool.required == ("path",)


@pytest.mark.parametrize("restart", [False, True])
def test_remove_deletes_file_and_undo_restores(tmp_path, restart):
    work = tmp_path / "work"
    work.mkdir()
    target = work / "notes.txt"
    target.write_bytes(b"keep me\n")
    context = _context(tmp_path, persistent=True)

    result = call_tool(_remove_tool(), {"path": str(target)}, context)

    assert result == f"removed {target}"
    assert not target.exists()
    if restart:
        context = _context(tmp_path, persistent=True)
    restored = fs.undo(str(target), context=context)
    assert not restored.startswith("ERROR"), restored
    assert target.read_bytes() == b"keep me\n"


def test_remove_deletes_directory_tree_and_undo_restores(tmp_path):
    tree = tmp_path / "tree"
    (tree / "nested").mkdir(parents=True)
    (tree / "nested" / "child.txt").write_bytes(b"child\n")
    context = _context(tmp_path, persistent=False)

    result = fs.remove(str(tree), context=context)

    assert result == f"removed {tree}"
    assert not tree.exists()
    assert fs.undo(str(tree), context=context) == f"restored directory {tree}"
    assert (tree / "nested" / "child.txt").read_bytes() == b"child\n"


def test_remove_over_the_undo_snapshot_cap_deletes_and_keeps_no_snapshot(tmp_path, monkeypatch):
    tree = tmp_path / "build"
    tree.mkdir()
    (tree / "lib.so").write_bytes(b"\0" * 4096)
    context = ToolContext(cwd=tmp_path)
    context.undo_snapshot_bytes_max = 1024
    snapshots = []
    monkeypatch.setattr(context, "snapshot", lambda path: snapshots.append(path))

    result = fs.remove(str(tree), context=context)

    assert result == f"removed {tree} (over UNDO_SNAPSHOT_BYTES_MAX, so undo cannot restore it)"
    assert not tree.exists()
    assert snapshots == []
    assert "unusable snapshot" in fs.undo(str(tree), context=context)
    assert not tree.exists()

