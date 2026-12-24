"""The patch tool: exact string replacement in one file, with a fuzzy match
over quotes, dashes and whitespace, behind the read-before-edit guard."""

from __future__ import annotations

import difflib
import re
import unicodedata
from collections import Counter
from pathlib import Path

from .core import ToolContext, view as _view
from .file_bytes import (
    count_lines,
    edited_endings,
    hash_bytes,
    lf,
    line_endings,
    read_regular_bytes,
    tally,
    with_endings,
)
from .fs import changed_since_read, unified_diff
from .path_hints import no_such_file
from .reads import merge_line_ranges, require_read

# Where a change starts and ends in the text, and what goes there.
Change = tuple[int, int, str]

# How alike a line must be to be named as the closest one.
_CLOSE = 0.6


def _normalize_edit(raw: object, label: str) -> tuple[str, str, bool] | str:
    """Validate one edit's *shape* — the part that does not depend on file content.

    Returns ``(old, new, replace_all)`` or an ERROR string. Runs for every edit
    before the file is touched, so a malformed batch is rejected without a read
    or a write. ``search``/``content`` are accepted as aliases here for the same
    reason they are accepted at the top level: models emit both spellings.
    """
    if not isinstance(raw, dict):
        return f"ERROR: {label}each edit must be an object with old_string and new_string"
    old = raw.get("old_string") if raw.get("old_string") is not None else raw.get("search")
    new = raw.get("new_string") if raw.get("new_string") is not None else raw.get("content")
    if old is None or new is None:
        return f"ERROR: {label}every edit requires old_string and new_string"
    old, new = str(old), str(new)
    return old, new, bool(raw.get("replace_all", False))


def _nearest_hint(text: str, old: str) -> str:
    """The closest line in the file to the first line of a missed old_string.

    A miss is almost always a near-miss: one changed character, different
    whitespace, a line that moved. Showing the model the closest real line and
    its number turns a blind retry into a fix."""
    first = next((line for line in old.splitlines() if line.strip()), "").strip()
    if not first:
        return ' Read the file again.'
    lines = text.splitlines()
    stripped = [line.strip() for line in lines]
    best = _closest(first, set(stripped))
    if not best:
        return ' Nothing similar is in the file; read it again.'
    at = stripped.index(best)
    return f' Closest line is {at + 1}: {lines[at]!r}. Anchor old_string on the file as it is now.'


def _closest(wanted: str, lines: set[str]) -> str:
    """What `difflib.get_close_matches` calls the closest of ``lines`` to
    ``wanted``, "" when none is close. The characters two lines share bound
    how alike they can be, so only the lines that could win are compared."""
    letters = Counter(wanted)
    bounds: list[tuple[float, str]] = []
    for line in lines:
        most = 2.0 * min(len(line), len(wanted)) / (len(line) + len(wanted))
        if most >= _CLOSE:
            shared = sum(map(min, map(line.count, letters), letters.values()))
            bounds.append((2.0 * shared / (len(line) + len(wanted)), line))
    matcher = difflib.SequenceMatcher(b=wanted)
    best = (_CLOSE, "")
    for bound, line in sorted(bounds, reverse=True):
        if bound < best[0]:
            break
        matcher.set_seq1(line)
        best = max(best, (matcher.ratio(), line))
    return best[1]


def _line_spans(text: str, changes: list[Change]) -> list[tuple[int, int]]:
    """The first and last line that each of ``changes``, in order, touches."""
    spans: list[tuple[int, int]] = []
    line, position = 1, 0
    for start, end, _ in changes:
        line += tally(text[position:start], "\n")
        spans.append((line, line + text.count("\n", start, end - 1)))
        position = start
    return spans


def _transform_read_ranges(
    ranges: list[tuple[int, int]],
    start: int,
    end: int,
    line_delta: int,
    last: int,
) -> list[tuple[int, int]]:
    transformed: list[tuple[int, int]] = []
    for seen_start, seen_end in ranges:
        if seen_start < start:
            transformed.append((seen_start, min(seen_end, start - 1)))
        if seen_end > end:
            transformed.append((max(seen_start, end + 1) + line_delta, seen_end + line_delta))
    transformed.append((start, last))
    return merge_line_ranges([span for span in transformed if span[0] <= span[1]])


