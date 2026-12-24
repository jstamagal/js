"""Filesystem tools with read-before-write safety rails."""

from __future__ import annotations

import difflib
import io
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

from .. import held, imagefit, jail, paranoid, tool_args as _tool_args
from ..capped_process import run_capped
from ..media import IMAGE_RESULT_PREFIX
from . import file_bytes, notebook
from .core import Output, ToolContext, view as _view
from .path_hints import no_such_file
from .reads import require_read, shared_prefix, shared_suffix
from .results import truncate
from .sanitize import int_or_default

# What pdftotext sees of the environment under PARANOID_MODE on.
_PDF_ENV = ("PATH", "HOME", "USER", "LANG", "LC_ALL", "TERM", "PWD", "SHELL")
_PDF_TIMEOUT = 300

_TEXT_EXTS = {
    ".txt", ".md", ".rst", ".py", ".js", ".ts", ".tsx", ".jsx", ".rs", ".toml",
    ".yaml", ".yml", ".json", ".sh", ".bash", ".zsh", ".css", ".html", ".xml",
    ".sql", ".go", ".java", ".c", ".h", ".cpp", ".hpp", ".cs", ".rb", ".php",
}
_IMAGE_MIME_BY_EXT = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}


def _result_page_bytes(context: ToolContext) -> int:
    """Bytes of text one tool result can carry to the model whole: half the
    tighter of the inline spill cap and the hard result cap, leaving room for
    the text around it. 0 when neither cap is set."""
    caps = [int(getattr(context, name, 0) or 0)
            for name in ("max_tool_result_inline_bytes", "max_tool_result_bytes")]
    return min((cap for cap in caps if cap > 0), default=0) // 2


def changed_since_read(
    context: ToolContext,
    target: Path,
    action: str,
    current: bytes,
    current_hash: str,
    *,
    edits_lines: bool,
) -> str | None:
    """Refuse an edit of a file that changed on disk since the model read it,
    and hand the model the diff from the content it read to the content there now.

    Read coverage moves to the current content: lines the model had seen that
    the change left alone keep counting as seen, and every current line the
    diff shows (changed lines and their context) counts as seen when the diff
    is delivered whole, so the retry needs no second read.
    A diff over the result budget is replaced by the changed line numbers.
    *edits_lines* is True for patch, which stays gated on those lines until
    they are read; an overwrite discards them, so its retry goes through.
    Returns None when the file is unchanged since the read, or when js holds no
    UTF-8 copy of the content that was read; require_read covers those cases.
    """
    as_read = context.reads.content_as_read(target)
    if as_read is None or as_read[0] == current_hash:
        return None
    known_hash, known = as_read
    try:
        old_text = known.decode("utf-8")
        new_text = current.decode("utf-8")
    except UnicodeDecodeError:
        return None
    first, old_lines, new_lines, matcher = _changed_lines(old_text, new_text)
    old_total, new_total = file_bytes.count_lines(known), file_bytes.count_lines(current)
    coverage = context.reads.coverage(target)
    was_whole = coverage.whole
    prior = [(1, old_total)] if was_whole else coverage.ranges
    carried: list[tuple[int, int]] = []
    changed: list[tuple[int, int]] = []
    for tag, i1, i2, j1, j2 in [
        ("equal", 0, first, 0, first),
        *((tag, i1 + first, i2 + first, j1 + first, j2 + first) for tag, i1, i2, j1, j2 in matcher.get_opcodes()),
        ("equal", first + len(old_lines), old_total, first + len(new_lines), new_total),
    ]:
        if tag == "equal":
            for seen_start, seen_end in prior:
                low, high = max(seen_start, i1 + 1), min(seen_end, i2)
                if low <= high:
                    carried.append((low - i1 + j1, high - i1 + j1))
        elif j2 > j1:
            changed.append((j1 + 1, j2))
    # The hunks credited here are the hunks the model is shown.
    shown = [
        (group[0][3] + first + 1, group[-1][4] + first)
        for group in matcher.get_grouped_opcodes(3)
        if group[-1][4] > group[0][3]
    ]
    diff = _render_diff(first, old_lines, new_lines, matcher, f"{target} (as read)", f"{target} (now)")
    budget = _result_page_bytes(context)
    delivered = not budget or len(diff.encode("utf-8")) <= budget
    context.reads.replace(
        target,
        current_hash,
        carried + (shown if delivered else []),
        new_total,
        whole_file=was_whole and delivered,
    )
    context.reads.remember_content(target, current_hash, current)
    head = (
        f'ERROR: {target} changed on disk since it was read (hash {known_hash} when read, {current_hash} now); nothing was written.'
    )
    if delivered:
        return f'{head} Diff from what you read to what is there now:\n{diff}Retry to {action} against the current text.'
    spans = ", ".join(
        str(start) if start == end else f"{start}-{end}" for start, end in changed) or 'none (lines were only removed)'
    if not edits_lines:
        return (
            f'{head} The diff is too large to show; the changed lines are now {spans}. A retry will {action} and discard them; read them first if you need what changed.'
        )
    return (
        f'{head} The diff is too large to show; the changed lines are now {spans}. Read those, then retry to {action}.'
    )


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


