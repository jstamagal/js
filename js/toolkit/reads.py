"""What each file held when the model last saw it, so that a file changed
since then is not overwritten or edited unseen (`fs`), and a compaction knows
which files to attach again."""

from __future__ import annotations

import contextlib
import contextvars
import json
import math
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
_KEPT_MAX_BYTES = 8 * 1024 * 1024


def shared_prefix[Text: (str, bytes)](one: Text, other: Text) -> int:
    """How many characters or bytes ``one`` and ``other`` start with in common."""
    low, high = 0, min(len(one), len(other))
    while low < high:
        middle = (low + high + 1) // 2
        if one[low:middle] == other[low:middle]:
            low = middle
        else:
            high = middle - 1
    return low


def shared_suffix[Text: (str, bytes)](one: Text, other: Text, most: int) -> int:
    """How many characters or bytes, ``most`` at the most, ``one`` and ``other`` end
    with in common."""
    low = 0
    while low < most:
        middle = (low + most + 1) // 2
        if one[len(one) - middle:len(one) - low] == other[len(other) - middle:len(other) - low]:
            low = middle
        else:
            most = middle - 1
    return low


def _changed_within(known: bytes, data: bytes, first: float, last: float) -> bool:
    """Whether every line in which ``data`` differs from ``known`` is one of
    its lines ``first`` to ``last``."""
    same = shared_prefix(known, data)
    end = len(data) - shared_suffix(known, data, min(len(known), len(data)) - same)
    return first <= data.count(b"\n", 0, same) + 1 and data.count(b"\n", 0, max(same, end - 1)) < last


class ReadLedger:
    """The files one ToolContext's model has read or written. Read-only calls
    run in parallel threads, so every method takes the ledger's lock."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._file: Path | None = None
        self._hashes: dict[Path, str] = {}
        self._kept: dict[Path, bytes] = {}
        # By file, the hash of what it held when the model read a part of it
        # and js no longer knew what had changed there.
        self._read_in_part: dict[Path, str] = {}

    def saw(self, path: Path, data: bytes, first: float = 1, last: float = math.inf) -> tuple[str, bytes | None] | None:
        """The model has seen lines ``first`` to ``last`` of ``path``, which
        holds ``data``. What it saw before stays when the file has changed
        outside of them since: the model does not know of that change. When
        it was shown one, what `as_seen` gave until now, for `saw_less`."""
        with self._lock:
            known = self._kept.get(path)
            if known == data:
                self._kept[path] = self._kept.pop(path)
                return None
            known_hash, content_hash = self._hashes.get(path), hash_bytes(data)
            if known_hash not in (None, content_hash) and (first > 1 or last < math.inf) and (
                    known is None or not _changed_within(known, data, first, last)):
                if known is None:
                    self._read_in_part[path] = content_hash
                return None
            self._kept.pop(path, None)
            self._kept[path] = data
            size = sum(map(len, self._kept.values()))
            while size > _KEPT_MAX_BYTES and len(self._kept) > 1:
                size -= len(self._kept.pop(next(iter(self._kept))))
            if known_hash == content_hash:
                return None
            self._hashes[path] = content_hash
            self._save()
            return None if known_hash is None else (known_hash, known)

    def saw_less(self, path: Path, data: bytes, first: float, last: float, before: tuple[str, bytes | None]) -> None:
        """Of the ``data`` that `saw` was told of, for which it gave
        ``before``, only lines ``first`` to ``last`` have reached the model.
        ``before`` counts again, unless the file was seen anew since."""
        with self._lock:
            if self._kept.get(path) is not data:
                return
            self._hashes[path], kept = before
            del self._kept[path]
            if kept is not None:
                self._kept[path] = kept
            self._save()
            self.saw(path, data, first, last)

    def read_in_part(self, path: Path, data: bytes) -> bool:
        """Whether the model has read a part of ``path`` as it is now,
        ``data``, and js cannot tell what changed in the rest."""
        with self._lock:
            return self._read_in_part.get(path) == hash_bytes(data)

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
            self._read_in_part.clear()

    def rest(self) -> None:
        """Keep the hashes alone: what js started again on the chat would know."""
        with self._lock:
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
