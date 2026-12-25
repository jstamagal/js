"""A file's bytes as the file tools read them: a regular file read whole or to a limit, its content hash, its lines found by number, and its line endings taken off and put back."""

from __future__ import annotations

import difflib
import hashlib
import os
import re
import stat
from pathlib import Path
from typing import BinaryIO

from .. import jail

_BLOCK = 16384


def hash_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:16]


def read_regular_bytes(path: Path, limit: int | None = None) -> bytes:
    """Read bytes from *path*, refusing anything that is not a regular file and
    never blocking on a FIFO/socket/device.

    O_NONBLOCK makes the open return immediately for a pipe with no writer (the
    kernel would otherwise park the caller in fifo_open->wait_for_partner);
    on a regular file the flag has no effect and the read proceeds normally.
    Raises OSError for a non-regular file or any read error so callers degrade
    exactly as they do for a plain OSError."""
    fd = jail.opener(path, os.O_RDONLY | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"not a regular file: {path}")
        chunks: list[bytes] = []
        read_so_far = 0
        while limit is None or read_so_far < limit:
            want = 65536 if limit is None else min(65536, limit - read_so_far)
            chunk = os.read(fd, want)
            if not chunk:
                break
            chunks.append(chunk)
            read_so_far += len(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def is_utf8(data: bytes) -> bool:
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def tally[Text: (bytes, str)](data: Text, one: Text) -> int:
    """`data.count(one)` of one byte or character. `count` looks at each in
    turn; `replace` jumps from one hit to the next, for a quarter of the
    instructions."""
    blocks = (data[at:at + _BLOCK] for at in range(0, len(data), _BLOCK))
    return sum(len(block) - len(block.replace(one, one[:0])) for block in blocks)


def line_ends(data: bytes) -> int:
    """How many line endings, LF, CRLF or CR, ``data`` holds."""
    found = tally(data, b"\n")
    return found + tally(data, b"\r") - data.count(b"\r\n") if b"\r" in data else found


def count_lines(data: bytes) -> int:
    """How many lines ``data`` holds; the last one needs no ending."""
    return line_ends(data) + (data[-1:] not in (b"", b"\n", b"\r"))


def whole_lines(data: bytes, start: int, end: int) -> tuple[int, int]:
    """The numbers of the first and last line that ``data[start:end]`` shows
    whole; the last is below the first when it shows none."""
    def ended(at: int) -> int:
        return line_ends(data[:at]) - (data[max(0, at - 1):at + 1] == b"\r\n")

    inside = start > 0 and (data[start - 1] not in b"\r\n" or data[start - 1:start + 1] == b"\r\n")
    return ended(start) + 1 + inside, count_lines(data) if end >= len(data) else ended(end)


def _skip_lines(handle: BinaryIO, count: int) -> int:
    """Move ``handle`` past its next ``count`` lines; how many there were."""
    passed, last = 0, b"\n"
    while passed < count and (block := handle.read(_BLOCK)):
        while block.endswith(b"\r") and (more := handle.read(1)):
            block += more
        ends = line_ends(block)
        if passed + ends >= count:
            handle.seek(-sum(map(len, block.splitlines(keepends=True)[count - passed:])), os.SEEK_CUR)
            return count
        passed, last = passed + ends, block[-1:]
    return passed + (last not in b"\r\n")


def read_lines(handle: BinaryIO, first: int, last: int) -> tuple[int, bytes]:
    """Lines ``first`` to ``last`` of the file ``handle`` has just opened, as
    they stand in it, and how many of the lines before them it has. No line
    outside the window is made a string."""
    before = _skip_lines(handle, first - 1)
    start = handle.tell()
    _skip_lines(handle, last - first + 1)
    end = handle.tell()
    handle.seek(start)
    return before, handle.read(end - start)


def lines_of(data: bytes) -> list[str]:
    """The lines of ``data`` without their endings, a byte that is not UTF-8
    as U+FFFD."""
    lines = lf(data.decode("utf-8", "replace")).split("\n")
    if not lines[-1]:
        lines.pop()
    return lines


_ENDING = re.compile(r"\r\n|\r|\n")


def lf(text: str) -> str:
    """``text`` with every line ending, CRLF or CR, made LF."""
    return text.replace("\r\n", "\n").replace("\r", "\n") if "\r" in text else text


def line_endings(text: str) -> list[str]:
    """The ending of each line of ``text`` in order; empty when all are LF."""
    return _ENDING.findall(text) if "\r" in text else []


def with_endings(text: str, endings: list[str]) -> str:
    """LF ``text`` with ``endings``, as line_endings gives them, put back."""
    if not endings:
        return text
    return "".join(line + ending for line, ending in zip(text.split("\n"), [*endings, ""], strict=True))


def edited_endings(endings: list[str], first: int, old: str, new: str) -> list[str]:
    """The line endings of ``new``, which replaces ``old``, the LF text whose
    first ending is ``endings[first]``. A line the edit kept, or changed in
    place, keeps its own; an added line takes the one before it, or the
    nearest when it comes first."""
    if len(set(endings)) == 1:
        return endings[:1] * new.count("\n")
    nearest = (endings[first:first + 1] or endings[-1:] or ["\n"])[0]
    kept: list[str] = []
    for _tag, i1, i2, j1, j2 in difflib.SequenceMatcher(
        None, old.split("\n")[:-1], new.split("\n")[:-1]
    ).get_opcodes():
        for offset in range(j2 - j1):
            kept.append(endings[first + i1 + offset] if i1 + offset < i2 else kept[-1] if kept else nearest)
    return kept
