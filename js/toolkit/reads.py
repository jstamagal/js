"""What each file held when the model last saw it, so that a file changed
since then is not overwritten or edited unseen (`fs`), and a compaction knows
which files to attach again."""

from __future__ import annotations

import contextlib
import contextvars
import json
import threading
from pathlib import Path

from .. import atomic
from .file_bytes import hash_bytes

# The id of the tool call running in this thread or task.
CALL_ID: contextvars.ContextVar[str | None] = contextvars.ContextVar("js_tool_call_id", default=None)
# False while the running call's result goes to code (a kernel cell) rather
# than to the model's history.
FOR_MODEL: contextvars.ContextVar[bool] = contextvars.ContextVar("js_tool_call_for_model", default=True)

# How many bytes of files are kept to show what changed; the oldest go first.
_KEPT_MAX_BYTES = 64 * 1024 * 1024


def shared_prefix(one: str, other: str) -> int:
    """How many characters ``one`` and ``other`` start with in common."""
    low, high = 0, min(len(one), len(other))
    while low < high:
        middle = (low + high + 1) // 2
        if one[low:middle] == other[low:middle]:
            low = middle
        else:
            high = middle - 1
    return low


def shared_suffix(one: str, other: str, most: int) -> int:
    """How many characters, ``most`` at the most, ``one`` and ``other`` end
    with in common."""
    low = 0
    while low < most:
        middle = (low + most + 1) // 2
        if one[len(one) - middle:len(one) - low] == other[len(other) - middle:len(other) - low]:
            low = middle
        else:
            most = middle - 1
    return low


class ReadLedger:
    """The files one ToolContext's model has read or written. Read-only calls
    run in parallel threads, so every method takes the ledger's lock."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._file: Path | None = None
        self._hashes: dict[Path, str] = {}
        self._kept: dict[Path, bytes] = {}

    def saw(self, path: Path, data: bytes) -> None:
        """The model has seen ``path``, which holds ``data``."""
        with self._lock:
            known = self._kept.pop(path, None)
            self._kept[path] = data
            if known == data:
                return
            size = sum(map(len, self._kept.values()))
            while size > _KEPT_MAX_BYTES and len(self._kept) > 1:
                size -= len(self._kept.pop(next(iter(self._kept))))
            content_hash = hash_bytes(data)
            if self._hashes.get(path) != content_hash:
                self._hashes[path] = content_hash
                self._save()

    def as_seen(self, path: Path) -> tuple[str, bytes | None] | None:
        """The hash of what ``path`` held when the model last saw it, and the
        bytes themselves unless they are no longer kept; None when it never
        saw it."""
        with self._lock:
            content_hash = self._hashes.get(path)
            return None if content_hash is None else (content_hash, self._kept.get(path))

    def paths(self) -> list[Path]:
        """Every file the model has seen."""
        with self._lock:
            return list(self._hashes)

    def clear(self) -> None:
        with self._lock:
            self._hashes.clear()
            self._kept.clear()

    def persist_to(self, file: Path | None) -> None:
        """Keep the hashes in ``file`` from now on, so js restarted on the
        session still knows what the model saw, and add the ones a previous
        process recorded there. None keeps them in memory only."""
        with self._lock:
            self._file = file
            if file is None:
                return
            with contextlib.suppress(OSError, ValueError, AttributeError):
                for path, row in json.loads(file.read_bytes()).items():
                    if isinstance(row, dict) and isinstance(row.get("hash"), str):
                        self._hashes.setdefault(Path(path), row["hash"])

    def _save(self) -> None:
        """Write the hashes to the ledger's file. Caller holds _lock."""
        if self._file is not None:
            rows = {str(path): {"hash": content_hash} for path, content_hash in self._hashes.items()}
            with contextlib.suppress(OSError):
                atomic.write(self._file, json.dumps(rows).encode())