def _read_pdf_text(path: Path, context: ToolContext) -> tuple[str, bytes]:
    data = file_bytes.read_regular_bytes(path)
    env = paranoid.tool_environment(context, _PDF_ENV)
    # A TOOL_RESULT_MAX of 0 is no cap; run_capped keeps nothing at 0.
    cap = context.max_tool_result_bytes or sys.maxsize
    try:
        done = run_capped(["pdftotext", str(path), "-"], context, timeout=_PDF_TIMEOUT, cwd=str(context.cwd),
                          env=env, cap=cap)
    except FileNotFoundError:
        detail = "command not found: pdftotext"
    except subprocess.TimeoutExpired:
        detail = f"timed out after {_PDF_TIMEOUT}s"
    except OSError as exc:
        detail = str(exc)
    else:
        text = done.stdout.decode("utf-8", "replace")
        if done.returncode == 0 and text.strip():
            return truncate(text, context, cut=done.stdout_truncated), data
        detail = done.stderr.decode("utf-8", "replace").strip() or "no extractable text"
    return f"ERROR: pdftotext failed for {path}: {detail}", data


# What a read of a file that is not UTF-8 ends with.
_NOT_UTF8 = "\n[not valid UTF-8: the bytes that are not show as \ufffd, and patch cannot edit this file]"


def format_numbered_lines(lines: list[str], start_line: int) -> str:
    return "\n".join([f"{number}|{line}" for number, line in enumerate(lines, start=start_line)])


def _utf8_char_start(buf: bytes, index: int) -> int:
    """Move *index* back to the first byte of the UTF-8 character it lands in."""
    back = 0
    while 0 < index < len(buf) and back < 3 and (buf[index] & 0xC0) == 0x80:
        index -= 1
        back += 1
    return index


def _read_byte_call(target: Path, start_byte: int) -> str:
    """JSON arguments for a follow-up byte-range `read` call."""
    return json.dumps({"file_path": str(target), "start_byte": start_byte})


