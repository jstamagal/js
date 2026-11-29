"""Undo snapshots: the state of each path before a tool changed it, newest
last, kept in memory and, for a saved chat, in the chat's directory so js
restarted on the chat can still undo.

On disk a snapshot of a file is a plain copy of it, at
`undo/<the file's path>/<HH.MM.SS><ext>` in the chat (`paths.undo_copy_path`);
one of a directory is a copy of the tree, named without an extension. The
chat's `undo.jsonl` (`paths.UNDO_INDEX`) holds the order and what no copy
says: one `{"op": "copy"}` line per snapshot, in the order taken, with its
`id`, the absolute `path`, the `kind` (file, directory, missing, symlink,
unavailable), the `copy` relative to the chat when there is one, and the
file's `mode`, a directory's `modes`, a symlink's `target`, the
`read_coverage` of a file, the `reason` a snapshot is unavailable; and one
`{"op": "drop", "id"}` line when a snapshot is undone or discarded, its
copy removed. Nothing is pruned. Every process on the chat takes ids and
writes the index holding `undo.jsonl` exclusive, and a copy is published by
an exclusive create, so no copy ever replaces another.
"""

from __future__ import annotations

import fcntl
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
from .reads import Coverage

Snapshot = bytes | None | dict[str, Any]


class _LocalEntry:
    """Identity of a snapshot held only in memory."""


UndoEntry = str | _LocalEntry

_NAME_TRIES = 1000


def session_directory(session_file: Path) -> Path | None:
    """The chat directory whose undo store serves ``session_file``; None for
    a session that is not saved."""
    session = Path(session_file).expanduser()
    if session == Path(os.devnull) or session.resolve(strict=False) == Path(os.devnull).resolve(strict=False):
        return None
    return session.resolve(strict=False).parent


def _snapshot_mode(mode: Any) -> int:
    if type(mode) is not int or not 0 <= mode <= 0o7777:
        raise ValueError("invalid snapshot mode")
    return mode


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


def _publish_file(candidate: Path, data: bytes) -> bool:
    """``data`` at ``candidate`` by an exclusive create, fsynced; False when
    something is already there."""
    candidate.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return False
    try:
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view):]
        os.fsync(fd)
    finally:
        os.close(fd)
    return True


def _publish_tree(candidate: Path, snapshot: dict[str, Any]) -> bool:
    """The tree ``snapshot`` holds at ``candidate``, made by an exclusive
    create of the directory; False when something is already there."""
    candidate.parent.mkdir(parents=True, exist_ok=True)
    try:
        candidate.mkdir()
    except FileExistsError:
        return False
    try:
        _write_tree(candidate, snapshot)
    except BaseException:
        _remove_copy(candidate)
        raise
    return True


