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
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from .. import paths
from .reads import Coverage

Snapshot = bytes | None | dict[str, Any]


@dataclass(eq=False)
class _LocalEntry:
    snapshot: Snapshot
    taken: float
    preceding_id: int | None


UndoEntry = str | _LocalEntry

_NAME_TRIES = 1000


def _after(local: _LocalEntry, saved: dict[str, Any]) -> bool:
    if local.preceding_id is not None:
        return local.preceding_id >= int(saved["id"])
    saved_time = saved.get("ts")
    return not isinstance(saved_time, (float, int)) or local.taken >= saved_time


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
    if not copy.is_dir() or copy.is_symlink():
        raise FileNotFoundError(str(copy))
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
        # Unsaved snapshots, with the last index id seen when taken.
        self._local: dict[Path, list[_LocalEntry]] = {}
        self._index_state: int | OSError | None = None
        # The chat whose `undo/` the entries persist in; None keeps them in memory only.
        self.directory: Path | None = None
        # Notices for the call running in each thread, by thread id.
        self._notices: dict[int, list[str]] = {}

    def attach(self, directory: Path | None) -> None:
        """Drop the entries held and take those persisted in chat
        ``directory``; later entries persist there. None keeps them in memory
        only."""
        with self._lock:
            self._local.clear()
            self.directory = directory

    def count(self, path: Path) -> int:
        """How many entries ``path`` has to undo."""
        with self._lock:
            count = len(self._local.get(path, ()))
            try:
                return count + len(self._live(path))
            except OSError:
                return count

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

    @contextmanager
    def editing(self) -> Iterator[int | OSError | None]:
        """Serialize an edit and its snapshot with other edits and restores.

        Nested calls reuse this transaction, including when snapshots can
        only be recorded in memory.
        """
        with self._lock, ExitStack() as stack:
            if self.directory is None or self._index_state is not None:
                yield self._index_state
                return
            try:
                self._index_state = stack.enter_context(self._indexed())
            except OSError as exc:
                self._index_state = exc
            try:
                yield self._index_state
            finally:
                self._index_state = None

    @staticmethod
    def _write_line(fd: int, line: dict[str, Any], *, new_copy: Path | None = None) -> None:
        rollback_size = None
        try:
            size = os.fstat(fd).st_size
            data = json.dumps(line, ensure_ascii=False, separators=(",", ":")).encode("utf-8", "surrogateescape")
            prefix = b"\n" if size and os.pread(fd, 1, size - 1) != b"\n" else b""
            view = memoryview(prefix + data + b"\n")
            rollback_size = size
            while view:
                written = os.write(fd, view)
                if not written:
                    raise OSError("undo index write made no progress")
                view = view[written:]
            os.fsync(fd)
        except OSError:
            may_be_indexed = False
            if rollback_size is not None:
                try:
                    os.ftruncate(fd, rollback_size)
                except OSError:
                    # A complete JSON record may parse even without its newline.
                    may_be_indexed = len(view) <= 1
            if new_copy is not None and not may_be_indexed:
                with suppress(OSError):
                    _remove_copy(new_copy)
            raise

    def _lines(self) -> list[dict[str, Any]]:
        lines: list[dict[str, Any]] = []
        try:
            with open(self._index, "rb") as stream:
                for raw in stream:
                    try:
                        line = json.loads(raw.decode("utf-8", "surrogateescape"))
                    except ValueError:
                        continue
                    if isinstance(line, dict) and isinstance(line.get("id"), str) and line["id"].isdecimal():
                        lines.append(line)
        except FileNotFoundError:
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

    def _live(self, path: Path) -> dict[str, dict[str, Any]]:
        live: dict[str, dict[str, Any]] = {}
        if self.directory is None:
            return live
        for line in self._lines():
            if line.get("op") == "copy" and line.get("path") == str(path):
                live[line["id"]] = line
            elif line.get("op") == "drop":
                live.pop(line["id"], None)
        return live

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

    def _persist(self, path: Path, snapshot: Snapshot) -> UndoEntry:
        taken = datetime.now()
        if self.directory is None:
            return _LocalEntry(snapshot, taken.timestamp(), None)
        preceding_id = None
        try:
            with self.editing() as index:
                if isinstance(index, OSError):
                    try:
                        preceding_id = int(self._next_id()) - 1
                    except OSError:
                        pass
                    raise index
                assert index is not None
                entry_id = self._next_id()
                preceding_id = int(entry_id) - 1
                line: dict[str, Any] = {"op": "copy", "id": entry_id, "path": str(path),
                                        "ts": taken.timestamp()}
                copy = None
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
                try:
                    self._write_line(index, line, new_copy=copy)
                except OSError as exc:
                    # If the complete record survived rollback, use that entry
                    # once instead of also adding an in-memory duplicate.
                    with suppress(OSError):
                        # Compare the JSON forms, including read ranges stored as arrays.
                        if json.loads(json.dumps(line)) in self._lines():
                            self._notice(f'could not sync undo snapshot for {path}: {exc}')
                            return entry_id
                    raise
        except OSError as exc:
            self._notice(f'could not persist undo snapshot for {path}: {exc}')
            return _LocalEntry(snapshot, taken.timestamp(), preceding_id)
        return entry_id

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

    def _drop(self, index: int, line: dict[str, Any]) -> None:
        self._write_line(index, {"op": "drop", "id": line["id"]})
        if isinstance(line.get("copy"), str):
            assert self.directory is not None
            copy = self.directory / line["copy"]
            try:
                _remove_copy(copy)
                self._cleanup_dirs(copy)
            except OSError:
                pass

    def record(self, path: Path, snapshot: Snapshot) -> UndoEntry:
        """Keep a snapshot and return the entry so its caller can discard it."""
        with self._lock:
            entry = self._persist(path, snapshot)
            if not isinstance(entry, str):
                self._local.setdefault(path, []).append(entry)
            return entry

    def discard(self, path: Path, entry: UndoEntry) -> None:
        """Drop the entry that the failed change recorded."""
        with self._lock:
            if isinstance(entry, str):
                with self.editing() as index:
                    if isinstance(index, OSError):
                        raise index
                    assert index is not None
                    line = self._live(path).get(entry)
                    if line is not None:
                        self._drop(index, line)
            else:
                local = self._local.get(path, [])
                if entry in local:
                    local.remove(entry)

    @contextmanager
    def restoring(self, path: Path):
        """Hold the shared index from selection through restore and drop."""
        with self.editing() as index:
            local = self._local.get(path, [])
            newest_local = local[-1] if local else None
            try:
                live = self._live(path)
            except OSError:
                if newest_local is None or not isinstance(index, OSError):
                    raise
                live = {}
            latest = next(reversed(live.values()), None)
            if newest_local is not None and (latest is None or _after(newest_local, latest)):
                yield True, newest_local.snapshot
                local.pop()
            elif isinstance(index, OSError):
                raise index
            elif latest is not None:
                try:
                    snapshot = self._decode(latest)
                except (OSError, ValueError, TypeError) as exc:
                    snapshot = {"kind": "corrupt", "reason": f"{type(exc).__name__}: {exc}"}
                yield True, snapshot
                assert index is not None
                self._drop(index, latest)
            else:
                yield False, None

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
