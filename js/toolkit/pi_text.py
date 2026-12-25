"""The `js-files` library (rust/files): Pi's rules for the file tools. Where a
path leads, which lines a read shows and what it says of the rest, what an
edit makes of a file, and the words of every error. The tools (`fs`) open,
check and save the files.

It is loaded at the first call and stays: a call costs a fiftieth of what
starting a program for it would. This module is imported by the call that
needs it, so a js that touches no file loads neither it nor ctypes. Where
there is no library, `pi_plain` answers in its place."""

from __future__ import annotations

import ctypes
import functools
import math
import os
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any

from .. import tool_binaries

NAME = "js-files"

# A page of a file holds at most this many bytes of it.
PAGE_BYTES = 50 * 1024
# More than the longest line that says where a page goes on.
NOTICE_BYTES = 128
# How far into a file its type is looked for.
SNIFF_BYTES = 4100

_FAILED, IMAGE, _NOT_TEXT = 1, 2, 3


class Failed(Exception):
    """What a tool answers in place of a result."""


class NotText(Exception):
    """The file is no text these rules are for."""


class _Answer(ctypes.Structure):
    _fields_ = [("data", ctypes.c_void_p), ("size", ctypes.c_size_t), ("body", ctypes.c_size_t),
                ("first", ctypes.c_double), ("total", ctypes.c_double), ("kind", ctypes.c_uint32)]


_BYTES = (ctypes.c_char_p, ctypes.c_size_t)
_TAKES = {
    "places": (*_BYTES, *_BYTES),
    "read": (*_BYTES, ctypes.c_int, ctypes.c_double, ctypes.c_double, ctypes.c_size_t, ctypes.c_size_t, *_BYTES),
    "shorten": (*_BYTES, ctypes.c_double, ctypes.c_double, ctypes.c_size_t, *_BYTES),
    "edit": (*_BYTES, *_BYTES, ctypes.POINTER(ctypes.c_char_p), ctypes.POINTER(ctypes.c_size_t), ctypes.c_size_t,
             ctypes.c_bool),
    "fault": (ctypes.c_int, *_BYTES, *_BYTES),
}


@functools.cache
def _library() -> dict[str, Any] | None:
    """The library's functions by name, None where it is not built or does
    not load. One of older sources lacks a function whose arguments have
    changed since: that one has a new name."""
    try:
        library = ctypes.CDLL(tool_binaries.built(NAME))
        calls = {name: getattr(library, f"js_files_{name}") for name in _TAKES}
        free = library.js_files_free
    except (tool_binaries.NotBuilt, OSError, AttributeError):
        return None
    for name, call in calls.items():
        call.argtypes, call.restype = (*_TAKES[name], ctypes.POINTER(_Answer)), None
    free.argtypes, free.restype = (ctypes.c_void_p, ctypes.c_size_t), None
    return {**calls, "free": free}


def _as_c(given: Any) -> tuple[Any, ...]:
    match given:
        case None:
            return None, 0
        case bytes():
            return given, len(given)
        case list():  # an old text and its new one for each edit
            sizes = (ctypes.c_size_t * len(given))(*map(len, given))
            return (ctypes.c_char_p * len(given))(*given), sizes, len(given) // 2
    return (given,)


def _ask(name: str, *given: Any) -> tuple[_Answer, bytes]:
    library, answer = _library(), _Answer()
    if library is None:
        from . import pi_plain

        text, answer.body, answer.first, answer.total, answer.kind = getattr(pi_plain, name)(*given)
        return answer, text
    library[name](*(part for each in given for part in _as_c(each)), answer)
    try:
        text = ctypes.string_at(answer.data, answer.size)
    finally:
        library["free"](answer.data, answer.size)
    if answer.kind == _FAILED:
        raise Failed(text.decode())
    if answer.kind == _NOT_TEXT:
        raise NotText
    return answer, text


