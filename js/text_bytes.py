"""UTF-8 accounting for model-facing text budgets, and cuts to a number of
characters (`elide`, `elide_words`).

A lone surrogate (from `json.loads('"\\ud800"')` or a surrogateescape read)
has no UTF-8 form; it counts and cuts as the `?` that `errors="replace"`
writes, so a budget check never raises."""

from __future__ import annotations


def elide(text: str, limit: int) -> str:
    """``text`` in at most ``limit`` characters, ending in … when it is cut.
    `text_layout.elide` counts terminal cells."""
    return text if len(text) <= limit else text[:limit - 1] + "…"


def elide_words(text: str, limit: int) -> str:
    """`elide` that cuts between words where it can, and drops the
    punctuation left before the …."""
    if len(text) <= limit:
        return text
    cut = text[:max(limit - 1, 0)]
    if " " in cut and text[limit - 1] != " ":
        cut = cut[:cut.rindex(" ")]
    return cut.rstrip(" ,.;:-") + "…"


def _utf8(text: str) -> bytes:
    return text.encode("utf-8", errors="replace")


def byte_size(text: str) -> int:
    return len(text) if text.isascii() else len(_utf8(text))


def fits(text: str, budget: int) -> bool:
    """Whether ``text`` is at most ``budget`` bytes: a character is at most four."""
    return 4 * len(text) <= budget or byte_size(text) <= budget


def well_formed(text: str) -> str:
    """``text`` with each lone surrogate replaced by `?`, so any later strict
    UTF-8 encode (a session write, a provider SDK) cannot raise."""
    if text.isascii():
        return text
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return _utf8(text).decode("utf-8")
    return text


def byte_prefix(text: str, budget: int) -> str:
    return _utf8(text)[:max(0, budget)].decode("utf-8", errors="ignore")


def byte_suffix(text: str, budget: int) -> str:
    data = _utf8(text)
    return data[len(data) - max(0, min(budget, len(data))):].decode("utf-8", errors="ignore")


def cap_text(text: str, budget: int, marker: str) -> str:
    """Hard cap including disclosure; use a compact marker for tiny budgets."""
    if fits(text, budget):
        return text
    if byte_size(marker) > budget:
        marker = "[truncated]" if budget >= 11 else "~"
    return byte_prefix(text, budget - byte_size(marker)) + byte_prefix(marker, budget)