# Characters the fuzzy match reads as their ASCII form: smart quotes, Unicode
# dashes and minus, and the no-break and typographic spaces. Each one maps to
# one character, so a line's length is kept up to its trailing whitespace.
_FUZZY_CHARS = str.maketrans({
    **dict.fromkeys("\u2018\u2019\u201a\u201b", "'"),
    **dict.fromkeys("\u201c\u201d\u201e\u201f", '"'),
    **dict.fromkeys("\u2010\u2011\u2012\u2013\u2014\u2015\u2212", "-"),
    **dict.fromkeys("\u00a0\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"
                    "\u202f\u205f\u3000", " "),
})


def _characters(body: str) -> list[tuple[str, int, int]]:
    """Each character of ``body`` with the marks that combine with it, the
    parts NFKC normalises on their own: normalised, and where it starts and
    ends in ``body``."""
    starts = [index for index, char in enumerate(body)
              if not index or not (unicodedata.combining(char) or "\u1160" <= char <= "\u11ff")]
    return [(unicodedata.normalize("NFKC", body[start:end]), start, end)
            for start, end in zip(starts, [*starts[1:], len(body)], strict=True)]


def _fuzzy_view(text: str, nfkc: bool) -> str:
    """LF *text* with each line's trailing whitespace dropped and _FUZZY_CHARS
    replaced, after NFKC normalisation with *nfkc*."""
    bodies = [line.rstrip() for line in text.split("\n")]
    if nfkc:
        bodies = [body if unicodedata.is_normalized("NFKC", body)
                  else "".join(piece for piece, _, _ in _characters(body)) for body in bodies]
    return "\n".join(bodies).translate(_FUZZY_CHARS)


def _fuzzy_spans(text: str, nfkc: bool) -> tuple[list[int], list[int]]:
    """For each character of _fuzzy_view, where the character it stands for
    starts and ends in *text*."""
    starts: list[int] = []
    ends: list[int] = []
    offset = 0
    for line in text.split("\n"):
        body = line.rstrip()
        if nfkc and not unicodedata.is_normalized("NFKC", body):
            for piece, start, end in _characters(body):
                starts.extend([offset + start] * len(piece))
                ends.extend([offset + end] * len(piece))
        else:
            starts.extend(range(offset, offset + len(body)))
            ends.extend(range(offset + 1, offset + len(body) + 1))
        offset += len(line) + 1
        starts.append(offset - 1)
        ends.append(offset)
    return starts, ends


def _folded(line: str) -> list[str]:
    """Each character of ``line`` as the fuzzy match reads it on its own."""
    return [unicodedata.normalize("NFKC", char).translate(_FUZZY_CHARS) for char in line]


def _keep_untouched_chars(original: str, old: str, new: str) -> str:
    """*new*, one line, with the characters it keeps from *old* taken from
    *original*, the file's line that *old* matched. A kept character the file
    writes in a non-ASCII form stays in its ASCII form where the edit inserts
    that same ASCII character right beside it, so lengthening an en dash to
    ``--`` gives ``--``."""
    ending = "\n" if new.endswith("\n") else ""
    original, old, new = original.removesuffix("\n"), old.removesuffix("\n"), new.removesuffix("\n")
    orig_body, old_body, new_body = original.rstrip(), old.rstrip(), new.rstrip()
    if _folded(orig_body) != _folded(old_body):
        # One character of the file stands for several of *old*, or the reverse.
        return new + ending
    opcodes = difflib.SequenceMatcher(None, old_body, new_body, autojunk=False).get_opcodes()
    body: list[str] = []
    for index, (tag, i1, i2, j1, j2) in enumerate(opcodes):
        if tag != "equal":
            body.append(new_body[j1:j2])
            continue
        kept = list(orig_body[i1:i2])
        before = new_body[opcodes[index - 1][3]:opcodes[index - 1][4]] if index else ""
        after = new_body[opcodes[index + 1][3]:opcodes[index + 1][4]] if index + 1 < len(opcodes) else ""
        position = i1
        while position < i2 and orig_body[position] != old_body[position] and before.endswith(old_body[position]):
            kept[position - i1] = old_body[position]
            position += 1
        position = i2 - 1
        while position >= i1 and orig_body[position] != old_body[position] and after.startswith(old_body[position]):
            kept[position - i1] = old_body[position]
            position -= 1
        body.append("".join(kept))
    old_trailing, new_trailing = old[len(old_body):], new[len(new_body):]
    return "".join(body) + (original[len(orig_body):] if old_trailing == new_trailing else new_trailing) + ending


