"""Markdown commands: `~/.js/etc/commands/NAME.md` is the command `/NAME`.

Typing `/NAME args` sends the file's body as the user message, with the
arguments substituted in (pi's prompt templates). A project's
`.js/etc/commands/NAME.md` shadows the global one of the same name. Optional YAML
frontmatter may give a `description`; without one, the body's first non-blank
line describes the command.

Placeholders, filled from the arguments split shell-style (quotes group words):

- ``$1``, ``$2`` ... one argument; empty when missing
- ``$@`` and ``$ARGUMENTS`` every argument, space-joined
- ``${N:-default}`` argument N, or ``default`` when it is missing or empty
- ``${@:-default}`` every argument, or ``default`` when there are none
- ``${@:N}`` and ``${@:N:L}`` the arguments from the Nth on, or L of them

Substitution is one pass over the body: text an argument brings in is never
substituted again.
"""

from __future__ import annotations

import contextlib
import functools
import re
from dataclasses import dataclass
from pathlib import Path

import yaml

from . import jail, paths

_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_PLACEHOLDER = re.compile(
    r"\$\$|\$\{(\d+|ARGUMENTS|@):-([^}]*)\}|\$\{@:(\d+)(?::(\d+))?\}|\$(ARGUMENTS|@|\d+)"
)
_FRONTMATTER = re.compile(r"---\r?\n(.*?)^---[ \t]*(?:\r?\n|\Z)", re.DOTALL | re.MULTILINE)
_QUOTED = re.compile(r""""[^"]*"|'[^']*'""")
_WORD = re.compile(rf"((?:{_QUOTED.pattern})*)(\S*)")
_DESCRIPTION_CHARS = 60


@dataclass(frozen=True)
class PromptCommand:
    name: str
    path: Path
    description: str
    body: str


def command_dirs(project_dir: Path) -> tuple[Path, ...]:
    """Where commands live, lowest layer first: global, then each project
    `.js/etc/commands` from the root down to ``project_dir``."""
    homes = (paths.global_commands_dir(),) if paths.uses_home(project_dir) else ()
    return (*homes, *(directory / paths.COMMANDS_REL for directory in paths.project_dirs(project_dir)))


@functools.lru_cache(256)
def _load(path: Path, stamp: tuple[int, int] | None) -> PromptCommand | None:
    """The command in the file at ``path``, read again only when its ``stamp`` is another."""
    try:
        text = jail.named(path).read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError):
        return None
    header, meta = _FRONTMATTER.match(text), None
    if header:
        text = text[header.end():]
        with contextlib.suppress(yaml.YAMLError):
            meta = yaml.safe_load(header[1])
    description = meta.get("description") if isinstance(meta, dict) else None
    if not isinstance(description, str) or not description.strip():
        first = next((line.strip() for line in text.splitlines() if line.strip()), "")
        description = first if len(first) <= _DESCRIPTION_CHARS else first[:_DESCRIPTION_CHARS] + "..."
    return PromptCommand(name=path.stem, path=path, description=description.strip(), body=text)


def discover(project_dir: Path) -> dict[str, PromptCommand]:
    """Every command by name; a project command shadows a global one. Tab
    completion calls this on every key."""
    found: dict[str, PromptCommand] = {}
    for root in command_dirs(project_dir):
        try:
            entries = sorted(root.iterdir())
        except OSError:
            continue
        for path in entries:
            if path.suffix == ".md" and _NAME.match(path.stem) and path.is_file() and (
                    command := _load(path, paths.file_stamp(path))):
                found[command.name] = command
    return found


def split_args(text: str) -> list[str]:
    """Words of ``text``; single or double quotes group a run with spaces, and
    quoted and unquoted pieces with no space between join into one word
    (``"a b"suffix`` is ``a bsuffix``, ``"a""b"`` is ``ab``).

    A quote opens a group only at the start of a word or right after a closed
    group, so an apostrophe inside a word ("don't") is an ordinary character.
    A quote with no closer is taken literally instead of swallowing the rest of
    the line."""
    return [_QUOTED.sub(lambda quoted: quoted[0][1:-1], groups) + rest
            for groups, rest in _WORD.findall(text) if groups or rest]


def substitute(body: str, args: list[str], raw: str | None = None) -> str:
    """``body`` with its placeholders filled from ``args``, in one pass.

    ``$@``/``$ARGUMENTS`` take ``raw``, the argument text as typed, when given,
    so a pasted multi-line argument keeps its line breaks and indentation.
    ``$$`` is a literal ``$``."""
    joined = raw if raw is not None else " ".join(args)

    def fill(match: re.Match) -> str:
        if match[0] == "$$":
            return "$"
        name, default, start, length, simple = match.groups()
        if start is not None:
            first = max(int(start) - 1, 0)
            return " ".join(args[first:first + int(length)] if length else args[first:])
        name = name or simple
        return (joined if name in ("@", "ARGUMENTS") else "".join(args[int(name) - 1:int(name)])) or default or ""

    return _PLACEHOLDER.sub(fill, body)


def expand(line: str, commands: dict[str, PromptCommand]) -> str | None:
    """The user message a `/NAME args` line sends; None when NAME is no command."""
    # Only the one separator after the name goes, so a pasted first line keeps its indentation.
    invocation = re.match(r"\s*/\s*(\S+)\s?(.*)", line, re.DOTALL)
    command = commands.get(invocation[1]) if invocation else None
    if command is None:
        return None
    return substitute(command.body, split_args(invocation[2]), raw=invocation[2]).strip()
