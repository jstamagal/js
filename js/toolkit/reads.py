"""The read ledger: what of each file the model has seen, so an edit can be
refused when it touches lines the model never read, or content that changed
since it read it.

Coverage is recorded per tool call, so the runtime can narrow one call's
share after it clips that call's result, and the line reads delivered whole
are remembered so a repeated read can name the earlier one instead.
"""

from __future__ import annotations

import contextvars
import itertools
import json
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .. import atomic

if TYPE_CHECKING:
    from .core import ToolContext


# The id of the tool call running in this thread or task. Read coverage is
# recorded per call, so the runtime can narrow one call's coverage after it
# clips that call's result.
CALL_ID: contextvars.ContextVar[str | None] = contextvars.ContextVar("js_tool_call_id", default=None)
# False while the running call's result goes to code (a kernel cell) rather
# than to the model's history.
FOR_MODEL: contextvars.ContextVar[bool] = contextvars.ContextVar("js_tool_call_for_model", default=True)
_anonymous_calls = itertools.count()

_compact = json.JSONEncoder(separators=(",", ":")).encode

# Upper bound on the bytes remember_content keeps; the oldest entries go first.
_KNOWN_CONTENT_MAX_BYTES = 8 * 1024 * 1024


def require_read(context: ToolContext, path: Path, action: str, **kwargs: Any) -> str | None:
    """``context``'s ledger refusal for ``action`` on ``path``
    (`ReadLedger.require`), or None when FILE_REQUIRE_READ is off."""
    return context.reads.require(path, action, **kwargs) if context.file_require_read else None


