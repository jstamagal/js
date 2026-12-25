"""The `js-files` library (rust/files) in plain Python, for a machine that has
no build of it: the same functions with the same answers. `pi_text` imports it
when the library does not load. Pi's licence is in rust/files/LICENSE-PI."""

from __future__ import annotations

import codecs
import functools
import itertools
import math
import os
import re
import stat
import unicodedata
from bisect import bisect_left, bisect_right
from collections.abc import Callable, Iterator
from decimal import Decimal
from urllib.parse import quote, unquote_to_bytes

from .pi_text import IMAGE, SNIFF_BYTES, Failed, NotText

# What JavaScript's trimEnd takes off, and what a loose match takes for a plain character.
_SPACE = "\t\n\v\f\r \xa0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
_PLAIN = str.maketrans({**dict.fromkeys("\u2018\u2019\u201a\u201b", "'"), **dict.fromkeys("\u201c\u201d\u201e\u201f", '"'),
                        **dict.fromkeys("\u2010\u2011\u2012\u2013\u2014\u2015\u2212", "-"),
                        **dict.fromkeys("\xa0\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u202f\u205f\u3000", " ")})
_PATH_SPACE = str.maketrans(dict.fromkeys("\xa0\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u202f\u205f\u3000", " "))
# Node's names and words for the system's error numbers.
_FAULTS = """1 EPERM operation not permitted|2 ENOENT no such file or directory|3 ESRCH no such process
4 EINTR interrupted system call|5 EIO i/o error|6 ENXIO no such device or address|7 E2BIG argument list too long
8 ENOEXEC exec format error|9 EBADF bad file descriptor|11 EAGAIN resource temporarily unavailable
12 ENOMEM not enough memory|13 EACCES permission denied|14 EFAULT bad address in system call argument
16 EBUSY resource busy or locked|17 EEXIST file already exists|18 EXDEV cross-device link not permitted
19 ENODEV no such device|20 ENOTDIR not a directory|21 EISDIR illegal operation on a directory
22 EINVAL invalid argument|23 ENFILE file table overflow|24 EMFILE too many open files
25 ENOTTY inappropriate ioctl for device|26 ETXTBSY text file is busy|27 EFBIG file too large
28 ENOSPC no space left on device|29 ESPIPE invalid seek|30 EROFS read-only file system|31 EMLINK too many links
32 EPIPE broken pipe|34 ERANGE result too large|36 ENAMETOOLONG name too long|38 ENOSYS function not implemented
39 ENOTEMPTY directory not empty|40 ELOOP too many symbolic links encountered|49 EUNATCH protocol driver not attached
61 ENODATA no data available|64 ENONET machine is not on the network|71 EPROTO protocol error
75 EOVERFLOW value too large for defined data type|84 EILSEQ illegal byte sequence
88 ENOTSOCK socket operation on non-socket|89 EDESTADDRREQ destination address required|90 EMSGSIZE message too long
91 EPROTOTYPE protocol wrong type for socket|92 ENOPROTOOPT protocol not available
93 EPROTONOSUPPORT protocol not supported|94 ESOCKTNOSUPPORT socket type not supported
95 ENOTSUP operation not supported on socket|97 EAFNOSUPPORT address family not supported
98 EADDRINUSE address already in use|99 EADDRNOTAVAIL address not available|100 ENETDOWN network is down
101 ENETUNREACH network is unreachable|103 ECONNABORTED software caused connection abort
104 ECONNRESET connection reset by peer|105 ENOBUFS no buffer space available|106 EISCONN socket is already connected
107 ENOTCONN socket is not connected|108 ESHUTDOWN cannot send after transport endpoint shutdown
110 ETIMEDOUT connection timed out|111 ECONNREFUSED connection refused|112 EHOSTDOWN host is down
113 EHOSTUNREACH host is unreachable|114 EALREADY connection already in progress|121 EREMOTEIO remote I/O error
125 ECANCELED operation canceled|134 EFTYPE inappropriate file type or format"""

# The text, and of a page the bytes of it that are the file's, its first line and the file's lines; then its kind.
type _Said = tuple[bytes, int, float, float, int]


def _said(text: str | bytes, body: int = 0, first: float = 0, total: float = 0, kind: int = 0) -> _Said:
    return text.encode() if isinstance(text, str) else text, body, first, total, kind


