"""The file tools. Pi's rules (`pi_text`) say where a path leads, which lines
a read shows, what an edit makes of a file and what the model is told. Here the
files are opened as the jail allows, checked against what the model has seen of
them, and saved."""

from __future__ import annotations

import contextlib
import difflib
import errno
import functools
import io
import math
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import TYPE_CHECKING

from .. import imagefit, jail, paranoid
from ..capped_process import run_capped
from ..media import IMAGE_RESULT_PREFIX
from . import file_bytes
from .core import Output, Page, ToolContext, ToolOutput, view as _view
from .reads import shared_prefix, shared_suffix

if TYPE_CHECKING:
    from . import pi_text

# What pdftotext sees of the environment under PARANOID_MODE on.
_PDF_ENV = ("PATH", "HOME", "USER", "LANG", "LC_ALL", "TERM", "PWD", "SHELL")
_PDF_TIMEOUT = 300
# How far into a file named .pdf its header may start.
_PDF_HEADER_WITHIN = 1024

_IMAGE_MIME_BY_EXT = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}


def _in_pi_words[**Asked, Said](handler: Callable[Asked, Said]) -> Callable[Asked, Said | str]:
    """A file tool: what stops ``handler`` is its ERROR."""

    @functools.wraps(handler)
    def tool(*args: Asked.args, **kwargs: Asked.kwargs) -> Said | str:
        from . import pi_text

        try:
            return handler(*args, **kwargs)
        except pi_text.Failed as exc:
            return f"ERROR: {exc}"

    return tool


def _failed(error: Exception, call: str, path: str = "") -> pi_text.Failed:
    """``error``, met in the system call ``call`` on ``path``, in Pi's words.
    A loop of links is a RuntimeError before Python 3.13."""
    from . import pi_text

    number = getattr(error, "errno", errno.ELOOP)
    return pi_text.Failed(pi_text.fault(number, call, path) if number else str(error))


def _check_real_path(context: ToolContext, absolute: str) -> None:
    """Pi looks up the real path of a file it is to change, and stops when it
    learns neither that nor that there is none."""
    try:
        os.path.realpath(context.resolve_path(absolute, write=True, follow=False), strict=True)
    except OSError as exc:
        if exc.errno not in (errno.ENOENT, errno.ENOTDIR):
            raise _failed(exc, "realpath", absolute) from exc


@contextlib.contextmanager
def _opened(context: ToolContext, path: str, *, to_edit: bool = False) -> Iterator[tuple[str, Path, int]]:
    """The file ``path`` leads to, open for reading: its path as messages
    spell it, its real path and the descriptor. A path that names nothing as
    it is written is tried as macOS may have saved it."""
    from . import pi_text

    places = pi_text.places(str(context.cwd), path)
    shown, absolute = places[0]
    call = "access"
    try:
        if len(places) > 1:
            call = "lstat"
            for shown, absolute in places:
                with contextlib.suppress(FileNotFoundError):
                    os.lstat(context.resolve_path(absolute, follow=False))
                    call = "access"
                    break
            else:
                shown, absolute = places[0]
                raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT))
        target = context.resolve_path(absolute, write=to_edit)
        if to_edit and target.exists() and not os.access(target, os.W_OK):
            raise PermissionError(errno.EACCES, os.strerror(errno.EACCES))
        fd = file_bytes.open_regular(target)
    except IsADirectoryError as exc:
        raise _failed(exc, "read") from exc
    except (OSError, RuntimeError) as exc:
        failed = _failed(exc, call, absolute)
        if to_edit and (code := str(failed).partition(":")[0]).isupper():
            _check_real_path(context, places[0][1])
            failed = pi_text.Failed(f"Could not edit file: {shown}. Error code: {code}.")
        raise failed from exc
    try:
        yield shown, target, fd
    except OSError as exc:
        raise _failed(exc, "read") from exc
    finally:
        os.close(fd)


def _page_bytes(context: ToolContext, page: int) -> int:
    """Bytes of a file one read shows: a ``page``, or what is left of one under
    a smaller TOOL_RESULT_INLINE_MAX or TOOL_RESULT_MAX."""
    for cap in (context.max_tool_result_inline_bytes, context.max_tool_result_bytes):
        if 0 < cap < page:
            page = cap
    return page