def merge_line_ranges(ranges: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """``ranges`` in order, those that touch or overlap made one."""
    merged: list[tuple[int, int]] = []
    for start, end in sorted(ranges):
        if not merged or start > merged[-1][1] + 1:
            merged.append((start, end))
        else:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
    return merged


def _covers(ranges: list[tuple[int, int]], start: int, end: int) -> bool:
    """Whether merged ``ranges`` hold every line from ``start`` to ``end``."""
    return start > end or any(low <= start and end <= high for low, high in ranges)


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


# The number a line of a numbered read starts with.
_LINE_NUMBER = re.compile(r"^(\d+)\|", re.MULTILINE)


@dataclass(frozen=True)
class Coverage:
    """What the model has seen of one file: the hash of the content it read
    (None when it read none), the line ranges it saw, and whether it saw the
    whole file."""

    content_hash: str | None
    ranges: list[tuple[int, int]]
    whole: bool


@dataclass
class _FileRead:
    """What the model has seen of one content of one file."""

    content_hash: str
    ranges: list[tuple[int, int]] = field(default_factory=list)
    whole: bool = False
    total_lines: int | None = None
    # The ranges, and whether it was the whole file, that each read call
    # since the runtime last settled reads added. The runtime can clip a
    # read's text after the handler returns; its share is then narrowed and
    # what every other read delivered stays.
    calls: dict[str, tuple[list[tuple[int, int]], bool]] = field(default_factory=dict)
    # Line reads whose whole text reached the model: a read key (content
    # hash, first line, last line, numbered) maps to the read call's id and
    # the text it returned.
    shown: dict[tuple, tuple[str, str]] = field(default_factory=dict)
    # Its entry in the ledger's file, None when the coverage changed since.
    entry: str | None = None

    def coverage(self) -> Coverage:
        ranges = merge_line_ranges([*self.ranges, *(span for spans, _whole in self.calls.values() for span in spans)])
        whole = (self.whole or any(whole for _spans, whole in self.calls.values())
                 or (self.total_lines is not None and _covers(ranges, 1, self.total_lines)))
        return Coverage(self.content_hash, ranges, whole)


class ReadLedger:
    """Read coverage of one ToolContext. Read-only calls run in parallel
    threads, so every method takes the ledger's lock."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._file: Path | None = None
        self._files: dict[Path, _FileRead] = {}
        # The bytes js last knew a file to hold, with their hash: set by read
        # and by every tool that writes the file. A later edit that finds the
        # file changed on disk diffs against this instead of asking for a re-read.
        self._known_content: dict[Path, tuple[str, bytes]] = {}
        # Reads of the batch still running, by call id: (path, read key,
        # text). settle records the ones the runtime delivered whole as shown.
        self._offered_reads: dict[str, tuple[Path, tuple, str]] = {}

    def _record(self, path: Path, content_hash: str) -> _FileRead:
        """What was seen of ``path`` as ``content_hash`` names it; nothing
        yet when the reads so far were of other content."""
        record = self._files.get(path)
        if record is None or record.content_hash != content_hash:
            record = self._files[path] = _FileRead(content_hash)
        return record

    def remember(
        self,
        path: Path,
        content_hash: str,
        *,
        start_line: int | None = None,
        end_line: int | None = None,
        total_lines: int | None = None,
        whole_file: bool | None = None,
    ) -> None:
        """Record the content the model actually saw, not merely its path.

        Callers that omit a range retain the historical meaning of a complete
        read. Text readers pass their rendered window explicitly, including when
        an implicit max-lines page made a nominal whole-file read partial.
        """
        if whole_file is None:
            whole_file = start_line is None and end_line is None
        spans: list[tuple[int, int]] = []
        if whole_file:
            spans = [(1, total_lines)] if total_lines else []
        elif start_line is not None and end_line is not None and start_line <= end_line:
            spans = [(start_line, end_line)]
        call_id = CALL_ID.get() or f"anonymous-{next(_anonymous_calls)}"
        with self._lock:
            record = self._record(path, content_hash)
            if total_lines is not None:
                record.total_lines = total_lines
            record.calls[call_id] = (spans, whole_file)
            record.entry = None
            self._save()

    def remember_content(self, path: Path, content_hash: str, data: bytes) -> None:
        """Keep *data* as the content of *path* that *content_hash* names."""
        with self._lock:
            self._known_content.pop(path, None)
            self._known_content[path] = (content_hash, data)
            total = sum(len(entry[1]) for entry in self._known_content.values())
            while total > _KNOWN_CONTENT_MAX_BYTES and len(self._known_content) > 1:
                oldest = next(iter(self._known_content))
                total -= len(self._known_content.pop(oldest)[1])

    def require(
        self,
        path: Path,
        action: str,
        *,
        line_ranges: list[tuple[int, int]] | None = None,
        content_hash: str | None = None,
        seen_ranges: list[tuple[int, int]] | None = None,
    ) -> str | None:
        """The refusal for ``action`` on ``path`` when the model has not read
        it, read other content than ``content_hash``, or has not seen every
        line of ``line_ranges`` (checked against ``seen_ranges`` when given);
        None when it has."""
        seen = self.coverage(path)
        if seen.content_hash is None:
            return f'ERROR: {path} has not been read in this session; read it before attempting to {action}.'
        if content_hash is not None and seen.content_hash != content_hash:
            return (
                f'ERROR: {path} changed since it was read (hash {seen.content_hash} when read, {content_hash} now); read it again before attempting to {action}.'
            )
        if seen_ranges is None and seen.whole:
            return None
        ranges = seen.ranges if seen_ranges is None else seen_ranges
        unseen = [span for span in line_ranges or [] if not _covers(ranges, *span)]
        if unseen:
            rendered = ", ".join(str(start) if start == end else f"{start}-{end}" for start, end in unseen)
            return (
                f"ERROR: You must read the target line{'s' if len(unseen) != 1 or unseen[0][0] != unseen[0][1] else ''} "
                f"({rendered}) before attempting to {action}."
            )
        return None

    def paths(self) -> list[Path]:
        """Every path the model has read."""
        with self._lock:
            return list(self._files)

    def coverage(self, path: Path) -> Coverage:
        """What the model has seen of ``path``."""
        with self._lock:
            record = self._files.get(path)
            return record.coverage() if record is not None else Coverage(None, [], False)

    def content_as_read(self, path: Path) -> tuple[str, bytes] | None:
        """The hash and bytes of the content the model read of ``path``, when
        js still holds that content; None otherwise."""
        with self._lock:
            record, known = self._files.get(path), self._known_content.get(path)
        return known if record is not None and known is not None and known[0] == record.content_hash else None

    def replace(
        self,
        path: Path,
        content_hash: str,
        ranges: list[tuple[int, int]],
        total_lines: int,
        *,
        whole_file: bool,
    ) -> None:
        """Set what the model has seen of ``path``: ``ranges`` of the content
        ``content_hash`` names, or all of it with ``whole_file``."""
        with self._lock:
            # Reads recorded before this replacement no longer describe the
            # coverage, so a later clip of one of them changes nothing, and
            # none of them is the read a later one repeats.
            self._files[path] = _FileRead(content_hash, merge_line_ranges(ranges), whole_file, total_lines)
            self._offered_reads = {call_id: offer for call_id, offer in self._offered_reads.items() if offer[0] != path}
            self._save()

    def clear(self) -> None:
        """Forget every read."""
        with self._lock:
            self._files.clear()
            self._known_content.clear()
            self._offered_reads.clear()

    def rest(self) -> None:
        """Forget the texts, keep the coverage: what js started again on the chat would know."""
        with self._lock:
            self._known_content.clear()
            for record in self._files.values():
                record.shown = {}

    def persist_to(self, file: Path | None) -> None:
        """Keep the coverage in ``file`` from now on, so js restarted on the
        session still knows what the model saw, and add the coverage a
        previous process recorded there. None keeps it in memory only."""
        with self._lock:
            self._file = file
            if file is not None:
                self._load(file)

    def _save(self) -> None:
        """Write the coverage to the ledger's file. Caller holds _lock."""
        if self._file is None:
            return
        for path, record in self._files.items():
            if record.entry is None:
                seen = record.coverage()
                row = {"hash": seen.content_hash, "ranges": seen.ranges, "total": record.total_lines, "whole": seen.whole}
                record.entry = f"{_compact(str(path))}:{_compact(row)}"
        try:
            atomic.write(self._file, f"{{{','.join([record.entry for record in self._files.values()])}}}".encode())
        except OSError:
            pass

    def _load(self, file: Path) -> None:
        """Coverage a previous process recorded in ``file``. A file that
        changed since stays gated: its hash no longer matches. Caller holds
        _lock."""
        try:
            rows = json.loads(file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(rows, dict):
            return
        for raw, row in rows.items():
            try:
                content_hash, total = str(row["hash"]), row.get("total")
                ranges = [(int(start), int(end)) for start, end in row.get("ranges") or []]
            except (KeyError, TypeError, ValueError):
                continue
            record = self._record(Path(raw), content_hash)
            record.ranges = merge_line_ranges([*record.ranges, *ranges])
            record.whole = record.whole or bool(row.get("whole"))
            record.entry = None
            if isinstance(total, int):
                record.total_lines = total

    def narrow_to_delivered(self, path: Path, raw: str, delivered: str,
                            call_id: str | None = None) -> None:
        """Reconcile coverage after the runtime clipped a read result.

        The read handler recorded coverage for the whole text it returned, but
        the runtime clips or spills that text before the model sees it. Keep only
        the numbered lines fully present in the shared prefix, which follow one
        another from the first line read, so a later edit is never authorized
        against lines the model never received. ``call_id``
        names the read call; it defaults to the call running in this thread."""
        call_id = call_id or CALL_ID.get()
        with self._lock:
            self._offered_reads.pop(call_id, None)
            record = self._files.get(path)
            if record is None or call_id not in record.calls:
                return
            # A clip can land mid-line; that line's content was only partly shown.
            complete = raw[:shared_prefix(raw, delivered)].rpartition("\n")[0]
            spans = record.calls[call_id][0]
            first = _LINE_NUMBER.search(complete)
            if spans and first is not None and int(first[1]) == spans[0][0]:
                start, end = spans[0]
                spans = [(start, min(end, start + complete.count("\n", first.start())))]
            else:
                spans = []
            record.calls[call_id] = (spans, False)
            record.entry = None
            self._save()

    def settle(self) -> None:
        """Forget which call recorded which read, and record the reads the
        batch delivered whole as shown. The runtime calls it once a batch's
        results are final, after the last clip."""
        with self._lock:
            for record in self._files.values():
                if record.calls:
                    seen = record.coverage()
                    record.ranges, record.whole, record.calls = seen.ranges, seen.whole, {}
            for call_id, (path, key, text) in self._offered_reads.items():
                self._files[path].shown[key] = (call_id, text)
            self._offered_reads.clear()

    def shown_by(self, path: Path, key: tuple) -> str | None:
        """The id of the read call that showed the model the text read key
        ``key`` of ``path`` renders, when that result is still in its
        history; None otherwise. A call whose result goes to code gets None:
        the code needs the lines, not a note about the model's history."""
        if not FOR_MODEL.get():
            return None
        with self._lock:
            record = self._files.get(path)
            entry = record.shown.get(key) if record is not None else None
        return entry[0] if entry else None

    def offer(self, path: Path, key: tuple, text: str) -> None:
        """Record that the read call running in this thread returned ``text``
        for read key ``key`` of ``path``. It counts as shown once the runtime
        settles the batch without clipping it. A read outside a tool call, or
        one whose result goes to code, records nothing."""
        call_id = CALL_ID.get()
        if call_id is None or not FOR_MODEL.get():
            return
        with self._lock:
            self._offered_reads[call_id] = (path, key, text)

    def keep_shown(self, results: dict[str, str]) -> None:
        """Keep the shown reads whose text is still in the model's history.

        ``results`` maps tool call ids to the result text the history holds
        for them. A read whose result was cleared, summarised or dropped is
        forgotten, so a later read of the same lines returns them in full."""
        with self._lock:
            for record in self._files.values():
                record.shown = {key: (call_id, text) for key, (call_id, text) in record.shown.items()
                                if results.get(call_id) == text}
