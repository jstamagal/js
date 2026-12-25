"""COLOR and COLOUR are one word in a name: typed names match either spelling;
the registered name is the one js uses."""

from __future__ import annotations

import fnmatch
import re
from collections.abc import Iterable

_WORD = re.compile("(colo)(u?)(r)", re.IGNORECASE)


def fold(name: str) -> str:
    """The key two spellings of one name share."""
    return name.upper().replace("COLOUR", "COLOR")


def spellings(name: str) -> tuple[str, ...]:
    """``name`` as given, then with the word in it written the other way, its
    case kept: `JS_X_COLOR` gives `JS_X_COLOR`, `JS_X_COLOUR`."""
    other = _WORD.sub(lambda found: found[1] + ("" if found[2] else "U" if found[3] == "R" else "u") + found[3], name)
    return (name,) if other == name else (name, other)


def find(name: str, names: Iterable[str]) -> str | None:
    key = fold(name)
    return next((known for known in names if fold(known) == key), None)


def matches(pattern: str, name: str) -> bool:
    return fnmatch.fnmatchcase(fold(name), fold(pattern))


def continuing(name: str, token: str) -> str | None:
    """The spelling of ``name`` that begins with ``token`` in any case, ``name``
    itself first; None when none does. `COLOU` continues as `COLOUR_ERROR`,
    `COLO` as `COLOR_ERROR`."""
    start = token.upper()
    return next((spelled for spelled in spellings(name) if spelled.upper().startswith(start)), None)