def fault(number: int, call: bytes, path: bytes) -> _Said:
    code, _, words = next((row.partition(" ")[2].partition(" ") for row in re.split(r"[|\n]", _FAULTS)
                           if row.startswith(f"{number} ")), ("UNKNOWN", "", "unknown error"))
    return _said(f"{code}: {words}, {call.decode()}" + (f" '{path.decode()}'" if path else ""))


# ------------------------------------------------------------ where a path leads

def _join(cwd: str, path: str) -> str:
    names: list[str] = []
    for name in (path if path.startswith("/") else f"{cwd}/{path}").split("/"):
        if name == "..":
            del names[-1:]
        elif name not in ("", "."):
            names.append(name)
    return "/" + "/".join(names)


def _url(href: str) -> tuple[str, str]:
    """The path of a file URL as the URL standard reads it, and what follows it."""
    path, query, fragment = re.fullmatch(  # type: ignore[union-attr]
        r"([^?#]*)(\?[^#]*)?(#.*)?", re.sub("[\t\n\r]", "", href[7:].rstrip("".join(map(chr, range(33))))), re.S).groups()
    host, _, rest = path.replace("\\", "/").partition("/")
    # A drive of Windows is no host, and .. does not leave it.
    drive = re.compile("[A-Za-z][:|]")
    if drive.fullmatch(host):
        host, rest = "", f"{host[0]}:/{rest}"
    host = unicodedata.normalize("NFKC", unquote_to_bytes(host).decode("utf-8", "replace"))
    if re.search(r"[\0- #%/:<>?@\[\\\]^|\x7f-\x9f\ufffd]", host):
        raise Failed("Invalid URL")
    if host.lower() not in ("", "localhost"):
        raise Failed('File URL host must be "localhost" or empty on linux')
    names: list[str] = []
    dots = ""
    for name in rest.split("/"):
        dots = re.sub("%2e", ".", name, flags=re.I)
        if dots == "..":
            if names and not drive.fullmatch(names[-1]):
                names.pop()
        elif dots != ".":
            names.append(name)
    if dots in (".", ".."):
        names.append("")

    def escaped(text: str | None, also: str) -> str:
        return re.sub(f"[^!-~]|[{also}]", lambda found: quote(found[0], safe=""), text or "")

    return "/" + "/".join(names).lstrip("/"), escaped(query, "\"<>'") + escaped(fragment, '"<>`')


def _decoded(text: str) -> str:
    """JavaScript's decodeURIComponent."""
    try:
        if not re.search("%(?![0-9A-Fa-f]{2})", text):
            return unquote_to_bytes(text).decode()
    except UnicodeDecodeError:
        pass
    raise Failed("URI malformed")


def _resolved(path: str, cwd: str) -> str:
    if path == "~" or path.startswith("~/"):
        home = os.environ.get("HOME")
        return _join(cwd, (os.path.expanduser("~") if home is None else home) + path[1:])
    if path.startswith("file://"):
        path = _url(path)[0]
        if "%2f" in path.lower():
            raise Failed("File URL path must not include encoded / characters")
        path = _decoded(path)
    return _join(cwd, path)


def _forms(path: str) -> list[str]:
    """The spellings macOS may have saved a file under: always ten."""
    forms = []
    for text in (path, path.translate(_PATH_SPACE)):
        decomposed = unicodedata.normalize("NFD", text)
        forms += [text, re.sub(r" (?=[AaPp][Mm]\.)", "\u202f", text), decomposed,
                  text.replace("'", "\u2019"), decomposed.replace("'", "\u2019")]
    return forms


def _url_forms(href: str) -> Iterator[str]:
    try:
        path, after = _url(href)
        names = [_forms(_decoded(name)) for name in path.split("/")]
    except Failed:
        return
    for form in range(1, 10):
        if any(name[form] != name[0] for name in names):
            path = "/".join(quote(name[form], safe="!~*'():") for name in names)
            yield f"file://{path}{after}"


def _quoted(text: str) -> str:
    """Text as Node's util.inspect quotes it, cut at 128 characters."""
    mark = "'" if "'" not in text else '"' if '"' not in text else "'" if "`" in text or "${" in text else "`"
    escapes = {"\n": "\\n", "\t": "\\t", "\r": "\\r", "\b": "\\b", "\f": "\\f", "\\": "\\\\", mark: f"\\{mark}"}
    text = mark + re.sub(rf"[\0-\x1f\x7f-\x9f\\{mark}]", lambda found: escapes.get(
        found[0], f"\\x{ord(found[0]):02X}"), text) + mark
    units = text.encode("utf-16-le")
    return text if len(units) <= 256 else units[:256].decode("utf-16-le", "replace") + "..."