class UndoStore:
    """The undo entries of one ToolContext, by path."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._stacks: dict[Path, list[Snapshot]] = {}
        # The persisted id or in-memory identity of each entry in _stacks.
        self._ids: dict[Path, list[UndoEntry]] = {}
        # Each persisted entry's copy, None when it has none.
        self._copies: dict[str, Path | None] = {}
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

    @contextmanager
    def _indexed(self):
        """The index open to append, held exclusive: ids are taken and lines
        written by one process at a time."""
        assert self.directory is not None
        self.directory.mkdir(parents=True, exist_ok=True)
        fd = os.open(self._index, os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield fd
        finally:
            os.close(fd)

    @staticmethod
    def _write_line(fd: int, line: dict[str, Any]) -> None:
        os.write(fd, json.dumps(line, ensure_ascii=False, separators=(",", ":")).encode("utf-8", "surrogateescape")
                 + b"\n")
        os.fsync(fd)

    def _lines(self) -> list[dict[str, Any]]:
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
            pass
        return lines

    def _next_id(self) -> str:
        """One more than every id the index has, read under `_indexed`."""
        taken = [int(line["id"]) for line in self._lines() if line["id"].isdigit()]
        return str(max(taken, default=0) + 1)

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
        live: dict[str, dict[str, Any]] = {}
        for line in self._lines():
            if line.get("op") == "copy":
                live[line["id"]] = line
            elif line.get("op") == "drop":
                live.pop(line["id"], None)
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
            except (OSError, ValueError, TypeError) as exc:
                snapshot = {"kind": "corrupt", "reason": f"{type(exc).__name__}: {exc}"}
            self._stacks.setdefault(target, []).append(snapshot)
            self._ids.setdefault(target, []).append(entry_id)
            self._copies[entry_id] = copy

    def _published_copy(self, path: Path, snapshot: Snapshot, taken: datetime) -> Path:
        """The snapshot's copy, published under the first free name."""
        assert self.directory is not None
        directory = isinstance(snapshot, dict) and snapshot.get("kind") == "directory"
        for number in range(1, _NAME_TRIES + 1):
            candidate = paths.undo_copy_path(self.directory, path, taken, number, directory=directory)
            if directory:
                made = _publish_tree(candidate, snapshot)
            else:
                made = _publish_file(candidate, snapshot if isinstance(snapshot, bytes) else snapshot["data"])
            if made:
                return candidate
        raise FileExistsError(str(candidate))

    def _persist(self, path: Path, snapshot: Snapshot) -> str | None:
        if self.directory is None:
            return None
        taken = datetime.now()
        copy: Path | None = None
        try:
            with self._indexed() as index:
                line: dict[str, Any] = {"op": "copy", "id": self._next_id(), "path": str(path),
                                        "ts": taken.timestamp()}
                if snapshot is None:
                    line["kind"] = "missing"
                elif isinstance(snapshot, bytes) or snapshot.get("kind") == "file":
                    copy = self._published_copy(path, snapshot, taken)
                    line.update(kind="file", copy=copy.relative_to(self.directory).as_posix())
                    if isinstance(snapshot, dict):
                        line.update(mode=snapshot.get("mode"), read_coverage=snapshot.get("read_coverage"))
                elif snapshot.get("kind") == "directory":
                    try:
                        copy = self._published_copy(path, snapshot, taken)
                    except ValueError as exc:
                        # Refused before anything was written.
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
                self._write_line(index, line)
        except OSError as exc:
            if copy is not None:
                _remove_copy(copy)
            self._notice(f'could not persist undo snapshot for {path}: {exc}')
            return None
        self._copies[line["id"]] = copy
        return line["id"]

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

    def _drop(self, entry_id: str, *, require_record: bool = False) -> None:
        """Record that a persisted entry is gone, then remove its copy."""
        try:
            with self._indexed() as index:
                self._write_line(index, {"op": "drop", "id": entry_id})
        except OSError:
            if require_record:
                raise
            return
        copy = self._copies.pop(entry_id, None)
        if copy is not None:
            try:
                _remove_copy(copy)
                self._cleanup_dirs(copy)
            except OSError:
                pass

    def record(self, path: Path, snapshot: Snapshot) -> UndoEntry:
        """Keep a snapshot and return the entry so its caller can discard it."""
        with self._lock:
            entry_id = self._persist(path, snapshot)
            entry = _LocalEntry() if entry_id is None else entry_id
            self._stacks.setdefault(path, []).append(snapshot)
            self._ids.setdefault(path, []).append(entry)
            return entry

    def _pop(self, path: Path) -> tuple[bool, Snapshot]:
        with self._lock:
            stack = self._stacks.get(path) or []
            if not stack:
                return False, None
            snapshot = stack.pop()
            ids = self._ids.get(path) or []
            entry_id = ids.pop() if ids else None
            if isinstance(entry_id, str) and self.directory is not None:
                self._drop(entry_id)
            return True, snapshot

    def discard(self, path: Path, entry: UndoEntry | None = None) -> None:
        """Drop a specific entry, or the latest entry when no entry is given."""
        if entry is None:
            self._pop(path)
            return
        with self._lock:
            ids = self._ids.get(path)
            if ids is None or entry not in ids:
                return
            if isinstance(entry, str):
                self._drop(entry, require_record=True)
            index = ids.index(entry)
            ids.pop(index)
            self._stacks[path].pop(index)

    @contextmanager
    def restoring(self, path: Path):
        """Consume the latest entry only on normal exit, once the restore made
        under it is durable; retain it on restore errors."""
        with self._lock:
            stack = self._stacks.get(path) or []
            found = bool(stack)
            yield found, stack[-1] if found else None
            if found:
                self._pop(path)

    def record_file(self, path: Path, data: bytes, mode: int, coverage: Coverage) -> UndoEntry:
        """Record the bytes and permissions observed by the caller."""
        return self.record(path, {
            "kind": "file", "data": data, "mode": mode,
            "read_coverage": {"hash": coverage.content_hash, "ranges": coverage.ranges, "whole": coverage.whole},
        })

    def capture(self, path: Path, coverage: Coverage) -> UndoEntry:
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
                    return self.record_file(path, path.read_bytes(), stat.S_IMODE(path.stat().st_mode), coverage)
        except OSError as exc:
            reason = f'could not capture undo snapshot for {path}: {exc}'
            content = {"kind": "unavailable", "reason": reason}
            self._notice(reason)
        return self.record(path, content)
