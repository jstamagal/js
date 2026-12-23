"""`.env` loading for js.

Tool keys (`TAVILY_API_KEY`, `EXA_API_KEY`, `SERPER_API_KEY`, ...) are read
straight from `os.environ` at call time.  Launching through `just run` picked
those up from a `.env` because the justfile sets `dotenv-load`; a bare `js` on
PATH did not.  This module closes that gap so both entry points see the same
keys.

Precedence: the real process environment always wins.  A `.env` only fills
names that are unset, so `TAVILY_API_KEY=x js ...` still beats the file.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path

from . import config, paranoid, paths as _paths, settings as _settings

FILENAME = ".env"

_ESCAPES = {'"': '"', "\\": "\\", "/": "/", "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}


def _closes(tail: str) -> bool:
    """Whether a quote with ``tail`` after it ends the value: nothing or a comment follows."""
    tail = tail.lstrip()
    return not tail or tail.startswith("#")


def _double_quoted(quoted: str) -> str | None:
    """The value of ``quoted``, which starts with a double quote, up to the
    first unescaped quote with nothing but a comment after it; None when
    there is none. JSON's escapes are decoded (`\\uXXXX` with four hex digits,
    a surrogate pair as one character); any other backslash, and any other
    character, is kept as it is. Raises ValueError when the value holds NUL
    or a lone surrogate, which no environment variable can."""
    out: list[str] = []
    index = 1
    while index < len(quoted):
        char = quoted[index]
        if char == '"' and _closes(quoted[index + 1:]):
            break
        if char == "\\" and index + 1 < len(quoted):
            follower = quoted[index + 1]
            if follower in _ESCAPES:
                out.append(_ESCAPES[follower])
                index += 2
                continue
            digits = quoted[index + 2:index + 6]
            if follower == "u" and re.fullmatch(r"[0-9A-Fa-f]{4}", digits):
                out.append(chr(int(digits, 16)))
                index += 6
                continue
        out.append(char)
        index += 1
    else:
        return None
    # A \uD83D\uDE00 pair becomes one character; a lone surrogate raises.
    decoded = "".join(out).encode("utf-16", "surrogatepass").decode("utf-16")
    if "\0" in decoded:
        raise ValueError("NUL in a .env value")
    return decoded


def _unquote(value: str) -> str:
    """The value of one assignment. A quoted value runs to the first closing
    quote with nothing but a comment after it; without one it reads as
    unquoted text. Raises ValueError for a double-quoted value no
    environment variable can hold."""
    quoted = value.lstrip()
    if quoted.startswith('"'):
        decoded = _double_quoted(quoted)
        if decoded is not None:
            return decoded
    elif quoted.startswith("'"):
        for index in range(1, len(quoted)):
            if quoted[index] == "'" and _closes(quoted[index + 1:]):
                return quoted[1:index]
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


def _rewrite(path: Path, name: str, value: str | None) -> bool:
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
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix=f".{target.name}.", dir=target.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", errors="surrogateescape") as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(after)
        os.replace(temp, target)
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise
    return True


def set_value(path: Path, name: str, value: str) -> bool:
    """Write `name=value` into the `.env` at ``path``, in place of the line
    that sets ``name`` now, else at the end; the file is made when there is
    none. Whether it changed."""
    return _rewrite(path, name, value)


def unset(path: Path, name: str) -> bool:
    """Take every line that sets ``name`` out of the `.env` at ``path``.
    Whether there was one."""
    return _rewrite(path, name, None)


def candidate_files(cwd: Path | None = None, *, settings: dict | None = None) -> list[Path]:
    """`.env` files to consult, highest precedence first.

    `cwd/.env` first, then each parent up to the filesystem root, then the
    global `~/.js/etc/auth/.env` last.  `load()` fills with setdefault, so the
    nearest file wins and the global one only supplies what nothing else did.
    """
    start = (cwd or Path.cwd()).resolve(strict=False)
    directories = (start, *start.parents) if _settings.knob(settings, "DOTENV_WALK_UP") else (start,)
    files: list[Path] = [parent / FILENAME for parent in directories]
    files.append(_paths.global_env_file())
    seen: set[Path] = set()
    return [path for path in files if not (path in seen or seen.add(path))]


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
    for path in candidate_files(cwd, settings=settings):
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
            env.setdefault(name, value)
    return applied
