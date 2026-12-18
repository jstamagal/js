"""Helpers for attaching local files to CLI/REPL user turns."""

from __future__ import annotations

import mimetypes
import os
import shlex
import stat
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from . import clipimage, context_budget, context_window, imagefit, media, messages as msgs
from .config import Config
from .toolkit.fs import detect_visual_mime

STDIN_ATTACHMENT_NAME = "<stdin>"
# A name without a suffix, so image detection goes by the magic bytes alone and
# a text file named `fake.png` is not sent as `image/png`.
_DETECT_NAME = Path("attachment")
_TEXT_SNIFF_BYTES = 4096


def _image_mime(header: bytes) -> str | None:
    """The image mime type ``header`` starts with; None when it is no image."""
    mime = detect_visual_mime(_DETECT_NAME, header)
    return mime if mime and mime.startswith("image/") else None


class AttachmentError(ValueError):
    """Raised when a requested attachment cannot be prepared."""


def with_note(message: dict, note: str) -> dict:
    """``message`` with ``note`` appended to its text."""
    previous = message.get("content") or ""
    return {**message, "content": f"{previous}\n\n{note}" if previous else note}


_DOUBLE_QUOTE_ESCAPES = '\\"$`\n'


def _scan_tokens(line: str, *, quotes_everywhere: bool = True, prefix: str = "@") -> list[tuple[str, int, int]]:
    """Split `line` into shell-word tokens, each returned as (unquoted_text, start,
    end) spanning the token's raw location in `line`. Mirrors shlex.split's posix
    quote and backslash handling (so @"a b.png" and @a\\ b.png both name
    `a b.png`), but never raises.

    With `quotes_everywhere` false (the line has an unbalanced quote, as prose
    like "isn't" does), only a token starting with `@` gets quote and escape
    handling; every other token is a plain run of non-space, so a prose
    apostrophe cannot swallow the rest of the line. An `@` token whose own quote
    is left open is then also taken as plain text."""
    tokens: list[tuple[str, int, int]] = []
    i, n = 0, len(line)
    while i < n:
        while i < n and line[i].isspace():
            i += 1
        if i >= n:
            break
        start = i
        if not quotes_everywhere and not line.startswith(prefix, i):
            while i < n and not line[i].isspace():
                i += 1
            tokens.append((line[start:i], start, i))
            continue
        word = _scan_word(line, start)
        if word is None:  # open quote inside an @token; only when not quotes_everywhere
            while i < n and not line[i].isspace():
                i += 1
            tokens.append((line[start:i], start, i))
            continue
        text, i = word
        tokens.append((text, start, i))
    return tokens


def _scan_word(line: str, i: int) -> tuple[str, int] | None:
    """One posix shell word starting at `i`: (unquoted text, end). None when a
    quote opened in the word is never closed."""
    n = len(line)
    buf: list[str] = []
    while i < n and not line[i].isspace():
        ch = line[i]
        if ch == "\\":
            if i + 1 < n:
                buf.append(line[i + 1])
                i += 2
            else:
                buf.append(ch)
                i += 1
        elif ch == "'":
            end_quote = line.find("'", i + 1)
            if end_quote == -1:
                return None
            buf.append(line[i + 1:end_quote])
            i = end_quote + 1
        elif ch == '"':
            i += 1
            while i < n and line[i] != '"':
                if line[i] == "\\" and i + 1 < n and line[i + 1] in _DOUBLE_QUOTE_ESCAPES:
                    buf.append(line[i + 1])
                    i += 2
                else:
                    buf.append(line[i])
                    i += 1
            if i >= n:
                return None
            i += 1
        else:
            buf.append(ch)
            i += 1
    return "".join(buf), i