def _keep_untouched(original: str, old: str, new: str) -> str:
    """The replacement for *original*, the file text that *old* matched after
    fuzzy normalisation: *new*, with every line and character the edit left as
    it was in *old* taken from *original*."""
    orig_lines, old_lines, new_lines = (
        [line for line in re.split(r"(?<=\n)", text) if line] for text in (original, old, new)
    )
    if len(orig_lines) < len(old_lines):
        # The whitespace-only last line of *old* matched no whitespace in the
        # file, so the match ends at the line ending before it.
        orig_lines.append("")
    out: list[str] = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(
        None, old_lines, new_lines, autojunk=False
    ).get_opcodes():
        if tag == "equal":
            out.extend(orig_lines[i1:i2])
        elif tag == "replace" and i2 - i1 == j2 - j1:
            out.extend(map(_keep_untouched_chars, orig_lines[i1:i2], old_lines[i1:i2], new_lines[j1:j2]))
        else:
            out.extend(new_lines[j1:j2])
    return "".join(out)


def _widen_over_whitespace(
    text: str, old: str, positions: list[tuple[int, int]]
) -> list[tuple[int, int]]:
    """Fuzzy match spans in *text* grown over the whitespace _fuzzy_view drops
    from *old*: the end over up to as many whitespace characters as *old*'s
    last line ends with, and the start back over up to as many as *old*'s
    first line holds, when that line is only whitespace. A span never grows
    into its neighbour."""
    lines = old.split("\n")
    back = len(lines[0]) if len(lines) > 1 and not lines[0].strip() else 0
    forward = len(lines[-1]) - len(lines[-1].rstrip())

    def blank(char: str) -> bool:
        return char.isspace() and char != "\n"

    widened: list[tuple[int, int]] = []
    for index, (start, end) in enumerate(positions):
        floor = widened[-1][1] if widened else 0
        ceiling = positions[index + 1][0] if index + 1 < len(positions) else len(text)
        for _ in range(back):
            if start <= floor or not blank(text[start - 1]):
                break
            start -= 1
        for _ in range(forward):
            if end >= ceiling or not blank(text[end]):
                break
            end += 1
        widened.append((start, end))
    return widened


def _occurrences(text: str, needle: str) -> tuple[int, list[int]]:
    """How often *needle* is in *text*, counting overlapping occurrences, and
    where the ones that do not overlap start.

    ``str.count`` advances past each match, so ``"ababa".count("aba")`` is 1 even
    though ``aba`` starts at both offset 0 and offset 2. Uniqueness must be
    judged on the real set of possible matches."""
    count = 0
    starts: list[int] = []
    start = text.find(needle)
    while start != -1:
        count += 1
        if not starts or start >= starts[-1] + len(needle):
            starts.append(start)
        start = text.find(needle, start + 1)
    return count, starts


def find_changes(text: str, old: str, new: str, *, fuzzy: bool, nfkc: bool = False) -> tuple[int, list[Change], bool]:
    """Where LF *text* holds *old*: how many times, the span and the
    replacement of each place that does not overlap the last, and whether the
    match was fuzzy.

    With *fuzzy*, an *old* that is not in the text exactly is matched in
    _fuzzy_view of both, each match grows over the whitespace that view dropped
    from *old* (_widen_over_whitespace), and the replacement keeps the file's
    own characters wherever the edit left *old* as it was (_keep_untouched)."""
    count, found = _occurrences(text, old)
    if count or not fuzzy:
        return count, [(start, start + len(old), new) for start in found], False
    needle = _fuzzy_view(old, nfkc)
    if not needle:
        return 0, [], True
    view = _fuzzy_view(text, nfkc)
    count, found = _occurrences(view, needle)
    if not count:
        return 0, [], True
    starts, ends = _fuzzy_spans(text, nfkc)
    spans: list[tuple[int, int]] = []
    rest: list[tuple[str, str]] = []
    for start in found:
        first, last = start, start + len(needle)
        # A match that covers part of what one character of the file stands
        # for takes that whole character.
        while first and starts[first - 1] == starts[first]:
            first -= 1
        while last < len(view) and ends[last] == ends[last - 1]:
            last += 1
        spans.append((starts[first], ends[last - 1]))
        rest.append((view[first:start], view[start + len(needle):last]))
    spans = _widen_over_whitespace(text, old, spans)
    return count, [
        (start, end, _keep_untouched(text[start:end], before + old + after, before + new + after))
        for (start, end), (before, after) in zip(spans, rest, strict=True)
    ], True


