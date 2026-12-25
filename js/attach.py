"""Helpers for attaching local files to CLI/REPL user turns."""

from __future__ import annotations

import bisect
import itertools
import mimetypes
import os
import re
import stat
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

from . import context_budget, context_window, imagefit, jail, media, messages as msgs, pastes
from .capped_process import utf8_end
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


class AttachmentError(msgs.AskedWrong):
    """Raised when a requested attachment cannot be prepared."""


@dataclass(frozen=True)
class Text:
    """Words that go in the message where they stand among its attachments
    (a numbered `-pN`), whole."""

    text: str


def with_note(message: dict, note: str) -> dict:
    """``message`` with ``note`` appended to its text."""
    previous = message.get("content") or ""
    return {**message, "content": f"{previous}\n\n{note}" if previous else note}


def split_repl_attachments(line: str) -> tuple[str, list[str]]:
    """Extract the @path attachment tokens from a REPL line.

    A token is the @ at the start of a word, then a path: quoted
    (@"path with spaces.png", or the quote before the @) or up to the
    next space (a backslash keeps a space in it). Any other quote in the line
    is prose. Only the tokens' spans
    are cut from the original text; everything else (quotes, repeated spaces,
    punctuation) survives byte-for-byte.

    A word that names no existing file (``@all``, a nick, a decorator like
    ``@pytest.mark.parametrize(``, a mistyped path) stays in the text as it
    was typed; the operator is told when it had a path's shape.

    Each pasted image in the line (`js.pastes`) is an attachment too, after
    the @path ones; its label, `[image #N]`, takes its place in the text so
    the model can tell which image the words refer to.
    """
    attachments: list[str] = []

    def attached(match: re.Match[str]) -> str:
        quoted, raw = match["quoted"], match["bare"] or ""
        name = quoted or _ESCAPED.sub(r"\1", raw)
        rest = ""
        if quoted is None and not _names_file(name):
            # Prose punctuation after the name (`see @notes.md, then`) stays in the text.
            bare = raw.rstrip(_TRAILING)
            name, rest = _ESCAPED.sub(r"\1", bare) or name, raw[len(bare):]
        if not _names_file(name):
            if _path_shaped(name):
                msgs.warn(msgs.ATTACHMENT_LEFT_AS_TEXT, word="@" + name)
            return match[0]
        if name not in attachments:
            attachments.append(name)
        return rest

    token = r"""(?<!\S)(?:(?:@(["'])|(["'])@)(?P<quoted>.+?)(?:\1|\2)|@(?P<bare>(?:\\.|\S)+))"""
    prompt = re.sub(token, attached, line)
    return pastes.shown(prompt), attachments + _images(prompt)


def _images(line: str) -> list[str]:
    """The pasted images in ``line``, in order, each once."""
    return list(dict.fromkeys(part for part in pastes.parts(line) if isinstance(part, pastes.Image)))


def typed_line(message: dict, typed: str) -> str:
    """``typed``, what the user typed as ``message``, as the input line takes
    it: each pasted image it names is one again."""
    named = [(label, int(stub[1])) for label in dict.fromkeys(pastes.image_labels(typed))
             if (stub := re.search(rf"VISUAL_FILE {re.escape(label)} mime=\S+ size=(\d+) ", message["content"]))]
    if not named:
        return typed
    # A message lists its pasted images after its @path ones, and with vision
    # off none at all.
    stored = [media.load(part) for part in (message.get(media.MEDIA_KEY) or ())[-len(named):] if media.is_part(part)]
    for (label, size), data in itertools.zip_longest(named, stored):
        if image := pastes.kept_image(label, size, data) or data and pastes.keep_image(data):
            typed = typed.replace(label, image)
    return typed


def _names_file(raw: str) -> bool:
    """Whether ``raw`` after the @ names a file or directory that exists."""
    try:
        return _resolve_path(raw, Path.cwd()).exists()
    except (OSError, RuntimeError, ValueError):
        return False


_ESCAPED = re.compile(r"\\(.)")
# What prose puts after a word: never the end of a name someone attaches.
_TRAILING = ",.;:!?)]}'\""


def _path_shaped(raw: str) -> bool:
    """Whether ``raw`` reads as a path someone meant to attach: path characters
    only, with a directory or a file suffix."""
    return bool(re.fullmatch(r"[\w~./ +-]+", raw)) and ("/" in raw or bool(re.search(r"\.\w{1,5}$", raw)))