def split_repl_attachments(line: str, *, prefix: str = "@") -> tuple[str, list[str]]:
    """Extract prefixed attachment tokens from a REPL line (default: @path).

    Paths with spaces may be shell-quoted as @"path with spaces.png". If no
    attachment token is present, return the original line unchanged. When one
    or more are found, only their token spans are cut from the original text,
    position-aware — everything else (quotes, repeated spaces, punctuation)
    survives byte-for-byte.

    A bare word that names no file (``@all``, ``@nick``) stays in the text.

    Each pasted-image placeholder (`[image #N]`, see `js.clipimage`) in the line
    is an attachment too, after the @path ones; the placeholder stays in the
    text so the model can tell which image the words refer to.

    An unbalanced quote (an apostrophe in ordinary prose like "isn't") makes
    shlex raise; that alone must never drop or mangle an attachment, so then
    only the @tokens get quote handling and the rest splits on whitespace.
    """

    if not prefix:
        return line, clipimage.placeholders(line)
    try:
        shlex.split(line)
    except ValueError:
        tokens = _scan_tokens(line, quotes_everywhere=False, prefix=prefix)
    else:
        tokens = _scan_tokens(line, prefix=prefix)

    attachments: list[str] = []
    spans: list[tuple[int, int]] = []
    for text, start, end in tokens:
        if text.startswith(prefix) and text.strip(prefix) and _names_file(text[len(prefix):]):
            if text[len(prefix):] not in attachments:
                attachments.append(text[len(prefix):])
            spans.append((start, end))

    prompt = line
    for start, end in sorted(spans, reverse=True):
        prompt = prompt[:start] + prompt[end:]
    return prompt, attachments + clipimage.placeholders(prompt)


def _names_file(raw: str) -> bool:
    """Whether ``raw`` after the prefix is a file to attach: one that exists,
    or a path by its shape. A bare word that names no file (``@all``, a nick)
    is part of the text."""
    return any(c in raw for c in "/.~") or raw == "-" or _resolve_path(raw, Path.cwd()).exists()


def build_user_message(
    prompt: str,
    attachments: Iterable[str] | None,
    cfg: Config,
    *,
    cwd: Path | None = None,
    stdin_attachment: bytes | None = None,
    missing_ok: bool = False,
    room: context_window.AttachmentRoom | None = None,
) -> dict:
    """Build one user message with optional file attachments.

    An attached image is a media part (`js.media`) in the message's
    ``media``; the model gets it after the text. The same message is what the
    model gets on every turn and what the session keeps. With
    ``missing_ok`` a file that does not exist becomes a note in the text, not
    an error. The message fills at most ``room``, by default the room
    `context_window.attachment_room` gives a fresh context: a text file that
    fits goes whole, one past the room left is cut there and the operator is
    told. Text files above ``ATTACHMENT_INLINE_MAX`` become path references.
    """

    paths = list(attachments or [])
    room = context_window.attachment_room(cfg) if room is None else room
    left = room.tokens - context_budget.estimate_message_tokens(
        {"role": "user", "content": prompt}, chars_per_token=room.chars_per_token)
    text_blocks: list[str] = []
    file_parts: list[dict] = []
    if prompt:
        text_blocks.append(prompt)

    for raw_path in paths:
        prepared = _prepare_attachment(
            raw_path,
            cfg,
            cwd=cwd,
            stdin_attachment=stdin_attachment if raw_path == "-" else None,
            missing_ok=missing_ok,
            # Less the token of the blank line that joins it to the text before.
            room=_Room(room, max(0, left - 1)),
        )
        left -= prepared.tokens + 1
        text_blocks.append(prepared.text)
        if prepared.file_part is not None:
            file_parts.append(prepared.file_part)

    text = "\n\n".join(block for block in text_blocks if block)
    if not text and not file_parts:
        raise AttachmentError(msgs.PROMPT_EMPTY.said())

    if file_parts:
        return {"role": "user", "content": text, media.MEDIA_KEY: file_parts}
    return {"role": "user", "content": text}


@dataclass(frozen=True)
class _Room:
    """The tokens ``left`` for one attachment in the message's ``whole`` room."""

    whole: context_window.AttachmentRoom
    left: int

    def cost(self, text: str) -> int:
        return context_budget.estimate_text_tokens(text, chars_per_token=self.whole.chars_per_token)


@dataclass(frozen=True)
class _PreparedAttachment:
    text: str
    file_part: dict | None = None
    # Tokens the attachment takes from the message's room.
    tokens: int = 0