def places(cwd: bytes, path: bytes) -> _Said:
    written = path.decode()
    found: dict[str, str] = {}
    for spelling in ([written, *_url_forms(written)] if written.startswith("file://") else
                     _forms(written) if not path.isascii() or b" " in path or b"'" in path else [written]):
        absolute = _resolved(spelling, cwd.decode())
        if "\0" in absolute:
            raise Failed("The argument 'path' must be a string, Uint8Array, or URL without null bytes. "
                         f"Received {_quoted(absolute)}")
        found.setdefault(absolute, spelling)
    return _said("\0".join(itertools.chain.from_iterable((spelling, absolute) for absolute, spelling in found.items())))


# ------------------------------------------------------------ read

def _image(head: bytes) -> str | None:
    def little(at: int, count: int) -> int:
        return int.from_bytes(head[at:at + count], "little")

    if head.startswith(b"\xff\xd8\xff"):
        return None if head[3:4] == b"\xf7" else "image/jpeg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        if head[8:16] != b"\0\0\0\x0dIHDR":
            return None
        at = 8
        while at + 8 <= len(head) and (chunk := head[at + 4:at + 8]) != b"IDAT":
            if chunk == b"acTL":
                return None
            at += 12 + int.from_bytes(head[at:at + 4], "big")
        return "image/png"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if head.startswith(b"RIFF") and head[8:12] == b"WEBP":
        return "image/webp"
    if head.startswith(b"BM") and len(head) >= 26:
        size, pixels, header = little(2, 4), little(10, 4), little(14, 4)
        planes = 22 if header == 12 else 26 if 40 <= header <= 124 and len(head) >= 30 else 0
        if (planes and pixels >= 14 + header and (not size or (size >= 26 and pixels < size))
                and little(planes, 2) == 1 and little(planes + 2, 2) in (1, 4, 8, 16, 24, 32)):
            return "image/bmp"
    return None


def _number(value: float) -> str:
    """A number as JavaScript prints it."""
    if value and not 1e-6 <= abs(value) < 1e21:
        return re.sub("e([+-])0", r"e\1", repr(value))
    return format(Decimal(repr(value)).normalize(), "f") if value else "0"


def _size(count: int) -> str:
    for unit, name in ((1024**2, "MB"), (1024, "KB")):
        if count >= unit:
            tenths = (count * 20 + unit) // (unit * 2)
            return f"{tenths // 10}.{tenths % 10}{name}"
    return f"{count}B"


def _cut(text: bytes, most: int, lines: float) -> tuple[bytes, int, str]:
    """What fits of the text, how many lines that is, and what stopped it."""
    body = text.removesuffix(b"\n")
    count = body.count(b"\n") + 1 if text else 0
    if count <= lines and len(text) <= most:
        return text, count, ""
    fit = count if len(body) <= most else body.count(b"\n", 0, most + 1)
    shown = int(min(fit, lines))
    by = "lines" if shown == min(count, lines) else "bytes" if shown else "first line"
    return b"\n".join(body.split(b"\n", shown)[:shown]), shown, by


def _page(text: bytes, first: float, total: float, first_line: Callable[[], int], limit: float | None, most: int,
          lines: float, shown: str) -> _Said:
    body, count, by = _cut(text, most, lines)
    notice = ""
    if by == "first line":
        line = _number(first)
        notice = (f"[Line {line} is {_size(first_line())}, exceeds {_size(most)} limit. "
                  f"Use bash: sed -n '{line}p' {shown} | head -c {most}]")
    elif by:
        last = first + count - 1
        cap = f" ({_size(most)} limit)" if by == "bytes" else ""
        notice = (f"\n\n[Showing lines {_number(first)}-{_number(last)} of {_number(total)}{cap}. "
                  f"Use offset={_number(last + 1)} to continue.]")
    elif limit is not None and (end := first - 1 + (min(first - 1 + limit, total) - (first - 1))) < total:
        notice = f"\n\n[{_number(total - end)} more lines in file. Use offset={_number(end + 1)} to continue.]"
    return _said(body + notice.encode(), len(body), first, total)