def apply_changes(text: str, endings: list[str], changes: list[Change]) -> tuple[str, list[str]]:
    """LF *text* and its line endings with *changes*, in order, made to both."""
    parts: list[str] = []
    position = 0
    for start, end, replacement in changes:
        parts += text[position:start], replacement
        position = end
    if endings:
        spans = _line_spans(text, changes)
        for (start, end, replacement), (line, _) in zip(reversed(changes), reversed(spans), strict=True):
            first = line - 1
            last = first + text.count("\n", start, end)
            endings = [*endings[:first], *edited_endings(endings, first, text[start:end], replacement), *endings[last:]]
    return "".join([*parts, text[position:]]), endings


def _checked_changes(
    text: str,
    old: str,
    edit: tuple[str, str, bool],
    label: str,
    *,
    target: Path,
    context: ToolContext,
    seen_ranges: list[tuple[int, int]],
    content_hash: str,
    stale: str | None,
) -> tuple[list[Change], bool] | str:
    """The changes one edit makes to LF ``text``, and whether its match was
    fuzzy; or an ERROR string.

    ``stale`` is the changed-since-read diff for the file, or None. It is the
    error for an edit that misses, and for one that is not self-evident; an
    exact match of EDIT_READ_BYPASS_CHARACTERS or more is applied without it and
    without the read ledger."""
    old_lf, new_lf, replace_all = edit
    if any(char in text or char in new_lf for char in "\v\f\x1c\x1d\x1e\x85\u2028\u2029"):
        return f"ERROR: {label}unsupported line separator; patch requires LF, CRLF, or CR lines"
    if not old_lf:
        return f"ERROR: {label}old_string cannot be empty"
    count, changes, fuzzy = find_changes(text, old_lf, new_lf, fuzzy=context.edit_fuzzy)
    if not count:
        return stale or f'ERROR: {label}Could not find match for search text: {old!r}.{_nearest_hint(text, old_lf)}'
    if count > 1 and not replace_all:
        return f'ERROR: {label}Multiple matches found for search text: {old!r}. Either provide a more specific search pattern or use replace_all.'
    if fuzzy and all(text[start:end] == replacement for start, end, replacement in changes):
        return (
            f'ERROR: {label}old_string matched only after normalising quotes, dashes and whitespace, and new_string differs from it only there, so this edit would not change the file'
        )
    # An exact match of EDIT_READ_BYPASS_CHARACTERS or more is its own proof:
    # the model reproduced those bytes and they are in the file now, so it needs
    # no prior read. A shorter or fuzzy match needs the lines shown by a read.
    if fuzzy or len(old_lf) < context.edit_read_bypass_characters:
        if stale:
            return stale
        guard = require_read(context, target, "edit it", content_hash=content_hash)
        if guard:
            return guard
        guard = require_read(context, target, "edit it", line_ranges=_line_spans(text, changes),
                             seen_ranges=seen_ranges)
        if guard:
            return f"ERROR: {label}{guard.removeprefix('ERROR: ')}"
    return changes, fuzzy