def _note(text: str, room: _Room) -> _PreparedAttachment:
    return _PreparedAttachment(text, tokens=room.cost(text))


def _prepare_attachment(
    raw_path: str,
    cfg: Config,
    *,
    cwd: Path | None,
    stdin_attachment: bytes | None,
    missing_ok: bool = False,
    room: _Room,
) -> _PreparedAttachment:
    if raw_path == "-":
        if stdin_attachment is None:
            raise AttachmentError(msgs.STDIN_ATTACHMENT_NOT_PIPED.said())
        return _prepare_bytes(STDIN_ATTACHMENT_NAME, Path(STDIN_ATTACHMENT_NAME), stdin_attachment, cfg, room=room)
    pasted = clipimage.lookup(raw_path)
    if pasted is not None:
        return _prepare_bytes(raw_path, Path(raw_path), pasted, cfg, room=room)

    path = _resolve_path(raw_path, cwd or Path.cwd())
    try:
        info = path.stat()
    except OSError as exc:
        if not missing_ok:
            raise AttachmentError(msgs.ATTACHMENT_NOT_FOUND.said(path=raw_path)) from exc
        msgs.warn(msgs.ATTACHMENT_NOT_FOUND, path=raw_path)
        return _note(f'[Attachment {raw_path} not found: nothing was attached.]', room)
    if stat.S_ISDIR(info.st_mode):
        # A directory is a place the user points at, not content to inline.
        return _note(f'[User referred to directory {path}]', room)
    if not stat.S_ISREG(info.st_mode):
        raise AttachmentError(msgs.ATTACHMENT_NOT_A_FILE.said(path=path))
    try:
        with open(path, "rb", opener=lambda name, flags: os.open(name, flags | os.O_NONBLOCK)) as fh:
            opened = os.fstat(fh.fileno())
            if not stat.S_ISREG(opened.st_mode):
                raise AttachmentError(msgs.ATTACHMENT_NOT_A_FILE.said(path=path))
            header = fh.read(16)
            if mime := _image_mime(header):
                data = header + fh.read()
                return _prepare_image(str(path), mime, len(data), data, cfg, room)
            inline_max = cfg.attachment_inline_max
            if opened.st_size > inline_max:
                header += fh.read(_TEXT_SNIFF_BYTES - len(header))
                if _looks_text(header):
                    return _reference_attachment(path, opened.st_size, inline_max, room)
            # One byte beyond the inline cap catches growth since open; a
            # binary file is only sniffed, never inlined.
            data = header + fh.read(max(0, inline_max + 1 - len(header)))
            if len(data) > inline_max and _looks_text(data[:_TEXT_SNIFF_BYTES]):
                return _reference_attachment(path, max(len(data), os.fstat(fh.fileno()).st_size), inline_max, room)
    except OSError as exc:
        raise AttachmentError(msgs.ATTACHMENT_UNREADABLE.said(path=path, error=exc)) from exc
    return _prepare_bytes(str(path), path, data, cfg, total_size=opened.st_size, room=room)


def _reference_attachment(path: Path, size: int, cap: int, room: _Room) -> _PreparedAttachment:
    msgs.warn(msgs.ATTACHMENT_REFERENCED, path=path, size=size, cap=cap)
    return _note(
        f"Referenced file: {path} ({size} bytes). Its contents exceed the inline attachment budget. "
        "Use available file tools to read the relevant portions, or ask the user for an excerpt "
        "if you cannot access the file.",
        room,
    )