def _pieces(data: bytes | None, fd: int) -> Iterator[bytes]:
    """The file 64 KB at a time: a regular one up to its size now, as Node reads it."""
    size: float = len(data) if data is not None else os.fstat(fd).st_size
    if data is None and (not size or not stat.S_ISREG(os.fstat(fd).st_mode)):
        size = math.inf
    at = 0
    while at < size:
        end = int(min(at + 65536, size))
        if not (piece := os.pread(fd, end - at, at) if data is None else data[at:end]):
            return
        yield piece
        at += len(piece)


def _slice_index(at: float, count: int) -> int:
    """Where JavaScript's slice cuts ``count`` lines for ``at``."""
    whole = int(min(max(at, -count), count))
    return whole + count if whole < 0 else whole


def read(data: bytes | None, fd: int, offset: float, limit: float, most: int, lines: int, shown: bytes) -> _Said:
    head = os.pread(fd, SNIFF_BYTES, 0) if data is None else data[:SNIFF_BYTES]
    if kind := _image(head):
        return _said(kind, kind=IMAGE)
    if b"\0" in head:
        raise NotText
    start = 0 if math.isnan(offset) or not offset else max(offset - 1, 0)
    many = None if math.isnan(limit) else limit
    if start % 1 == 0 and (many is None or (many % 1 == 0 and many >= 0)):
        at, wanted = int(start), None if many is None else int(many)
    else:
        count = sum(piece.count(b"\n") for piece in _pieces(data, fd)) + 1
        at = _slice_index(start, count)
        wanted = None if many is None else max(0, _slice_index(min(count, start + many), count) - at)
    # Memory does not grow with the file: past what can be shown, lines are only counted.
    kept, line, found = bytearray(), 0, at == 0
    for piece in _pieces(data, fd):
        breaks = piece.count(b"\n")
        if not found and (found := line + breaks >= at):
            kept += piece.split(b"\n", at - line)[-1]
        elif found and len(kept) <= most + 8:
            kept += piece
        line += breaks

    def first_line() -> int:
        """The size of the line at ``at`` as text."""
        size, line, decoder = 0, 0, codecs.getincrementaldecoder("utf-8")("replace")
        for piece in _pieces(data, fd):
            breaks = piece.count(b"\n")
            if line + breaks >= at:
                rest, end, _ = piece.split(b"\n", max(0, at - line))[-1].partition(b"\n")
                size += len(decoder.decode(rest, final=bool(end)).encode())
                if end:
                    return size
            line += breaks
        return size + len(decoder.decode(b"", final=True).encode())

    picked = bytes(kept)
    if wanted is not None and picked.count(b"\n") >= wanted:
        picked = b"\n".join(picked.split(b"\n", wanted)[:wanted])
    picked = picked.decode("utf-8", "replace").encode()
    if start % 1 and _cut(picked, most, lines)[2] == "first line":
        raise Failed('The "string" argument must be of type string or an instance of Buffer or ArrayBuffer. '
                     "Received undefined")
    if start >= line + 1:
        raise Failed(f"Offset {_number(offset)} is beyond end of file ({line + 1} lines total)")
    return _page(picked, start + 1, line + 1, first_line, many, most, lines, shown.decode())


def shorten(body: bytes, first: float, total: float, most: int, shown: bytes) -> _Said:
    return _page(body, first, total, lambda: len(body.partition(b"\n")[0]), None, most, math.inf, shown.decode())


# ------------------------------------------------------------ edit

type _Change = tuple[int, int, str]