def build_user_message(
    prompt: str,
    attachments: Iterable[str | Text] | None,
    cfg: Config,
    *,
    cwd: Path | None = None,
    stdin_attachment: bytes | None = None,
    missing_ok: bool = False,
    room: Callable[[], context_window.AttachmentRoom] | None = None,
    reference_over: int | None = None,
) -> dict:
    """Build one user message with optional file attachments.

    An attached image is a media part (`js.media`) in the message's
    ``media``; the model gets it after the text. The same message is what the
    model gets on every turn and what the session keeps. With
    ``missing_ok`` a file that does not exist becomes a note in the text, not
    an error. With attachments the message fills at most what ``room`` returns,
    by default the room `context_window.attachment_room` gives a fresh context: a text file that
    fits goes whole, one past the room left is cut there and the operator is
    told. A `Text` among the attachments goes in where it stands, whole.
    With ``reference_over`` (the REPL's `ATTACHMENT_INLINE_MAX`), a disk text
    file larger than that many bytes is referenced by path and size instead;
    a one-shot run gives none, so its files always go in.
    """

    text_blocks = [prompt]
    file_parts: list[dict] = []
    if attachments := list(attachments or ()):
        whole = context_window.attachment_room(cfg) if room is None else room()
        left = whole.tokens - context_budget.estimate_message_tokens(
            {"role": "user", "content": prompt}, chars_per_token=whole.chars_per_token)

    for raw_path in attachments:
        if isinstance(raw_path, Text):
            if raw_path.text:
                text_blocks.append(raw_path.text)
                left -= context_budget.estimate_text_tokens(
                    raw_path.text, chars_per_token=whole.chars_per_token) + 1
            continue
        prepared = _prepare_attachment(
            raw_path,
            cfg,
            cwd=cwd,
            stdin_attachment=stdin_attachment if raw_path == "-" else None,
            missing_ok=missing_ok,
            # Less the token of the blank line that joins it to the text before.
            room=_Room(whole, max(0, left - 1)),
            reference_over=reference_over,
        )
        left -= prepared.tokens + 1
        text_blocks.append(prepared.text)
        if prepared.file_part is not None:
            file_parts.append(prepared.file_part)

    text = "\n\n".join(block for block in text_blocks if block)
    if not text and not file_parts:
        raise AttachmentError(msgs.PROMPT_EMPTY.said())

    return {"role": "user", "content": text, **({media.MEDIA_KEY: file_parts} if file_parts else {})}


@dataclass(frozen=True)
class _Room:
    """The tokens ``left`` for one attachment in the message's ``whole`` room."""

    whole: context_window.AttachmentRoom
    left: int

    def cost(self, text: str) -> int:
        return context_budget.estimate_text_tokens(text, chars_per_token=self.whole.chars_per_token)

    def most_bytes(self) -> int:
        """More bytes than ``left`` tokens of text can hold: a token is counted
        at least every ``chars_per_token`` characters, a character is at most
        four bytes."""
        return int(self.left * self.whole.chars_per_token * 4) + 4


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
    reference_over: int | None = None,
) -> _PreparedAttachment:
    if raw_path == "-":
        if stdin_attachment is None:
            raise AttachmentError(msgs.STDIN_ATTACHMENT_NOT_PIPED.said())
        return _prepare_bytes(STDIN_ATTACHMENT_NAME, Path(STDIN_ATTACHMENT_NAME), stdin_attachment, cfg, room=room)
    if isinstance(raw_path, pastes.Image):
        return _prepare_bytes(raw_path, Path(raw_path), raw_path.content, cfg, room=room)

    try:
        path = _resolve_path(raw_path, cwd or Path.cwd())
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
        with open(path, "rb", opener=lambda _name, flags: jail.opener(path, flags | os.O_NONBLOCK)) as fh:
            opened = os.fstat(fh.fileno())
            if not stat.S_ISREG(opened.st_mode):
                raise AttachmentError(msgs.ATTACHMENT_NOT_A_FILE.said(path=path))
            header = fh.read(16)
            if mime := _image_mime(header):
                data = header + fh.read()
                return _prepare_image(str(path), mime, len(data), data, cfg, room)
            # A binary file is only sniffed, never read whole.
            data = header + fh.read(_TEXT_SNIFF_BYTES - len(header))
            if reference_over is not None and opened.st_size > reference_over and _looks_text(data):
                return _reference_attachment(path, opened.st_size, reference_over, room)
            if _looks_text(data):
                # As much as the room could hold, and a byte more to tell a cut.
                data += fh.read(max(0, room.most_bytes() + 1 - len(data)))
            size = max(opened.st_size, len(data))
    except OSError as exc:
        raise AttachmentError(msgs.ATTACHMENT_UNREADABLE.said(path=path, error=exc)) from exc
    return _prepare_bytes(str(path), path, data, cfg, total_size=size, room=room)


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
        if need <= room.left and len(data) >= size:
            return _PreparedAttachment(whole, tokens=need)
        # A file read only in part needs about its whole size.
        need = max(need, room.left + 1, int(size / room.whole.chars_per_token))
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
        return data[:utf8_end(data[:n])]

    def cost(n: int) -> int:
        kept = head(n)
        return room.cost(_format_text_attachment(
            display_path, kept.decode("utf-8", errors="replace"), size, len(kept)))

    lengths = range(1, min(len(data), room.most_bytes()) + 1)
    return head(bisect.bisect_right(lengths, room.left, key=cost))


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
    return path.resolve() if jail.active() is None else jail.named(path)


def _looks_text(data: bytes) -> bool:
    if b"\x00" in data:
        return False
    try:
        data[:utf8_end(data)].decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def _format_text_attachment(display_path: str, text: str, size: int, kept: int | None) -> str:
    """The attachment's text: a header naming the file, then its text fenced.
    ``kept`` is the bytes of a file that was cut; None when it goes whole."""
    header = f'Attached file: {display_path} ({size} bytes)'
    if kept is not None:
        header += f' [cut to its first {kept} bytes: the rest did not fit in the context window]'
    return f'{header}\n{fenced(text)}'


def fenced(text: str) -> str:
    """``text`` as a code block, in a fence longer than any in it."""
    fence = "```"
    while fence in text:
        fence += "`"
    return f"{fence}\n{text}\n{fence}"