def _read_byte_range(target: Path, context: ToolContext, start_byte: int, end_byte: int | None) -> str:
    """Return the text between two byte offsets of *target*, one page at most.

    A page is what one tool result carries whole (_result_page_bytes), so a
    page of a spilled result is never spilled again. Both ends move back to a
    UTF-8 character start and the footer names the offsets actually returned.
    The lines the page shows whole count as read, for files of at most
    FILE_BYTES_MAX; a larger file is read by seeking and records no
    coverage."""
    try:
        size = target.stat().st_size
    except OSError as exc:
        return f"ERROR: {exc}"
    if size == 0:
        return f"{target} is empty"
    if end_byte is not None and end_byte < start_byte:
        start_byte, end_byte = end_byte, start_byte
    if start_byte >= size:
        return f"{target} has {size} bytes; requested start_byte={start_byte} is past EOF"
    page = _result_page_bytes(context) or size
    stop = min(size, start_byte + page, end_byte if end_byte is not None else size)
    if stop <= start_byte:
        return f"ERROR: empty byte range {start_byte}-{end_byte}"
    whole: bytes | None = None
    try:
        if size <= context.max_file_bytes:
            whole = file_bytes.read_regular_bytes(target)
            size = len(whole)
            base, buf = 0, whole
        else:
            base = max(0, start_byte - 3)
            with target.open("rb") as handle:
                handle.seek(base)
                buf = handle.read(min(size, stop + 1) - base)
    except OSError as exc:
        return f"ERROR: {exc}"
    start = base + _utf8_char_start(buf, start_byte - base)
    end = size if stop >= size else base + _utf8_char_start(buf, stop - base)
    if end <= start:
        end = min(size, stop)
    text = buf[start - base:end - base].decode("utf-8", errors="replace")
    if whole is not None:
        _remember_byte_read(target, context, whole, start, end)
    _view(path=str(target), start_byte=start, end_byte=end, total_bytes=size, text=text)
    if end < size:
        footer = f"[bytes {start}-{end} of {size}; continue with {_read_byte_call(target, end)}]"
    else:
        footer = f"[bytes {start}-{end} of {size}; end of file]"
    return Output(f"{text}\n{footer}")


def _remember_byte_read(target: Path, context: ToolContext, data: bytes, start: int, end: int) -> None:
    """Record the lines that bytes start..end of *data* show whole, numbered
    the way the line reader numbers them."""
    if not file_bytes.is_utf8(data):
        return
    content_hash = file_bytes.hash_bytes(data)
    total = file_bytes.count_lines(data)
    first, last = file_bytes.whole_lines(data, start, end)
    context.reads.remember(target, content_hash, start_line=first, end_line=last, total_lines=total,
                           whole_file=first == 1 and last == total)
    context.reads.remember_content(target, content_hash, data)


_READ_RANGE_FIELDS = ("start_line", "end_line", "start_byte", "end_byte")
_READ_RANGE_ALIASES = {"line_start": "start_line", "line_end": "end_line"}
_READ_RANGE_WORDS = re.compile(r"\b(start_line|end_line|start_byte|end_byte|line_start|line_end)\b\W*?(\d+)")
_READ_LINE_SPAN = re.compile(r"(\d+)(?:\s*(?:-|,|:|\.\.)\s*(\d+)?)?")


def _plain_int(value: object) -> int | None:
    """``value`` as an int when it is one or a string of digits, else None."""
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _range_fields(raw: object) -> dict | None:
    """The fields a `range` value names, or None when it names none.

    Takes the object, the object as JSON text (a missing closing brace is
    mended), `start_line 170`, a line span written `170-185`, `1,110`,
    `170:185` or `170`, and a list `[170, 185]`."""
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, list) and 1 <= len(raw) <= 2 and all(_plain_int(item) is not None for item in raw):
        return dict(zip(("start_line", "end_line"), (_plain_int(item) for item in raw)))
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if text.startswith("{"):
        try:
            return _tool_args.repair_jsonish(text)
        except ValueError:
            pass
    named = _READ_RANGE_WORDS.findall(text)
    if named:
        return {key: int(value) for key, value in named}
    span = _READ_LINE_SPAN.fullmatch(text)
    if span is None:
        return None
    fields = {"start_line": int(span[1])}
    if span[2]:
        fields["end_line"] = int(span[2])
    return fields