@_in_pi_words
def read(path: str, offset: float | None = None, limit: float | None = None, *, context: ToolContext) -> str:
    from . import pi_text

    most = _page_bytes(context, pi_text.PAGE_BYTES)
    with _opened(context, path) as (shown, target, fd):
        # A file over FILE_BYTES_MAX is never held whole, so js does not
        # notice when it changes.
        data = file_bytes.read_whole(fd, context.max_file_bytes)
        head = os.pread(fd, _PDF_HEADER_WITHIN, 0) if data is None else data[:_PDF_HEADER_WITHIN]
        named = target.suffix.lower()
        is_pdf = head.startswith(b"%PDF-") or (named == ".pdf" and b"%PDF-" in head)
        source = _pdf_text(target, shown, context) if is_pdf else fd if data is None else data
        # Lines of the source before the one a read without an offset starts at.
        before = 0
        if named == ".ipynb" and data is not None:
            json_lines = data.count(b"\n") + 1
            if (offset or 0) > json_lines or (offset is None and limit is None):
                from . import notebook

                if (cells := notebook.cells(data, shown, context.notebook_output_lines, json_lines)) is not None:
                    source, before = b"\n" * json_lines + pi_text.utf8(cells), json_lines
        try:
            page = pi_text.read(source, offset or before + 1, limit, shown, most, max(1, context.max_read_lines))
        except pi_text.NotText:
            raise pi_text.Failed(f"{shown} is a binary file, which read cannot show; "
                                 "inspect it with a shell command.") from None
        if isinstance(page, str):
            data = file_bytes.read_regular_bytes(target) if data is None else data
            context.reads.saw(target, data)
            return _image(target, page, shown, data, context)
        page = page.within(most + pi_text.NOTICE_BYTES)
    if before:
        page.read_as = notebook.joined
    else:
        start = int(page.first)
        _view(path=str(target), start_line=start, end_line=start + len(page.lines) - 1,
              total_lines=int(page.total), lines=page.lines)
    if data is None:
        return Page(page)

    def lines_seen(page: pi_text.Page) -> tuple[float, float]:
        """The first and the last line of the file that ``page`` shows; a part
        of a PDF's text or of cells shows none."""
        if page.first == before + 1 and not page.notice:
            return 1, math.inf
        if is_pdf or before:
            return 0, 0
        return page.first, page.first + len(page.lines) - 1 if page.notice else math.inf

    if before_it := context.reads.saw(target, data, *lines_seen(page)):
        page.cut = lambda shorter: context.reads.saw_less(target, data, *lines_seen(shorter), before_it)
    return Page(page)


def _pdf_text(path: Path, shown: str, context: ToolContext) -> bytes:
    """The text of a PDF, which is then read as a text file is."""
    from . import pi_text

    env = paranoid.tool_environment(context, _PDF_ENV)
    try:
        done = run_capped(["pdftotext", str(path), "-"], context, timeout=_PDF_TIMEOUT, cwd=str(context.cwd),
                          env=env, cap=context.max_file_bytes)
    except FileNotFoundError:
        detail = "command not found: pdftotext"
    except subprocess.TimeoutExpired:
        detail = f"timed out after {_PDF_TIMEOUT}s"
    except OSError as exc:
        detail = str(exc)
    else:
        if done.stdout_truncated:
            return done.stdout + (f"\n[The PDF has more text than FILE_BYTES_MAX ({context.max_file_bytes} bytes); "
                                  "pdftotext -f PAGE -l PAGE in a shell gives any pages of it.]").encode()
        if done.returncode == 0 and done.stdout.strip():
            return done.stdout
        detail = done.stderr.decode("utf-8", "replace").strip() or "no extractable text"
    raise pi_text.Failed(f"pdftotext failed for {shown}: {detail}")


