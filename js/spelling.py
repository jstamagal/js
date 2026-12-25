"""The words a name may spell two ways: COLOR is COLOUR.

A setting or /fset entry has one registered name. A name typed, or read
from a jsrc, an fset file, a theme, the environment or `--extra`, finds it
in any spelling `SPELLINGS` pairs, in any case; js prints and saves the
registered name. `fold` is the key two spellings of one name share,
`spellings` the forms of a name an outside source may use, `matches` a
wildcard over names and `continuing` a Tab completion of a name.
"""

from __future__ import annotations

import fnmatch
import re
from collections.abc import Iterable

# Each pair is one word in two spellings, the first the one `fold` keeps.
SPELLINGS: tuple[tuple[str, str], ...] = (("COLOR", "COLOUR"),)

_WORDS = [(re.compile(first, re.IGNORECASE), re.compile(second, re.IGNORECASE), first, second)
          for first, second in SPELLINGS]


def fold(name: str) -> str:
    """``name`` upper-cased with each paired word in its first spelling:
    `colour_error` and `COLOR_ERROR` both fold to `COLOR_ERROR`."""
    upper = name.upper()
    for first, second in SPELLINGS:
        upper = upper.replace(second, first)
    return upper


def _in_case_of(found: str, word: str) -> str:
    if found.isupper():
        return word.upper()
    if found.islower():
        return word.lower()
    return word.capitalize()


def spellings(name: str) -> tuple[str, ...]:
    """``name`` as given, then with every paired word in it written the other
    way, its case kept: `JS_X_COLOR` gives `JS_X_COLOR`, `JS_X_COLOUR`."""
    found = [name]
    for first_word, second_word, first, second in _WORDS:
        for spelled in list(found):
            for pattern, other in ((first_word, second), (second_word, first)):
                if pattern.search(spelled):
                    respelled = pattern.sub(lambda m, other=other: _in_case_of(m.group(0), other), spelled)
                    if respelled not in found:
                        found.append(respelled)
    return tuple(found)


def find(name: str, names: Iterable[str]) -> str | None:
    """The one of ``names`` that ``name`` spells, in any case and spelling;
    None when it spells none of them."""
    key = fold(name)
    return next((known for known in names if fold(known) == key), None)


def matches(pattern: str, name: str) -> bool:
    """Whether wildcard ``pattern`` (`*`, `?`, `[...]`), in any case and
    spelling, matches ``name``."""
    return fnmatch.fnmatchcase(fold(name), fold(pattern))


def continuing(name: str, token: str) -> str | None:
    """The spelling of ``name`` (`spellings`) that begins with ``token`` in any
    case, ``name`` itself first; None when none does. `COLOU` continues as
    `COLOUR_ERROR`, `COLO` as `COLOR_ERROR`."""
    start = token.upper()
    if name.upper().startswith(start):
        return name
    return next((spelled for spelled in spellings(name) if spelled.upper().startswith(start)), None)