def prepare_read_arguments(arguments: dict) -> dict:
    """`read`'s arguments with the range shapes models send mapped onto the
    schema's flat `start_line`/`end_line`/`start_byte`/`end_byte`.

    A `range` value (see _range_fields) is flattened, its fields filling only
    the ones the call does not name at the top level. `line_start`/`line_end`
    are `start_line`/`end_line`; `offset` is the first line and `limit` the
    number of lines. A `range` that names nothing, or keys it holds that are
    not range fields, stay under `range` for validation to report."""
    args = {key: value for key, value in arguments.items() if not (key == "range" and value is None)}
    fields: dict[str, object] = {}

    def take(source: dict) -> None:
        for key in list(source):
            name = _READ_RANGE_ALIASES.get(key, key)
            if name in _READ_RANGE_FIELDS or name in ("offset", "limit"):
                value = source.pop(key)
                if value is not None:
                    fields.setdefault(name, value)

    take(args)
    if "range" in args:
        nested = _range_fields(args["range"])
        if nested is not None:
            take(nested)
            if nested:
                args["range"] = nested
            else:
                del args["range"]
    offset, limit = fields.pop("offset", None), fields.pop("limit", None)
    first, count = _plain_int(offset), _plain_int(limit)
    if (offset is not None and first is None) or (limit is not None and count is None):
        # Not a line count: left as sent, so validation names it.
        if offset is not None:
            args["offset"] = offset
        if limit is not None:
            args["limit"] = limit
    elif first is not None or count is not None:
        start = max(1, first or 1)
        fields.setdefault("start_line", start)
        if count:
            fields.setdefault("end_line", start + count - 1)
    args.update(fields)
    return args


