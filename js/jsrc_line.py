"""How one jsrc line reads, typed or in a file: its first word and the rest
(`first_word`), its verb and argument (`split_command`), the `{ }` block of
commands an `on` line may hold over several lines (`commands_in`, `read_block`),
and a string value spelled as a JSON string literal (`line_literal`,
`from_line_literal`)."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator


def first_word(text: str) -> tuple[str, str]:
    """The first word of ``text`` and the rest after it, stripped, split at
    any run of whitespace: how `set`, `fset`, `on` and every command line,
    typed or in a jsrc, are read."""
    parts = text.strip().split(maxsplit=1)
    if not parts:
        return "", ""
    return parts[0], parts[1].strip() if len(parts) > 1 else ""


def split_command(line: str) -> tuple[str, str] | None:
    """``(verb, arg)`` for a command line, or None for a blank/comment line.
    One leading ``/`` is stripped: it is required at the input line and
    optional everywhere else."""
    body = line.strip()
    if body.startswith("/"):
        body = body[1:].lstrip()
    if not body or body.startswith("#"):
        return None
    verb, arg = first_word(body)
    return verb.lower(), arg


# What an `on` line has before the block of its handler: the event, an `=`, a quoted pattern.
_BEFORE_BLOCK = re.compile(r'\S+\s+(?:=\s*)?(?:"(?:\\"|[^"])*"\s*)?(?=\{)')


def commands_in(text: str) -> Iterator[tuple[int, str]]:
    """The commands of a jsrc's ``text``, each with the number of the line it
    starts on: one a line, but an `on` line whose block stays open goes on to
    the line that closes it, or to the end when none does."""
    lines = text.splitlines()
    at = 0
    while at < len(lines):
        number, line = at + 1, lines[at]
        verb, arg = split_command(line) or ("", "")
        if verb == "on" and (before := _BEFORE_BLOCK.match(arg)):
            rest = "\n".join([arg[before.end():], *lines[at + 1:]])
            _commands, after = read_block(rest) or ([], "")
            block = rest[:len(rest) - len(after)] + after.partition("\n")[0]
            line = f"on {before[0]}{block}"
            at += block.count("\n")
        at += 1
        yield number, line


def read_block(text: str) -> tuple[list[str], str] | None:
    """The commands of the `{ }` block ``text`` starts with, and what follows
    it; None while nothing closes it. A new line or a `;` ends a command, and a
    `#` where one would start is a comment to the end of its line. A block
    inside a command stays as written. A backslash before a `;`, `{` or `}`
    makes it a plain character."""
    commands, command = [], ""
    depth, at = 0, 0
    starts = False  # whether a command would start here
    while at < len(text):
        char, piece = text[at], text[at]
        if char == "#" and starts:
            at = text.find("\n", at)
            if at < 0:
                return None
            continue
        if char == "\\":
            piece = text[at:at + 2]
            starts = False
        elif char == "{":
            depth += 1
            starts = depth == 1
        elif char == "}":
            depth -= 1
            if not depth:
                return [each for each in (*commands, command.strip()) if each], text[at + 1:]
        elif char in "\n;":
            starts = True
        elif char.isspace():
            starts = starts or text[at - 1] == "{"
        else:
            starts = False
        at += len(piece)
        if depth == 1 and char in "\n;":
            commands.append(command.strip())
            command = ""
        elif depth > 1 or char != "{":
            command += piece[1:] if depth == 1 and piece in ("\\;", "\\{", "\\}") else piece
    return None


def handler_commands(handler: str) -> list[str]:
    """The commands an `on` handler runs, in order: itself, or those of its block."""
    if not handler.startswith("{"):
        return [handler]
    commands, _rest = read_block(handler) or ([], "")
    return [each for command in commands for each in handler_commands(command)]


# What a jsrc line cannot hold as it is: a break `str.splitlines` splits a
# file at, or space at either end, which a command strips; nor an empty
# value, which a command reads as none. A value that starts with a quote is
# quoted too, so it never reads as a literal.
_UNHELD = re.compile("[\n\r\v\f\x1c\x1d\x1e\x85  ]|^\\s|\\s$|^\"")


def line_literal(text: str) -> str:
    """``text`` as one jsrc line holds it: as it is, or, when a line cannot
    hold it as it is, a JSON string literal, every break in it escaped."""
    if text and not _UNHELD.search(text):
        return text
    quoted = json.dumps(text, ensure_ascii=False)
    for char in "\x85  ":
        quoted = quoted.replace(char, f"\\u{ord(char):04x}")
    return quoted


def from_line_literal(text: str) -> str:
    """A string value as a jsrc line or a typed command gives it: a JSON
    string literal is the string it spells (`line_literal`), anything else
    is itself."""
    if len(text) >= 2 and text.startswith('"') and text.endswith('"'):
        try:
            value = json.loads(text)
        except ValueError:
            return text
        if isinstance(value, str):
            return value
    return text
