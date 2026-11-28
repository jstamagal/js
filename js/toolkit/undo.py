"""Undo snapshots: the state of each path before a tool changed it, newest
last, kept in memory and, for a saved chat, in a bounded store in the chat's
directory so js restarted on the chat can still undo.

On disk a snapshot of a file is a plain copy of it, at
`undo/<the file's path>/<HH.MM.SS><ext>` in the chat (`paths.undo_copy_path`);
one of a directory is a copy of the tree, named without an extension. The
chat's `undo.jsonl` (`paths.UNDO_INDEX`) holds the order and what no copy
says: one `{"op": "copy"}` line per snapshot, in the order taken, with its
`id`, the absolute `path`, the `kind` (file, directory, missing, symlink,
unavailable), the `copy` relative to the chat when there is one, and the
file's `mode`, a directory's `modes`, a symlink's `target`, the
`read_coverage` of a file, the `reason` a snapshot is unavailable; and one
`{"op": "drop", "id"}` line when a snapshot is undone, discarded or pruned,
its copy removed. The copies of one chat are capped at
`_SNAPSHOT_MAX_ENTRIES` and `_SNAPSHOT_MAX_DISK_BYTES`, oldest pruned first.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import threading
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from .. import paths
from .reads import Coverage, atomic_write

Snapshot = bytes | None | dict[str, Any]

_SNAPSHOT_MAX_ENTRIES = 100
_SNAPSHOT_MAX_DISK_BYTES = 64 * 1024 * 1024
_NAME_TRIES = 1000


def session_directory(session_file: Path) -> Path | None:
    """The chat directory whose undo store serves ``session_file``; None for
    a session that is not saved."""
    session = Path(session_file).expanduser()
    if session == Path(os.devnull) or session.resolve(strict=False) == Path(os.devnull).resolve(strict=False):
        return None
    return session.resolve(strict=False).parent


def _snapshot_raw_size(snapshot: Snapshot) -> int:
    if snapshot is None:
        return 0
    if isinstance(snapshot, bytes):
        return len(snapshot)
    if snapshot.get("kind") == "directory":
        return sum(
            len(str(rel).encode("utf-8", "surrogateescape")) + _snapshot_raw_size(data)
            for rel, data in snapshot.get("entries", {}).items()
        )
    if snapshot.get("kind") == "file":
        return len(snapshot["data"])
    return len(str(snapshot.get("target", "")).encode("utf-8", "surrogateescape"))


def _snapshot_mode(mode: Any) -> int:
    if type(mode) is not int or not 0 <= mode <= 0o7777:
        raise ValueError("invalid snapshot mode")
    return mode


def _tree_size(path: Path) -> int:
    if path.is_symlink() or path.is_file():
        return path.lstat().st_size
    return sum(child.lstat().st_size for child in path.rglob("*") if child.is_file() or child.is_symlink())


def _remove_copy(copy: Path) -> None:
    if copy.is_dir() and not copy.is_symlink():
        shutil.rmtree(copy, ignore_errors=True)
    else:
        copy.unlink(missing_ok=True)


def _write_tree(target: Path, snapshot: dict[str, Any]) -> None:
    """A directory snapshot's entries as a tree at ``target``. A snapshot
    whose entries are not safe relative paths, or that puts an entry under a
    file or symlink entry, is a ValueError, and nothing is written."""
    entries = snapshot.get("entries", {})
    for rel in entries:
        rel_path = Path(rel) if isinstance(rel, str) else Path("..")
        if not rel_path.parts or rel_path.is_absolute() or ".." in rel_path.parts \
                or rel_path.as_posix() != rel.rstrip("/"):
            raise ValueError("unsafe directory snapshot path")
        if any(entries.get(parent.as_posix()) is not None for parent in rel_path.parents):
            raise ValueError("directory entry has a non-directory ancestor")
    target.mkdir(parents=True)
    for rel, data in sorted(entries.items()):
        entry = target / rel.rstrip("/")
        if rel.endswith("/"):
            entry.mkdir(parents=True, exist_ok=True)
        elif isinstance(data, dict):
            entry.parent.mkdir(parents=True, exist_ok=True)
            os.symlink(str(data.get("target", "")), entry)
        else:
            entry.parent.mkdir(parents=True, exist_ok=True)
            entry.write_bytes(data or b"")


def _read_tree(copy: Path, modes: Any) -> dict[str, Any]:
    """The directory snapshot the tree at ``copy`` holds."""
    entries: dict[str, Any] = {}
    for child in sorted(copy.rglob("*")):
        rel = child.relative_to(copy).as_posix()
        if child.is_symlink():
            entries[rel] = {"kind": "symlink", "target": os.readlink(child)}
        elif child.is_dir():
            entries[rel + "/"] = None
        elif child.is_file():
            entries[rel] = child.read_bytes()
    result: dict[str, Any] = {"kind": "directory", "entries": entries}
    if isinstance(modes, dict):
        for rel, mode in modes.items():
            if rel != "." and rel not in entries:
                raise ValueError("mode does not name a file or directory")
            _snapshot_mode(mode)
        result["modes"] = modes
    return result


class UndoStore:
    """The undo entries of one ToolContext, by path."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._stacks: dict[Path, list[Snapshot]] = {}
        # The index id behind each entry of _stacks; None for an entry kept
        # only in memory.
        self._ids: dict[Path, list[str | None]] = {}
        # Each persisted entry's copy (None when it has none) and bytes on disk.
        self._copies: dict[str, tuple[Path | None, int]] = {}
        # Persisted entry ids, oldest first.
        self._order: list[str] = []
        self._next_id = 1
        # The chat whose `undo/` the entries persist in; None keeps them in memory only.
        self.directory: Path | None = None
        # Notices for the call running in each thread, by thread id.
        self._notices: dict[int, list[str]] = {}

    def attach(self, directory: Path | None) -> None:
        """Drop the entries held and take those persisted in chat
        ``directory``; later entries persist there. None keeps them in memory
        only."""
        with self._lock:
            self._stacks.clear()
            self._ids.clear()
            self._copies.clear()
            self._order.clear()
            self._next_id = 1
            self.directory = directory
            if directory is not None:
                self._load()

    def count(self, path: Path) -> int:
        """How many entries ``path`` has to undo."""
        with self._lock:
            return len(self._stacks.get(path) or [])

    def _notice(self, message: str) -> None:
        ident = threading.get_ident()
        self._notices.setdefault(ident, []).append(message)

    def consume_notices(self) -> list[str]:
        """The notices left for the call running in this thread; it takes them."""
        with self._lock:
            return self._notices.pop(threading.get_ident(), [])

    @property
    def _index(self) -> Path:
        assert self.directory is not None
        return self.directory / paths.UNDO_INDEX

    def _append_index(self, line: dict[str, Any]) -> None:
        data = json.dumps(line, ensure_ascii=False, separators=(",", ":")).encode("utf-8", "surrogateescape") + b"\n"
        fd = os.open(self._index, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, data)
        finally:
            os.close(fd)

    def _decode(self, line: dict[str, Any]) -> Snapshot:
        kind = line.get("kind")
        assert self.directory is not None
        copy = self.directory / line["copy"] if isinstance(line.get("copy"), str) else None
        if kind == "missing":
            return None
        if kind == "symlink":
            if not isinstance(line.get("target"), str):
                raise ValueError("symlink snapshot has no target")
            return {"kind": "symlink", "target": line["target"]}
        if kind == "unavailable":
            return {"kind": "unavailable", "reason": str(line.get("reason") or "snapshot was not persisted")}
        if copy is None:
            raise ValueError(f"{kind} snapshot has no copy")
        if kind == "file":
            data = copy.read_bytes()
            if "mode" in line:
                return {"kind": "file", "data": data, "mode": _snapshot_mode(line["mode"]),
                        "read_coverage": line.get("read_coverage")}
            return data
        if kind == "directory":
            return _read_tree(copy, line.get("modes"))
        raise ValueError(f"unsupported snapshot kind {kind!r}")

    def _load(self) -> None:
        lines: list[dict[str, Any]] = []
        try:
            with open(self._index, "rb") as stream:
                for raw in stream:
                    try:
                        line = json.loads(raw.decode("utf-8", "surrogateescape"))
                    except ValueError:
                        continue
                    if isinstance(line, dict) and isinstance(line.get("id"), str):
                        lines.append(line)
        except OSError:
            return
        live: dict[str, dict[str, Any]] = {}
        for line in lines:
            if line.get("op") == "copy":
                live[line["id"]] = line
            elif line.get("op") == "drop":
                live.pop(line["id"], None)
            if line["id"].isdigit():
                self._next_id = max(self._next_id, int(line["id"]) + 1)
        assert self.directory is not None
        for entry_id, line in live.items():
            try:
                target = Path(line["path"])
                if not target.is_absolute():
                    raise ValueError("snapshot target is not absolute")
            except (KeyError, TypeError, ValueError):
                continue
            copy = self.directory / line["copy"] if isinstance(line.get("copy"), str) else None
            try:
                snapshot = self._decode(line)
                size = _tree_size(copy) if copy is not None else 0
            except (OSError, ValueError, TypeError) as exc:
                snapshot = {"kind": "corrupt", "reason": f"{type(exc).__name__}: {exc}"}
                size = 0
            self._stacks.setdefault(target, []).append(snapshot)
            self._ids.setdefault(target, []).append(entry_id)
            self._copies[entry_id] = (copy, size)
            self._order.append(entry_id)
        self._prune()

    def _copy_path(self, path: Path, snapshot: Snapshot, taken: datetime) -> Path:
        assert self.directory is not None
        directory = isinstance(snapshot, dict) and snapshot.get("kind") == "directory"
        for number in range(1, _NAME_TRIES + 1):
            candidate = paths.undo_copy_path(self.directory, path, taken, number, directory=directory)
            if not candidate.exists() and not candidate.is_symlink():
                return candidate
        raise FileExistsError(str(candidate))

    def _persist(self, path: Path, snapshot: Snapshot) -> str | None:
        if self.directory is None:
            return None
        taken = datetime.now()
        line: dict[str, Any] = {"op": "copy", "id": str(self._next_id), "path": str(path),
                                "ts": taken.timestamp()}
        copy: Path | None = None
        try:
            too_large = _snapshot_raw_size(snapshot) > _SNAPSHOT_MAX_DISK_BYTES
            if too_large:
                reason = f'snapshot exceeds the {_SNAPSHOT_MAX_DISK_BYTES // (1024 * 1024)} MiB session undo cap'
                line.update(kind="unavailable", reason=reason)
                self._notice(f'{reason}; this undo is available only until the process exits')
            elif snapshot is None:
                line["kind"] = "missing"
            elif isinstance(snapshot, bytes) or snapshot.get("kind") == "file":
                data = snapshot if isinstance(snapshot, bytes) else snapshot["data"]
                copy = self._copy_path(path, snapshot, taken)
                atomic_write(copy, data)
                line.update(kind="file", copy=copy.relative_to(self.directory).as_posix())
                if isinstance(snapshot, dict):
                    line.update(mode=snapshot.get("mode"), read_coverage=snapshot.get("read_coverage"))
            elif snapshot.get("kind") == "directory":
                copy = self._copy_path(path, snapshot, taken)
                try:
                    _write_tree(copy, snapshot)
                except ValueError as exc:
                    # Refused before anything was written.
                    copy = None
                    line.update(kind="unavailable", reason=f"{type(exc).__name__}: {exc}")
                else:
                    line.update(kind="directory", copy=copy.relative_to(self.directory).as_posix())
                    if "modes" in snapshot:
                        line["modes"] = snapshot["modes"]
            elif snapshot.get("kind") == "symlink":
                line.update(kind="symlink", target=str(snapshot.get("target", "")))
            elif snapshot.get("kind") == "unavailable":
                line.update(kind="unavailable", reason=str(snapshot["reason"]))
            else:
                raise ValueError("unsupported snapshot kind")
            self.directory.mkdir(parents=True, exist_ok=True)
            self._append_index(line)
        except OSError as exc:
            if copy is not None:
                _remove_copy(copy)
            self._notice(f'could not persist undo snapshot for {path}: {exc}')
            return None
        entry_id = line["id"]
        self._next_id += 1
        self._copies[entry_id] = (copy, _tree_size(copy) if copy is not None else 0)
        self._order.append(entry_id)
        self._prune()
        return entry_id if entry_id in self._copies else None

    def _forget_id(self, victim: str) -> None:
        for ids in self._ids.values():
            for index, entry_id in enumerate(ids):
                if entry_id == victim:
                    ids[index] = None

    def _cleanup_dirs(self, copy: Path) -> None:
        assert self.directory is not None
        top = self.directory / paths.UNDO_DIR
        directory = copy.parent
        while directory != top and directory.is_relative_to(top):
            try:
                directory.rmdir()
            except OSError:
                return
            directory = directory.parent

    def _drop(self, entry_id: str) -> None:
        """Remove a persisted entry's copy and record that it is gone."""
        copy, _size = self._copies.pop(entry_id, (None, 0))
        if entry_id in self._order:
            self._order.remove(entry_id)
        try:
            if copy is not None:
                _remove_copy(copy)
                self._cleanup_dirs(copy)
            self._append_index({"op": "drop", "id": entry_id})
        except OSError:
            pass

    def _prune(self) -> None:
        assert self.directory is not None
        total = sum(size for _copy, size in self._copies.values())
        while self._order and (len(self._order) > _SNAPSHOT_MAX_ENTRIES or total > _SNAPSHOT_MAX_DISK_BYTES):
            victim = self._order[0]
            total -= self._copies.get(victim, (None, 0))[1]
            self._drop(victim)
            self._forget_id(victim)

    def record(self, path: Path, snapshot: Snapshot) -> None:
        """Keep ``snapshot`` as the latest entry of ``path``."""
        with self._lock:
            self._stacks.setdefault(path, []).append(snapshot)
            entry_id = self._persist(path, snapshot)
            self._ids.setdefault(path, []).append(entry_id)

    def _pop(self, path: Path) -> tuple[bool, Snapshot]:
        with self._lock:
            stack = self._stacks.get(path) or []
            if not stack:
                return False, None
            snapshot = stack.pop()
            ids = self._ids.get(path) or []
            entry_id = ids.pop() if ids else None
            if entry_id is not None and self.directory is not None:
                self._drop(entry_id)
            return True, snapshot

    def discard(self, path: Path) -> None:
        """Drop the latest entry for ``path``."""
        self._pop(path)

    @contextmanager
    def restoring(self, path: Path):
        """Consume the latest entry only on normal exit; retain it on restore errors."""
        with self._lock:
            stack = self._stacks.get(path) or []
            found = bool(stack)
            yield found, stack[-1] if found else None
            if found:
                self._pop(path)

    def capture(self, path: Path, coverage: Coverage) -> None:
        """Keep ``path``'s current state as its latest entry; a file's entry
        also keeps ``coverage``, what the model had seen of it."""
        try:
            if path.is_dir():
                entries: dict[str, Any] = {}
                modes = {".": stat.S_IMODE(path.stat().st_mode)}
                for child in sorted(path.rglob("*")):
                    rel = child.relative_to(path).as_posix()
                    if child.is_symlink():
                        entries[rel] = {"kind": "symlink", "target": os.readlink(child)}
                    elif child.is_dir():
                        entries[rel + "/"] = None
                        modes[rel + "/"] = stat.S_IMODE(child.stat().st_mode)
                    elif child.is_file():
                        entries[rel] = child.read_bytes()
                        modes[rel] = stat.S_IMODE(child.stat().st_mode)
                content: Snapshot = {"kind": "directory", "entries": entries, "modes": modes}
            else:
                content = None
                if path.exists():
                    content = {
                        "kind": "file",
                        "data": path.read_bytes(),
                        "mode": stat.S_IMODE(path.stat().st_mode),
                        "read_coverage": {
                            "hash": coverage.content_hash,
                            "ranges": coverage.ranges,
                            "whole": coverage.whole,
                        },
                    }
        except OSError as exc:
            reason = f'could not capture undo snapshot for {path}: {exc}'
            content = {"kind": "unavailable", "reason": reason}
            self._notice(reason)
        self.record(path, content)