def patch(
    path: str | None = None,
    file_path: str | None = None,
    old_string: str | None = None,
    new_string: str | None = None,
    search: str | None = None,
    content: str | None = None,
    replace_all: bool = False,
    edits: list[dict] | None = None,
    context: ToolContext | None = None,
) -> str:
    """Exact string replacement in one file, in one of two forms.

    Scalar (the common case)::

        patch(file_path, old_string, new_string, replace_all=False)

    Batch — several replacements applied in order, each seeing the previous
    one's result::

        patch(file_path, edits=[{old_string, new_string, replace_all}, ...])

    Both forms are ONE code path: same read-before-edit guard, same match rules
    (must exist, must be unique unless replace_all), one snapshot, one write.
    An edit whose old_string equals its new_string once line endings match the
    file's changes nothing: it is left out and the result names it, and a call
    whose every edit is one writes nothing and says so. Batch validation is
    all-or-nothing: every other edit is validated and applied in memory first,
    so a miss or an ambiguity anywhere in the list writes nothing and names the
    offending edit. The final filesystem write is not crash-atomic. Mixing the
    two forms is an error, never a silent precedence rule.
    """
    assert context is not None
    raw_path = file_path or path
    if not raw_path:
        return "ERROR: path is required"

    old = old_string if old_string is not None else search
    new = new_string if new_string is not None else content
    batch = edits is not None

    if batch and (old is not None or new is not None or replace_all):
        return (
            "ERROR: pass either the scalar form (old_string/new_string/replace_all) "
            "or edits, not both"
        )

    if not batch:
        if old is None or new is None:
            return "ERROR: old_string and new_string are required"
        single = _normalize_edit({"old_string": old, "new_string": new, "replace_all": replace_all}, "")
        if isinstance(single, str):
            return single
        pending = [single]
    else:
        if not isinstance(edits, list) or not edits:
            return "ERROR: edits must be a non-empty list of {old_string, new_string} objects"
        pending = []
        for index, raw in enumerate(edits, start=1):
            normalized = _normalize_edit(raw, f"edit {index}: ")
            if isinstance(normalized, str):
                return normalized
            pending.append(normalized)

    target = context.resolve_path(raw_path, write=True)
    # Reject a non-regular target by type before any read: opening a FIFO with
    # no writer parks in open() forever, so read_bytes() never returns.
    if not target.exists():
        return no_such_file(context, target)
    if not target.is_file():
        return f"ERROR: not a regular file: {target}"
    try:
        source_bytes = read_regular_bytes(target)
        source = source_bytes.decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return f"ERROR: {exc}"
    source_hash = hash_bytes(source_bytes)
    # The read guard is decided per edit: an exact match of the current text
    # needs no read, and a stale read only matters for an edit that misses or
    # is too short to be its own proof.
    stale = changed_since_read(
        context, target, "edit it", source_bytes, source_hash, edits_lines=True
    )

    endings = line_endings(source)
    updated = lf(source)
    coverage = context.reads.coverage(target)
    seen_ranges = coverage.ranges
    was_whole = coverage.whole
    if was_whole:
        total_lines = max(1, count_lines(source_bytes))
        seen_ranges = [(1, total_lines)]
    replacements = 0
    fuzzy_edits = 0
    unchanged: list[int] = []
    for index, (old_text, new_text, edit_replace_all) in enumerate(pending, start=1):
        old_lf, new_lf = lf(old_text), lf(new_text)
        if old_lf == new_lf:
            unchanged.append(index)
            continue
        checked = _checked_changes(
            updated,
            old_text,
            (old_lf, new_lf, edit_replace_all),
            f"edit {index}: " if batch else "",
            target=target,
            context=context,
            seen_ranges=seen_ranges,
            content_hash=source_hash,
            stale=stale,
        )
        if isinstance(checked, str):
            return checked
        changes, fuzzy = checked
        spans = _line_spans(updated, changes)
        for (start, end, replacement), (first, last) in zip(reversed(changes), reversed(spans), strict=True):
            line_delta = replacement.count("\n") - updated.count("\n", start, end)
            # An edit that deletes whole lines leaves none of its own to count
            # as seen; any other leaves at least the line it is in.
            deletes = not replacement and updated[end - 1] == "\n" and updated[start - 1:start] in ("", "\n")
            left = last + line_delta if deletes else max(first, last + line_delta)
            seen_ranges = _transform_read_ranges(seen_ranges, first, last, line_delta, left)
        updated, endings = apply_changes(updated, endings, changes)
        replacements += len(changes)
        fuzzy_edits += fuzzy

    if len(unchanged) == len(pending):
        return f"{target} unchanged: every edit's old_string equals its new_string, so nothing was written (hash {source_hash})."

    updated = with_endings(updated, endings)
    try:
        data = updated.encode("utf-8")
        context.changed(target)
        target.write_bytes(data)
    except (OSError, UnicodeEncodeError) as exc:
        return f"ERROR: {exc}"
    content_hash = hash_bytes(data)
    context.reads.replace(
        target,
        content_hash,
        seen_ranges,
        count_lines(data),
        whole_file=was_whole,
    )
    context.reads.remember_content(target, content_hash, data)
    _view(path=str(target), before=source, after=updated, edits=len(pending), replacements=replacements)
    diff = unified_diff(source, updated, str(target), str(target))
    if len(diff) > 4000:
        diff = diff[:4000] + "\n... [diff truncated]"
    if batch:
        applied_edits = len(pending) - len(unchanged)
        summary = f"{applied_edits} edit{'s' if applied_edits != 1 else ''}"
    else:
        summary = f"{replacements} replacement{'s' if replacements != 1 else ''}"
    if fuzzy_edits:
        who = f"{fuzzy_edits} of them" if batch else "old_string"
        summary += f", {who} matched after normalising quotes, dashes and whitespace"
    if unchanged:
        named = f"edit{'s' if len(unchanged) != 1 else ''} {', '.join(map(str, unchanged))}"
        summary += f', {named} left out: old_string equals new_string'
    return f"patched {target} ({summary}, hash {content_hash})\n{diff}"