def _lf(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _loose(text: str) -> str:
    """The text in plain characters, without the spaces that end a line."""
    return "\n".join([line.rstrip(_SPACE) for line in unicodedata.normalize("NFKC", text).split("\n")]).translate(_PLAIN)


def _apply(text: str, changes: list[_Change], base: int = 0) -> str:
    parts, at = [], 0
    for start, end, new in changes:
        parts += [text[at:start - base], new]
        at = end - base
    return "".join([*parts, text[at:]])


def _widen(text: str, base: str, changes: list[_Change]) -> list[_Change]:
    """Changes found in the loose text, widened to whole lines of the real one,
    which are written back loose."""
    real, lines = ([0, *itertools.accumulate(map(len, re.findall("[^\n]*\n|[^\n]+", each)))] for each in (text, base))
    if len(real) != len(lines):
        raise Failed("Cannot preserve unchanged lines because the base content has a different line count.")
    groups: list[tuple[int, int, list[_Change]]] = []
    for change in changes:
        first = bisect_right(lines, change[0], 1) - 1
        last = max(first, bisect_left(lines, change[1], 1) - 1)
        if last >= len(lines) - 1:
            raise Failed("Replacement range is outside the base content.")
        if groups and first <= groups[-1][1]:
            before = groups.pop()
            groups.append((before[0], max(before[1], last), [*before[2], change]))
        else:
            groups.append((first, last, [change]))
    return [(real[first], real[last + 1], _apply(base[lines[first]:lines[last + 1]], within, lines[first]))
            for first, last, within in groups]


def _apply_to_original(text: str, changes: list[_Change]) -> str:
    """The changes, found in text with plain line breaks, made in the real
    text. New text gets the line breaks of the line it starts on."""
    pairs = [found.start() - before for before, found in enumerate(re.finditer("\r\n", text))]
    out: list[str] = []

    def push(part: str) -> None:
        # A kept \r and a new \n after it would become one line break.
        if part:
            out.extend(["\n", part] if out and out[-1][-1] == "\r" and part[0] == "\n" else [part])

    at = 0
    for start, end, new in changes:
        start, end = (offset + bisect_left(pairs, offset) for offset in (start, end))
        ends = text.find("\n", start)
        ends = text.rfind("\n", 0, start) if ends < 0 else ends
        ending = "\r" if ends < 0 and "\r" in text else "\r\n" if ends > 0 and text[ends - 1] == "\r" else "\n"
        push(text[at:start])
        push(new.replace("\n", ending))
        at = end
    push(text[at:])
    return "".join(out)


def _changes(text: str, edits: list[tuple[str, str]], fuzzy: bool, path: str) -> list[_Change]:
    """Every edit's place, all looked up in the same text. One loose match
    makes all of them loose."""
    one = len(edits) == 1
    loose = functools.cache(_loose) if fuzzy else str
    for index, (old, _) in enumerate(edits):
        if not old:
            raise Failed(f"{'oldText' if one else f'edits[{index}].oldText'} must not be empty in {path}.")
    is_loose = any(old not in text and loose(old) in loose(text) for old, _ in edits)
    base = loose(text) if is_loose else text
    found: list[tuple[_Change, int]] = []
    for index, (old, new) in enumerate(edits):
        plain_old = old
        if (start := base.find(old)) < 0:
            plain_old = loose(old)
            start = loose(base).find(plain_old)
        if start < 0:
            what, name = ("the exact text", "old text") if one else (f"edits[{index}]", "oldText")
            raise Failed(f"Could not find {what} in {path}. "
                         f"The {name} must match exactly including all whitespace and newlines.")
        # JavaScript splits by an empty text into UTF-16 units.
        count = (loose(base).count(loose(old)) if loose(old) else len(loose(base).encode("utf-16-le")) // 2 - 1)
        if count > 1:
            what, name = ("the text", "The text") if one else (f"edits[{index}]", "Each oldText")
            raise Failed(f"Found {count} occurrences of {what} in {path}. "
                         f"{name} must be unique. Please provide more context to make it unique.")
        found.append(((start, start + len(plain_old), new), index))
    found.sort(key=lambda each: each[0][0])
    for ((_, end, _), before), ((start, _, _), index) in itertools.pairwise(found):
        if end > start:
            raise Failed(f"edits[{before}] and edits[{index}] overlap in {path}. "
                         "Merge them into one edit or target disjoint regions.")
    changes = [change for change, _ in found]
    return _widen(text, base, changes) if is_loose else changes


def edit(data: bytes, shown: bytes, texts: list[bytes], fuzzy: bool) -> _Said:
    try:
        raw = data.decode()
    except UnicodeDecodeError:
        raise NotText from None
    text = raw.removeprefix("\ufeff")
    plain, path = _lf(text), shown.decode()
    edits = [_lf(each.decode()) for each in texts]
    changes = _changes(plain, list(zip(edits[::2], edits[1::2], strict=True)), fuzzy, path)
    new = _apply(plain, changes)
    if new == plain:
        why = ("The replacement produced identical content. This might indicate an issue with special characters "
               "or the text not existing as expected." if len(texts) == 2 else
               "The replacements produced identical content.")
        raise Failed(f"No changes made to {path}. {why}")
    return _said(raw[:len(raw) - len(text)] + (new if "\r" not in text else _apply_to_original(text, changes)))