def _image(target: Path, mime: str, shown: str, data: bytes, context: ToolContext) -> str:
    """What a read of an image gives: its name, and for a model that sees the
    marker the model client sends the image by."""
    if not context.vision_enabled:
        return f"Read image file {shown} [{mime}]\n[Image omitted: the selected model does not support image input.]"
    notes = []
    if mime == "image/bmp":
        # No provider takes this one.
        try:
            from PIL import Image

            with Image.open(io.BytesIO(data)) as image:
                image.save(converted := io.BytesIO(), format="PNG")
        except (ImportError, OSError, ValueError):
            return f"Read image file {shown} [{mime}]\n[Image omitted: could not be converted to a supported inline image format.]"
        data, mime = converted.getvalue(), "image/png"
        notes.append("[Image converted from image/bmp to image/png.]")
    fitted = imagefit.fit(data, mime)
    if fitted is not None:
        if notes or fitted.changed or "\t" in str(target):
            target = imagefit.stored(fitted)
        mime = fitted.mime
        notes += [fitted.note] if fitted.note else []
    elif "PIL.Image" in sys.modules or len(data) > imagefit.MAX_BYTES or "\t" in str(target):
        # Pillow is there and cannot read it, so no provider can either; or it
        # is not there (Termux) and the image is too large to go as it is.
        return f"Read image file {shown} [{mime}]\n[Image omitted: could not be resized below the inline image size limit.]"
    return Output(f"{IMAGE_RESULT_PREFIX}{target}\t{mime}\t" + "\n".join([f"Read image file {shown} [{mime}]", *notes]))


def _check_unchanged(context: ToolContext, target: Path, now: bytes, action: str,
                     unless: Callable[[], bool] = lambda: False) -> bool:
    """Refuse to ``action`` a file that holds something else, ``now``, than
    when the model last saw it, and hand the model what changed. With that it
    has seen the file as it is, so a second try goes through. False when it
    has not and ``unless`` lets the call go on."""
    from . import pi_text

    seen = context.reads.as_seen(target)
    if seen is None or (seen[0] == file_bytes.hash_bytes(now) if seen[1] is None else seen[1] == now):
        return True
    if unless():
        return False
    context.reads.saw(target, now)
    how = "Read it again, then retry if you still want"
    try:
        before, after = (None if seen[1] is None else seen[1].decode()), now.decode()
    except UnicodeDecodeError:
        before = None
    if before is not None:
        changes = _changed_lines(before, after)
        diff = _render_diff(*changes, f"{target} (as read)", f"{target} (now)")
        if len(diff.encode()) <= _page_bytes(context, pi_text.PAGE_BYTES) // 2:
            how = f"Diff from what you read to what is there now:\n{diff}Retry if you still want"
        else:
            first, _, _, matcher = changes
            spans = ", ".join(str(first + start + 1) if stop - start == 1 else f"{first + start + 1}-{first + stop}"
                              for tag, _, _, start, stop in matcher.get_opcodes() if tag != "equal" and stop > start)
            how = ("The diff is too large to show; " + (f"the changed lines are now {spans}. Read those"
                   if spans else "lines were only removed. Read the file again") + ", then retry if you still want")
    raise pi_text.Failed(f"{target} changed on disk since it was read; nothing was written. {how} to {action}.")


def _save(context: ToolContext, target: Path, absolute: str, data: bytes) -> None:
    """Put ``data`` in the file ``target``, which ``absolute`` leads to, and
    make its folders when they are not there."""
    context.changed(target)
    with contextlib.suppress(OSError):
        target.write_bytes(data)
        return
    _check_real_path(context, absolute)
    folder = context.resolve_path(os.path.dirname(absolute), write=True, follow=False)
    try:
        folder.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        at = str(exc.filename or folder)
        if exc.errno == errno.EEXIST and not os.path.exists(at):
            # A link that leads nowhere.
            exc = OSError(errno.ENOENT if at == str(folder) else errno.ENOTDIR, "")
        raise _failed(exc, "mkdir", at) from exc
    try:
        target.write_bytes(data)
    except OSError as exc:
        # An error of the write itself, such as a full disk, names no file.
        raise (_failed(exc, "open", absolute) if exc.filename else _failed(exc, "write")) from exc