def utf8(text: str) -> bytes:
    """``text`` as UTF-8. Half a surrogate pair, which a model can send as an
    escape, becomes U+FFFD, as JavaScript writes it."""
    try:
        return text.encode()
    except UnicodeEncodeError:
        return text.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace").encode()


def places(cwd: str, path: str) -> list[tuple[str, str]]:
    """Where ``path`` may lead from the folder ``cwd``, in the order tried:
    each a spelling of it, as messages show it, and the absolute path. A name
    that is not UTF-8, as `os.listdir` spells it, is taken as it is."""
    if "\0" not in path and not path.isascii() and any("\udc80" <= letter <= "\udcff" for letter in path):
        return [(path, os.path.abspath(os.path.join(cwd, path)))]
    _, found = _ask("places", utf8(cwd), utf8(path))
    if "\0" in path:  # in a name that a ".." after it takes back
        raise Failed("The argument 'path' must be a string, Uint8Array, or URL without null bytes.")
    names = found.decode().split("\0")
    return list(zip(names[::2], names[1::2], strict=True))


@dataclass
class Page:
    """Lines of a file as a read gives them: ``body``, the file's own text,
    from line ``first`` on, and ``notice``, which says where the rest of its
    ``total`` lines is; empty when there is none. ``cut`` is told of a shorter
    page that is given in place of this one, and ``read_as`` makes of the body
    what the model reads."""

    body: str
    notice: str
    first: float
    total: float
    shown: str
    cut: Callable[[Page], None] | None = None
    read_as: Callable[[str], str] = str

    @functools.cached_property
    def lines(self) -> list[str]:
        """The lines of the body. Only at the file's end does its last newline
        start none."""
        return (self.body if self.notice else self.body.removesuffix("\n")).split("\n") if self.body else []

    def within(self, most: int) -> Page:
        """The lines of it that fit in ``most`` bytes, the notice included."""
        body = self.body.encode()
        if len(body) + len(self.notice.encode()) <= most:
            return self
        page = _page(self.shown, "shorten", body, self.first, self.total, max(0, most - NOTICE_BYTES), utf8(self.shown))
        page.cut, page.read_as = self.cut, self.read_as
        if page.cut:
            page.cut(page)
        return page

    def each(self, change: Callable[[str], str]) -> Page:
        return replace(self, body=change(self.body), notice=change(self.notice))

    def __str__(self) -> str:
        return self.read_as(self.body) + self.notice


def _page(shown: str, name: str, *given: Any) -> Page | str:
    answer, text = _ask(name, *given)
    if answer.kind == IMAGE:
        return text.decode()
    return Page(text[:answer.body].decode(), text[answer.body:].decode(), answer.first, answer.total, shown)


def _number(value: float | None) -> float:
    try:
        return math.nan if value is None else float(value)
    except OverflowError:
        return math.inf if value > 0 else -math.inf


def read(source: bytes | int, offset: float | None, limit: float | None, shown: str,
         most: int = PAGE_BYTES, lines: int = 2000) -> Page | str:
    """The page of a file that starts at line ``offset``, of at most ``most``
    bytes and ``lines`` lines; for an image, its type. ``source`` is the file's bytes or a descriptor open on it."""
    held, fd = (source, -1) if isinstance(source, bytes) else (None, source)
    return _page(shown, "read", held, fd, _number(offset), _number(limit), most, lines, utf8(shown))


def edit(data: bytes, edits: list[tuple[str, str]], shown: str, fuzzy: bool = True) -> bytes:
    """The file ``data`` with each ``(old, new)`` of ``edits`` made in it."""
    return _ask("edit", data, utf8(shown), [utf8(text) for pair in edits for text in pair], fuzzy)[1]


def fault(error: int, call: str, path: str = "") -> str:
    """What Node says when the system call ``call`` fails with ``error``."""
    return _ask("fault", error, call.encode(), utf8(path))[1].decode()