def _prepare_bytes(
    display_path: str,
    path: Path,
    data: bytes,
    cfg: Config,
    *,
    total_size: int | None = None,
    room: _Room,
) -> _PreparedAttachment:
    size = len(data) if total_size is None else total_size
    mime = _image_mime(data[:16])
    if mime:
        return _prepare_image(display_path, mime, size, data, cfg, room)

    if _looks_text(data):
        whole = _format_text_attachment(display_path, data.decode("utf-8", errors="replace"), size, None)
        need = room.cost(whole)
        if need <= room.left:
            return _PreparedAttachment(whole, tokens=need)
        kept = _longest_fitting(display_path, data, size, room)
        text = _format_text_attachment(display_path, kept.decode("utf-8", errors="replace"), size, len(kept))
        msgs.warn(msgs.ATTACHMENT_TRUNCATED, path=display_path, kept=len(kept), size=size, need=need,
                  left=room.left, used=room.whole.used, limit=room.whole.limit)
        return _PreparedAttachment(text, tokens=room.cost(text))

    guessed, _ = mimetypes.guess_type(str(path))
    file_type = guessed or "application/octet-stream"
    return _note(
        f'ATTACHED_BINARY_FILE {display_path} type={file_type} size={size} bytes (content not inlined)', room)


def _longest_fitting(display_path: str, data: bytes, size: int, room: _Room) -> bytes:
    """The longest head of ``data``, cut on a character boundary, whose
    attachment text fits ``room``; empty when not even its header does. The
    estimate never counts fewer tokens for more text, so a bisection finds it.
    It counts a token at least every ``chars_per_token`` characters, and a
    character is at most four bytes, which bounds the search."""

    def head(n: int) -> bytes:
        return _strip_incomplete_utf8_tail(data[:n])

    def fits(n: int) -> bool:
        kept = head(n)
        text = _format_text_attachment(display_path, kept.decode("utf-8", errors="replace"), size, len(kept))
        return room.cost(text) <= room.left

    low, high = 0, min(len(data), int(room.left * room.whole.chars_per_token * 4) + 4)
    while low < high:
        middle = (low + high + 1) // 2
        if fits(middle):
            low = middle
        else:
            high = middle - 1
    return head(low)


def _prepare_image(display_path: str, mime: str, size: int, data: bytes, cfg: Config,
                   room: _Room) -> _PreparedAttachment:
    stub = f'VISUAL_FILE {display_path} mime={mime} size={size} bytes'
    if not getattr(cfg, "vision_enabled", False):
        return _note(f'{stub} (vision disabled; image bytes not sent)', room)
    fitted = imagefit.fit(data, mime)
    if fitted is not None and fitted.changed:
        stub, data, mime = f"{stub} {fitted.note}", fitted.data, fitted.mime
    # An image is never cut: it takes its tokens from the room and goes whole.
    return _PreparedAttachment(stub, media.store(data, mime),
                               tokens=room.cost(stub) + context_budget.media_tokens(mime, len(data)))


def _resolve_path(raw_path: str, cwd: Path) -> Path:
    path = Path(os.path.expanduser(raw_path))
    if not path.is_absolute():
        path = cwd / path
    return path.resolve()


def _strip_incomplete_utf8_tail(data: bytes) -> bytes:
    """Drop a partial multibyte UTF-8 sequence left dangling at the end of a
    byte-limited read, so a codepoint split across the read boundary doesn't make
    valid UTF-8 look like binary."""
    for back in range(1, 4):
        if back > len(data):
            break
        b = data[-back]
        if b < 0x80:            # plain ascii tail byte, nothing in progress
            break
        if b >= 0xC0:           # lead byte: it starts an N-byte sequence
            need = 4 if b >= 0xF0 else 3 if b >= 0xE0 else 2
            return data[: -back] if back < need else data
    return data


def _looks_text(data: bytes) -> bool:
    if b"\x00" in data:
        return False
    try:
        _strip_incomplete_utf8_tail(data).decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def _format_text_attachment(display_path: str, text: str, size: int, kept: int | None) -> str:
    """The attachment's text: a header naming the file, then its text fenced.
    ``kept`` is the bytes of a file that was cut; None when it goes whole."""
    fence = _fence_for(text)
    header = f'Attached file: {display_path} ({size} bytes)'
    if kept is not None:
        header += f' [cut to its first {kept} bytes: the rest did not fit in the context window]'
    return f'{header}\n{fence}\n{text}\n{fence}'


def _fence_for(text: str) -> str:
    fence = "```"
    while fence in text:
        fence += "`"
    return fence