def fs_read(
    path: str | None = None,
    file_path: str | None = None,
    range: dict | None = None,
    start_line: int | None = None,
    end_line: int | None = None,
    show_line_numbers: bool = True,
    context: ToolContext | None = None,
    start_byte: int | None = None,
    end_byte: int | None = None,
) -> str:
    assert context is not None
    raw_path = file_path or path
    if not raw_path:
        return "ERROR: file_path is required"
    asked = prepare_read_arguments({
        "start_line": start_line, "end_line": end_line,
        "start_byte": start_byte, "end_byte": end_byte, "range": range,
    })
    if set(asked) - set(_READ_RANGE_FIELDS):
        return f'ERROR: range {range!r} names no lines or bytes; pass start_line/end_line or start_byte/end_byte.'
    start_line, end_line = asked.get("start_line"), asked.get("end_line")
    start_byte, end_byte = asked.get("start_byte"), asked.get("end_byte")
    for name, value in (("start_byte", start_byte), ("end_byte", end_byte)):
        if value is not None and int_or_default(value, -1, minimum=0) == -1:
            return f"ERROR: {name} must be a non-negative integer, got {value!r}"
    byte_start = int_or_default(start_byte, -1, minimum=0)
    byte_end = int_or_default(end_byte, -1, minimum=0)
    byte_ranged = byte_start != -1 or byte_end != -1
    # A whole-file read (no range asked for) is the only one gated by
    # max_read_bytes and max_file_bytes. Once the caller names a range it is
    # reading deliberately: a line range of a file over max_file_bytes is
    # streamed, and a byte range seeks.
    # Matches the acceptance rule the line math below uses: bools, junk and
    # out-of-range values are not a range, so they can't smuggle a whole-file
    # read past the cap.
    ranged = (
        int_or_default(start_line, -1, minimum=1) != -1
        or int_or_default(end_line, -1, minimum=1) != -1
    )
    # A line range and a byte range together: the line range is read, and the
    # result says the byte range was not.
    note = ""
    if byte_ranged and ranged:
        byte_ranged = False
        note = "\n" + '[start_byte/end_byte ignored: a line range was given too, and the line range was read]'
    target = context.resolve_path(raw_path)
    if not target.exists():
        return no_such_file(context, target)
    if not target.is_file():
        return f"ERROR: not a regular file: {target}"
    if target.suffix.lower() == ".ipynb" and not ranged and not byte_ranged:
        view = notebook.read_view(target, context)
        if view is not None:
            return view

    try:
        size = target.stat().st_size
        header = file_bytes.read_regular_bytes(target, 4096)
    except OSError as exc:
        return f"ERROR: {exc}"

    mime = detect_visual_mime(target, header)
    binary = b"\x00" in header and target.suffix.lower() not in _TEXT_EXTS
    if byte_ranged:
        if mime or binary:
            return f"ERROR: byte ranges read text files; {target} is not text"
        return _read_byte_range(target, context, max(0, byte_start), None if byte_end == -1 else byte_end)
    if mime and mime.startswith("image/"):
        try:
            data = file_bytes.read_regular_bytes(target)
        except OSError as exc:
            return f"ERROR: {exc}"
        content_hash = file_bytes.hash_bytes(data)
        context.reads.remember(target, content_hash)
        if not context.vision_enabled:
            return f"VISUAL_FILE {target} mime={mime} size={size} bytes (vision disabled; no image bytes returned)"
        return image_marker(target, mime, size, data)

    if mime == "application/pdf":
        # A PDF is read whole — pdftotext extracts the entire document and has no
        # ranged mode — so the file cap applies before the bytes are loaded.
        if size > context.max_file_bytes:
            return (f"ERROR: {target} is {size} bytes, over FILE_BYTES_MAX ({context.max_file_bytes}), and a PDF "
                    f"is read whole; extract pages with pdftotext -f N -l M in the shell instead.")
        try:
            text, data = _read_pdf_text(target, context)
        except OSError as exc:
            return f"ERROR: {exc}"
        content_hash = file_bytes.hash_bytes(data)
        context.reads.remember(target, content_hash)
        return text

    read_cap = int(context.max_read_bytes or 0)
    if not ranged and read_cap > 0 and size > read_cap:
        example = _read_call(target, 1, context.max_read_lines)
        return (
            f'ERROR: file size ({size} bytes) exceeds READ_BYTES_MAX ({read_cap}) for a whole-file read. Read a range instead, e.g. {example} — ranged reads are not subject to this cap.'
        )
    if not ranged and size > context.max_file_bytes:
        example = _read_call(target, 1, context.max_read_lines)
        return f'ERROR: file size ({size} bytes) exceeds FILE_BYTES_MAX ({context.max_file_bytes}) for a whole-file read. Read it by line range instead, e.g. {example}'

    # Resolve the window: a reversed range is
    # swapped, an oversized one is clamped to max_read_lines, and an omitted
    # end_line means "one page starting at start_line" — NOT "one page starting at
    # line 1", which used to make the tool's own
    # `read ... with start_line=N to continue` hint fail with an invalid-range error.
    raw_start = int_or_default(start_line, 1, minimum=1)
    raw_end = int_or_default(end_line, 0, minimum=1)
    if raw_end and raw_end < raw_start:
        raw_start, raw_end = raw_end, raw_start
    start = max(1, raw_start)
    page_end = start + context.max_read_lines - 1
    last = min(page_end, raw_end or page_end)
    numbered = bool(show_line_numbers)

    if size > context.max_file_bytes:
        if binary:
            return (f"ERROR: {target} is a binary file of {size} bytes, over FILE_BYTES_MAX "
                    f"({context.max_file_bytes}), so read cannot show it; inspect it with a shell command.")
        return _read_streamed_lines(target, size, start, last, numbered, note)

    if binary:
        return "ERROR: Binary or visual files are not supported by this Python port yet"
    try:
        data = file_bytes.read_regular_bytes(target)
    except OSError as exc:
        return f"ERROR: {exc}"
    if not file_bytes.is_utf8(data):
        note += _NOT_UTF8

    content_hash = file_bytes.hash_bytes(data)
    total = file_bytes.count_lines(data)
    if total == 0:
        context.reads.remember(target, content_hash, total_lines=0, whole_file=True)
        context.reads.remember_content(target, content_hash, data)
        _view(path=str(target), start_line=0, end_line=0, total_lines=0, lines=[])
        return f"{target} is empty (hash {content_hash}){note}"

    if start > total:
        return f"{target} has {total} total lines; requested start_line={start} is past EOF (hash {content_hash}){note}"
    end = min(total, last)

    whole = start == 1 and end == total
    # File lines end at LF, CRLF or CR; Unicode separators remain content.
    selected = file_bytes.lines_of(data if whole else file_bytes.read_lines(io.BytesIO(data), start, end)[1])
    read_key = (content_hash, start, end, numbered)
    earlier = context.reads.shown_by(target, read_key)
    context.reads.remember(
        target,
        content_hash,
        start_line=start,
        end_line=end,
        total_lines=total,
        whole_file=whole,
    )
    context.reads.remember_content(target, content_hash, data)
    _view(path=str(target), start_line=start, end_line=end, total_lines=total, lines=selected)
    suffix = ""
    if end < total:
        suffix = f"\n[{total} total lines; continue with {_read_call(target, end + 1)}]"
    suffix += note
    if context.read_deduplicate and earlier is not None:
        return (
            f"Lines {start}-{end} are unchanged since read call {earlier} returned them "
            f"(hash {content_hash}); that result is current.{suffix}"
        )
    # Lines are returned whole: `read` pages by line, not by column, so a cut
    # line is unreachable content. max_read_bytes/max_read_lines bound the read,
    # and the tool-result spill bounds what reaches the model.
    body = format_numbered_lines(selected, start) if numbered else "\n".join(selected)
    result = Output(f"{body}{suffix}")
    context.reads.offer(target, read_key, result)
    return result