def _as_kept(before: str, content: str) -> str:
    """``content`` with the BOM and the line endings of the text it replaces."""
    if before.startswith("\ufeff") and not content.startswith("\ufeff"):
        content = f"\ufeff{content}"
    if "\r" not in before:
        return content.replace("\r\n", "\n") if "\r" in content and "\n" in before else content
    content = file_bytes.lf(content)
    if before.count("\r") == before.count("\n") == before.count("\r\n"):
        return content.replace("\n", "\r\n")
    old, new = file_bytes.lf(before).split("\n"), content.split("\n")
    ends, kept = re.findall("\r\n|\r|\n", before), list[str]()
    for _, i1, i2, j1, j2 in difflib.SequenceMatcher(None, old, new).get_opcodes():
        # A line that is new ends as the one before it.
        kept += [ends[max(0, min(i1 + at, i2 - 1, len(ends) - 1))] for at in range(j2 - j1)]
    return "".join(map(str.__add__, new[:-1], kept)) + new[-1]


@_in_pi_words
def write(path: str, content: str, *, context: ToolContext) -> str:
    from . import pi_text

    absolute = pi_text.places(str(context.cwd), path)[0][1]
    before = None
    try:
        target = context.resolve_path(absolute, write=True)
        old = file_bytes.read_regular_bytes(target)
    except (OSError, RuntimeError) as exc:
        if not getattr(exc, "errno", None):
            raise _failed(exc, "realpath", absolute) from exc
        # Saving says what is wrong, if anything: a file may be written and not read.
    else:
        _check_unchanged(context, target, old, "overwrite it")
        try:
            before = old.decode()
        except UnicodeDecodeError:
            before = old.decode("utf-8", "replace")
        else:
            content = _as_kept(before, content)
    data = pi_text.utf8(content)
    _save(context, target, absolute, data)
    context.reads.saw(target, data)
    _view(path=str(target), before=before, after=content, bytes=len(data))
    return f"Successfully wrote to {path}"


@_in_pi_words
def edit(path: str, edits: list[dict[str, str]], *, context: ToolContext) -> ToolOutput | str:
    from . import pi_text

    if not edits:
        raise pi_text.Failed("Edit tool input is invalid. edits must contain at least one replacement.")
    with _opened(context, path, to_edit=True) as (shown, target, fd):
        old = file_bytes.read_open(fd)
    try:
        if b"\0" in old[:pi_text.SNIFF_BYTES]:
            raise pi_text.NotText
        before = old.decode()
        pairs = [(each["oldText"], each["newText"]) for each in edits]
        # Text this long that is there exactly tells that the model knows it,
        # and any does when js could name no change for it to look at.
        known = _check_unchanged(context, target, old, "edit it", lambda: all(
            file_bytes.lf(text) in file_bytes.lf(before) and (
                len(text) >= context.edit_read_bypass_characters or context.reads.read_in_part(target, old))
            for text, _ in pairs))
        new = pi_text.edit(old, pairs, shown, context.edit_fuzzy)
    except (pi_text.NotText, UnicodeDecodeError):
        raise pi_text.Failed(f"{shown} is not UTF-8 text, and an edit would damage it; "
                             "nothing was written.") from None
    _save(context, target, str(target), new)
    # A change that was let pass is still unseen, whatever the lines of the edit.
    context.reads.saw(target, new, *(() if known else (0, 0)))
    after = new.decode()
    _view(path=str(target), before=before, after=after, edits=len(edits), replacements=len(edits))
    said = f"Successfully replaced {len(edits)} block(s) in {shown}."
    return ToolOutput(said, f"{said}\n{unified_diff(before, after, str(target), str(target))}", told=True)


def detect_visual_mime(path: Path, header: bytes) -> str | None:
    suffix_mime = _IMAGE_MIME_BY_EXT.get(path.suffix.lower())
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if header.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if header.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if header.startswith(b"RIFF") and header[8:12] == b"WEBP":
        return "image/webp"
    if suffix_mime:
        return suffix_mime
    if header.startswith(b"%PDF-") or path.suffix.lower() == ".pdf":
        return "application/pdf"
    return None


