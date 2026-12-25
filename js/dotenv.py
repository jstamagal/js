"""`.env` loading for js.

Tool keys (`SERPER_API_KEY`, `CONTEXT7_API_KEY`, ...) are read
straight from `os.environ` at call time.  Launching through `just run` picked
those up from a `.env` because the justfile sets `dotenv-load`; a bare `js` on
PATH did not.  This module closes that gap so both entry points see the same
keys.

Precedence: the real process environment always wins.  A `.env` only fills
names that are unset, so `SERPER_API_KEY=x js ...` still beats the file.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

from . import atomic, config, paranoid, paths as _paths, setting_layers, settings as _settings

FILENAME = ".env"

# The quoted value a text starts with: up to the first quote with nothing but
# a comment after it, one between double quotes not escaped.
_SINGLE_QUOTED = re.compile(r"'(.*?)'(?=\s*(?:#|\Z))", re.DOTALL)
_DOUBLE_QUOTED = re.compile(r'"((?:\\["\\/bfnrt]|[^"]|"(?!\s*(?:#|\Z)))*+)"')
_ESCAPE = re.compile(r'\\(?:(["\\/])|([bfnrt])|u([0-9A-Fa-f]{4}))')
_CONTROLS = {"b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}


def _unescaped(text: str) -> str:
    """``text`` with JSON's escapes decoded (`\\uXXXX` with four hex digits, a
    surrogate pair as one character); any other backslash is kept as it is.
    Raises ValueError when that gives NUL or a lone surrogate, which no
    environment variable can hold."""
    decoded = _ESCAPE.sub(lambda m: m[1] or _CONTROLS.get(m[2]) or chr(int(m[3], 16)), text)
    # A \uD83D\uDE00 pair becomes one character; a lone surrogate raises.
    decoded = decoded.encode("utf-16", "surrogatepass").decode("utf-16")
    if "\0" in decoded:
        raise ValueError("NUL in a .env value")
    return decoded


def _unquote(value: str) -> str:
    """The value of one assignment. A quoted value runs to the first closing
    quote with nothing but a comment after it; without one it reads as
    unquoted text. Raises ValueError for a double-quoted value no
    environment variable can hold."""
    quoted = value.lstrip()
    if found := _DOUBLE_QUOTED.match(quoted):
        return _unescaped(found[1])
    if found := _SINGLE_QUOTED.match(quoted):
        return found[1]
    # Unquoted values stop at a whitespace-separated comment.
    return re.split(r"\s+#", value, maxsplit=1)[0].strip()


def _assignment(raw: str) -> tuple[str, str] | None:
    """One `.env` line as (name, the text after `=`); None for a blank line,
    a comment or a line that assigns nothing."""
    line = raw.strip()
    if not line or line.startswith("#"):
        return None
    line = re.sub(r"^export[ \t]+", "", line, count=1)
    name, sep, value = line.partition("=")
    name = name.strip()
    if not sep or not name:
        return None
    return name, value


def parse(text: str) -> dict[str, str]:
    """Parse `.env` text into a mapping. Malformed lines are skipped."""
    out: dict[str, str] = {}
    for raw in text.splitlines():
        found = _assignment(raw)
        if found is None:
            continue
        name, value = found
        try:
            out[name] = _unquote(value)
        except ValueError:
            continue
    return out


def quoted(value: str) -> str:
    """``value`` as `parse` reads it back: bare when it can be, else a JSON
    string, which keeps spaces, `#` and quotes."""
    if value and not any(ch.isspace() or ch in "#'\"" for ch in value):
        return value
    return json.dumps(value, ensure_ascii=True)


def set_value(path: Path, name: str, value: str | None) -> bool:
    """Set ``name`` to ``value`` in the `.env` at ``path`` (None takes it
    out): its first assignment line is rewritten where it stands, any later
    one is dropped, and with none the line is appended. Every other line
    stays as it was. The file is replaced whole and left mode 600. Whether
    it changed."""
    target = path.resolve(strict=False)
    try:
        text = target.read_text(encoding="utf-8", errors="surrogateescape")
    except FileNotFoundError:
        if value is None:
            return False
        text = ""
    lines = text.splitlines(keepends=True)
    out: list[str] = []
    placed = False
    for raw in lines:
        found = _assignment(raw)
        if found is None or found[0] != name:
            out.append(raw)
            continue
        if value is not None and not placed:
            lead = "export " if raw.lstrip().startswith("export") else ""
            out.append(f"{lead}{name}={quoted(value)}\n")
            placed = True
    if value is not None and not placed:
        if out and not out[-1].endswith("\n"):
            out[-1] += "\n"
        out.append(f"{name}={quoted(value)}\n")
    after = "".join(out)
    if after == text and target.exists():
        return False
    atomic.write(target, after.encode("utf-8", "surrogateescape"), mode=0o600)
    return True


def candidate_files(cwd: Path | None = None, *, settings: dict | None = None) -> list[Path]:
    """`.env` files to consult, highest precedence first.

    `cwd/.env` first, then each parent up to the filesystem root, then the
    global `~/.js/etc/auth/.env` last.  `load()` fills with setdefault, so the
    nearest file wins and the global one only supplies what nothing else did.
    """
    start = (cwd or Path.cwd()).resolve(strict=False)
    directories = (start, *start.parents) if _settings.knob(settings, "DOTENV_WALK_UP") else (start,)
    return list(dict.fromkeys([*(parent / FILENAME for parent in directories), _paths.global_env_file()]))


def load(cwd: Path | None = None, environ: dict[str, str] | None = None, *, settings: dict | None = None,
         jailed: bool = False) -> list[Path]:
    """Fill unset env names from `.env` files. Returns the files that applied.

    ``jailed``: ``cwd`` is the DIR of a `js -C DIR` run. Its own `.env` is a
    file the jail lets tools write, so it fills only the environment of the
    processes those tools start (`paranoid.give_jailed`), nearest winning as
    ever; the files above DIR and the global one fill js's as before."""
    if settings is None:
        try:
            settings = config.run_settings(cwd, held=True)
        except ValueError:
            # A bad setting is reported where startup loads settings; the
            # .env files load with the shipped DOTENV_WALK_UP.
            settings = None
    env = os.environ if environ is None else environ
    inside = (cwd or Path.cwd()).resolve(strict=False) / FILENAME if jailed else None
    applied: list[Path] = []
    given: dict[str, int] = {}
    for path in candidate_files(cwd, settings=settings):
        if path == inside and not path.resolve().is_relative_to(path.parent):
            continue    # a link out, which a jailed program may have made
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        values = parse(text)
        if not values:
            continue
        applied.append(path)
        if path == inside:
            paranoid.give_jailed(values)
            continue
        for name, value in values.items():
            # A js started by js has the names its parent filled already.
            if env.setdefault(name, value) == value:
                given.setdefault(name, len(applied))
    if env is os.environ:
        setting_layers.FROM_DOTENV = given
    return applied