def _read_streamed_lines(target: Path, size: int, start: int, last: int, numbered: bool, note: str) -> str:
    """Lines start..last of a text file over FILE_BYTES_MAX, which is never
    held whole. Lines end at LF, CRLF or CR, as in the whole-file reader. The
    read records no coverage: the file is never hashed."""
    try:
        with target.open("rb") as handle:
            before, data = file_bytes.read_lines(handle, start, last)
            more = bool(handle.read(1))
    except OSError as exc:
        return f"ERROR: {exc}"
    if not file_bytes.is_utf8(data):
        note += _NOT_UTF8
    selected = file_bytes.lines_of(data)
    if not selected:
        return f"{target} has {before} total lines; requested start_line={start} is past EOF{note}"
    end = start + len(selected) - 1
    _view(path=str(target), start_line=start, end_line=end, total_lines=None, lines=selected)
    footer = ""
    if more:
        footer = "\n" + f'[file is {size} bytes, too large to count its lines; continue with {_read_call(target, end + 1)}]'
    body = format_numbered_lines(selected, start) if numbered else "\n".join(selected)
    return Output(f"{body}{footer}{note}")


def _read_call(target: Path, start_line: int, end_line: int | None = None) -> str:
    """JSON arguments for a follow-up `read` call, in the public schema's shape."""
    args: dict[str, str | int] = {"file_path": str(target), "start_line": start_line}
    if end_line is not None:
        args["end_line"] = end_line
    return json.dumps(args)


def write(file_path: str | None = None, content: str | None = None, overwrite: bool = False, context: ToolContext | None = None, path: str | None = None, expected_hash: str | None = None, from_held: str | None = None, append: bool = False) -> str:
    assert context is not None
    raw_path = file_path or path
    source = None
    if from_held:
        try:
            source = held.load(context, from_held)
        except held.HeldError as exc:
            return f"ERROR: {exc}"
        if content and not append:
            return 'ERROR: content and from_held together need append=true, which adds content after the held text'
        text = source.text + (content or "")
    elif content is None:
        return 'ERROR: content or from_held is required'
    else:
        text = content
    try:
        result = _write_text(context, raw_path, text, overwrite=overwrite, expected_hash=expected_hash,
                             append=append and source is None)
    except jail.JailError as exc:
        result = jail.Refusal(f"ERROR: {exc}")
    if not result.startswith("ERROR"):
        if source is not None:
            held.release(source)
        return result
    # The content stays held, so the retry names it instead of sending it again.
    if source is not None and text == source.text:
        note = held.held_note(context, source, raw_path)
    else:
        note = held.hold_failed_write(context, text, raw_path, append=append and source is None)
    return type(result)(result + note) if note else result