def image_marker(path: Path, mime: str, size: int, data: bytes) -> str:
    """The marker the model client sends ``path``'s image ``data`` by. An
    image over imagefit's limits is sent as its fitted copy, and the text
    says what changed."""
    stub = f"VISUAL_FILE {path} mime={mime} size={size} bytes"
    fitted = imagefit.fit(data, mime)
    if fitted is None or not fitted.changed:
        return f"{IMAGE_RESULT_PREFIX}{path}\t{mime}\t{stub}"
    return f"{IMAGE_RESULT_PREFIX}{imagefit.stored(fitted)}\t{fitted.mime}\t{stub} {fitted.note}"


def remove(path: str, context: ToolContext | None = None) -> str:
    assert context is not None
    target = context.resolve_path(path, write=True, follow=False)
    if not target.exists() and not target.is_symlink():
        return f"ERROR: no such path: {target}"
    context.changed(target)
    try:
        with jail.pinned(target) as at:
            if at.is_dir() and not at.is_symlink():
                shutil.rmtree(at)
            else:
                at.unlink()
    except OSError as exc:
        return f"ERROR: {exc}"
    _view(path=str(target))
    return f"removed {target}"


def _changed_lines(old: str, new: str) -> tuple[int, list[str], list[str], difflib.SequenceMatcher]:
    """What a diff of ``old`` and ``new`` shows: how many lines both start with
    that are left out, the lines of each from there to where they are the same
    again, three lines of context on either side, and the matcher of the two.
    A line added beside its equal, or gone from there, is the later one."""
    grown = len(new) - len(old)
    same = old.rfind("\n", 0, shared_prefix(old, new)) + 1
    after = len(old) - shared_suffix(old, new, min(len(old), len(new)) - same)
    if {old[max(same, after - 1):after], new[max(same, after + grown - 1):after + grown]} - {"", "\n"}:
        after = old.find("\n", after) + 1 or len(old)
    start, end = same, after
    for _ in range(3):
        start = old.rfind("\n", 0, max(0, start - 1)) + 1
        end = old.find("\n", end) + 1 or len(old)
    # A line ends at LF alone, as where `read` numbers them.
    lead, gone, come, tail = (
        [f"{line}\n" for line in ended] + [last] * bool(last)
        for *ended, last in (text.split("\n") for text in (
            old[start:same], old[same:after], new[same:after + grown], old[after:end])))
    # Numbers stand for the context, so no changed line is matched with it.
    a, b = ([*range(len(lead)), *lines, *range(-len(tail), 0)] for lines in (gone, come))
    return (old.count("\n", 0, start), lead + gone + tail, lead + come + tail,
            difflib.SequenceMatcher(None, a, b))


def _render_diff(first: int, old: list[str], new: list[str], matcher: difflib.SequenceMatcher,
                 fromfile: str, tofile: str) -> str:
    """`_changed_lines` as a unified diff with the standard no-final-newline
    marker, which `difflib.unified_diff` never writes."""
    def span(start: int, stop: int) -> str:
        count = stop - start
        return f"{first + start + (count > 0)}" + (f",{count}" if count != 1 else "")

    chunks: list[str] = []

    def add(sign: str, lines: list[str]) -> None:
        for line in lines:
            chunks.append(sign + line if line.endswith("\n") else f"{sign}{line}\n\\ No newline at end of file\n")

    for group in matcher.get_grouped_opcodes(3):
        chunks.append(f"@@ -{span(group[0][1], group[-1][2])} +{span(group[0][3], group[-1][4])} @@\n")
        for tag, i1, i2, j1, j2 in group:
            if tag == "equal":
                add(" ", old[i1:i2])
            else:
                add("-", old[i1:i2])
                add("+", new[j1:j2])
    return "".join([f"--- {fromfile}\n+++ {tofile}\n", *chunks]) if chunks else ""


def unified_diff(source: str, updated: str, fromfile: str, tofile: str) -> str:
    return _render_diff(*_changed_lines(source, updated), fromfile, tofile)