def _write_text(context: ToolContext, raw_path: str | None, content: str, *, overwrite: bool,
                expected_hash: str | None, append: bool) -> str:
    """Write ``content`` to ``raw_path``, or add it to the end with ``append``.
    Raises JailError for a path the jail refuses."""
    if not raw_path:
        return "ERROR: file_path is required"
    target = context.resolve_path(raw_path, write=True)
    replacing = target.exists()
    if replacing and context.write_require_overwrite and not overwrite and not append:
        return (
            f'ERROR: {raw_path} already exists. To change part of it use patch; to replace it whole, read it first and pass overwrite=true.'
        )
    if replacing:
        try:
            current = file_bytes.read_regular_bytes(target)
        except OSError as exc:
            return f"ERROR: {exc}"
        current_hash = file_bytes.hash_bytes(current)
        if expected_hash:
            if expected_hash.strip() != current_hash:
                return f'ERROR: {target} has hash {current_hash}, not the expected {expected_hash.strip()}; nothing was written. Read it, then retry.'
        elif not append:
            # One page identifies the file, and the hash checks that it has
            # stayed the same since the read.
            guard = changed_since_read(
                context, target, "overwrite it", current, current_hash, edits_lines=False
            ) or require_read(context, target, "overwrite it", content_hash=current_hash)
            if guard:
                return guard
    appending = append and replacing
    if replacing:
        # The file keeps its own line endings. A new one gets exactly the
        # content the model sent, so a .bat or a fixture that needs CR or CRLF
        # bytes is not quietly turned into LF.
        try:
            before = current.decode("utf-8")
        except UnicodeDecodeError:
            pass
        else:
            endings = file_bytes.line_endings(before)
            before, content = file_bytes.lf(before), file_bytes.lf(content)
            if endings:
                edited = ((len(endings), "") if append else (0, before))
                content = file_bytes.with_endings(content, file_bytes.edited_endings(endings, *edited, content))
    try:
        data = content.encode("utf-8")
    except UnicodeEncodeError as exc:
        return f"ERROR: {exc}"
    written = current + data if appending else data
    try:
        context.changed(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        if append:
            with target.open("ab") as stream:
                stream.write(data)
        else:
            target.write_bytes(written)
    except OSError as exc:
        return f"ERROR: {exc}"
    _view(path=str(target), before=current.decode("utf-8", errors="replace") if replacing else None,
         after=written.decode("utf-8", errors="replace") if appending else content, bytes=len(written))
    content_hash = file_bytes.hash_bytes(written)
    if appending:
        # Carry coverage forward when it describes the bytes we appended to.
        coverage = context.reads.coverage(target)
        if coverage.content_hash == current_hash:
            total, old_total = file_bytes.count_lines(written), file_bytes.count_lines(current)
            if data and old_total < total:
                coverage.ranges.append((old_total + 1, total))
            context.reads.replace(target, content_hash, coverage.ranges, total, whole_file=coverage.whole)
            context.reads.remember_content(target, content_hash, written)
        return f"appended {len(data)} bytes to {target} (hash {content_hash})"
    # The model wrote every byte of the new content, so the file counts as
    # fully read: a patch can follow without a read in between.
    context.reads.replace(target, content_hash, [], file_bytes.count_lines(data), whole_file=True)
    context.reads.remember_content(target, content_hash, written)
    return f"wrote {len(data)} bytes to {target} (hash {content_hash})"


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
    # File lines end at LF, CRLF or CR; Unicode separators remain content.
    lead, gone, come, tail = (
        [line.decode() for line in text.encode().splitlines(keepends=True)]
        for text in (old[start:same], old[same:after], new[same:after + grown], old[after:end]))
    # Numbers stand for the context, so no changed line is matched with it.
    a, b = ([*range(len(lead)), *lines, *range(-len(tail), 0)] for lines in (gone, come))
    return (file_bytes.count_lines(old[:start].encode()), lead + gone + tail, lead + come + tail,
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
