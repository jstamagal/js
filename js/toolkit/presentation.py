"""How the screen shows a tool: the `Presentation` each tool declares, and
its result parsed into what the screen draws."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .. import settings as _settings

PATH_ARGS = ("file_path", "path")

# What a bookkeeping call's row says after the tool's name (`Presentation.row`):
# what the call did (an action and its handle), and how it came out.
Row = tuple[str, str]

class BookkeepingText(str):
    """Tool text with the row or result detail chosen by the tool that produced it."""

    def __new__(cls, text: str, *, row: Row | None = None, show_details: bool = False):
        result = super().__new__(cls, text)
        result.row = row
        result.show_details = show_details
        return result

    def with_text(self, text: str) -> BookkeepingText:
        return BookkeepingText(text, row=self.row, show_details=self.show_details)


_PYTHON_FIRST_LINE = re.compile(r"^\s*(?:\S*/)?python[0-9.]*\b")


@dataclass(frozen=True)
class Presentation:
    """How the screen shows one tool's calls and results, declared on its
    `Tool` row. The default is how a tool the screen knows nothing about is
    shown: its path on the header, every other argument listed, its result
    as text."""

    # The arguments that tell one call from another on the header: the first
    # of these that the call carries.
    key: tuple[str, ...] = PATH_ARGS
    # The argument the call carries its program or file body in, shown as a
    # highlighted block under the header instead of on it.
    body: str | None = None
    # The body's lexer; "bash" is read as "python" when its first line runs
    # python. None guesses from the call's path.
    lexer: str | None = None
    # The body is a file's text: numbered rows, even when it is one line.
    body_is_file: bool = False
    # Arguments the header leaves out below TOOLS_DISPLAY 3: text the result's
    # diff or the header's note shows.
    unlisted: tuple[str, ...] = ()
    # The argument holding what the call says: left off the header and shown
    # at TOOLS_DISPLAY 1 in place of the result, which only acknowledges it.
    said: str | None = None
    # The dim note the header opens its other arguments with: "range", the
    # line or byte range read; "lines", the body's line count; "edits", how
    # many `edits` the call carries.
    note: str | None = None
    # What TOOLS_DISPLAY 1 shows of a call (`call_kind`): "loud", "command"
    # or "diff".
    kind: str = "loud"
    # The row of a call made only to look at or steer the caller's own work,
    # its bookkeeping: TOOLS_DISPLAY 1 shows such a call as one row, the
    # tool's name and then `row(args, text)`, what the call did and how it
    # came out, its result folded behind the fold_toggle key. ``text``
    # is None while the call runs, then its result's text. None for a call
    # of the tool that is not bookkeeping.
    row: Callable[[dict, str | None], Row | None] | None = None
    # True when a call with these arguments, under these settings, is quiet.
    quiet_when: Callable[[dict, Any], bool] | None = None
    # How the result reads: "text"; "command", a `shell=… exit=…` envelope
    # around stdout and stderr; "file", a `read`'s numbered `N|` rows;
    # "diff", a `patched …` summary over a unified diff.
    result: str = "text"
    # What the row of a run of calls counts this call as, a key of
    # `tool_display.COUNTED`, or a function of its arguments giving one;
    # "" counts it by the tool's name.
    counts: str | Callable[[dict], str] = ""
    # The tail of its output shows while it runs.
    live: bool = False
    # The result names the files the call wrote, a path a line: on the
    # screen each image among them, and a video's first frame, is drawn under
    # the exchange (GENERATE_PREVIEW).
    pictures: bool = False

    def language(self, body: str) -> str | None:
        """The lexer of the call's `body`; None when the path should tell."""
        if self.lexer == "bash" and _PYTHON_FIRST_LINE.match(body.lstrip().split("\n", 1)[0]):
            return "python"
        return self.lexer


GENERIC = Presentation()


def outcome(text: str, *, drop: str = "") -> str:
    """How a result came out, in a few words: its first line up to the
    first `; `, less a closing full stop and a leading ``drop``."""
    line = next((line.strip() for line in text.split("\n") if line.strip()), "")
    line = line.split("; ", 1)[0].rstrip(".")
    if drop and line.startswith(drop):
        line = line[len(drop):].lstrip(" :")
    return line


def said_row(about: str | Callable[[dict], str] = "") -> Callable[[dict, str | None], Row]:
    """A row whose outcome is what the result says first (`outcome`), after
    ``about``: fixed words, or words made from the call's arguments."""
    def row(args: dict, text: str | None) -> Row:
        return (about(args) if callable(about) else about), ("" if text is None else outcome(text))
    return row


def listed_names(settings: Any, key: str) -> frozenset[str]:
    """The names list setting ``key`` holds as it is drawn now (`settings.display_value`)."""
    value = _settings.display_value(settings if isinstance(settings, dict) else None, key)
    return frozenset(str(item) for item in value) if isinstance(value, (list, tuple)) else frozenset()


# The arguments that make a command that looks around change something.
_CHANGES = {
    "find": re.compile(r"-(?:delete|exec|ok|fprint|fls)"),
    "fd": re.compile(r"-[a-z]*[xX]|--exec"),
    "sort": re.compile(r"-[a-zA-Z]*o|--output"),
    "tree": re.compile(r"-o"),
    "git branch": re.compile(r"-[a-z]*[dDmMcCfu]|--(?:delete|move|copy|force|set-|unset-|edit-)|[^-]"),
}
_SHELL_JOIN = re.compile(r"\s*(?:&&|\|\||;|\|)\s*")


def looks_around(args: dict, settings: Any) -> bool:
    """A call whose shell command is made only of SHELL_QUIET commands,
    writing nowhere and running nothing else."""
    command = args.get("command")
    if not isinstance(command, str) or not command.strip() or re.search(r"[\n>`]|\$\(|<\(|(?<!&)&(?!&)", command.strip()):
        return False
    quiet = listed_names(settings, "SHELL_QUIET")
    for part in _SHELL_JOIN.split(command.strip()):
        words = part.split()
        if not words or (words[0] not in quiet and " ".join(words[:2]) not in quiet):
            return False
        changes = _CHANGES.get(words[0]) or _CHANGES.get(" ".join(words[:2]))
        if changes and any(map(changes.match, words[2 if words[0] == "git" else 1:])):
            return False
    return True


# What a shell command counts as (`Presentation.counts`) by the program it runs; any other is "run".
_PROGRAMS = {
    **dict.fromkeys(("grep", "rg", "ag", "ack", "find", "fd", "git grep"), "search"),
    **dict.fromkeys(("cat", "head", "tail", "less", "nl", "wc", "bat", "sed"), "read"),
    **dict.fromkeys(("ls", "tree", "du", "eza"), "list"),
}
# It writes a file, so it is no reading: a redirect (not to /dev/null or another stream), tee, sed -i, find -delete.
_WRITES = re.compile(r"(?<![0-9&])>>?\s*(?!/dev/null\b|&)\S|\btee\b|\bsed\s+(?:-\w+\s+)*-i|\s-(?:delete|exec)\b")


def command_counts(args: dict) -> str:
    """What a call's shell command counts as, by the first program in it that is not `cd` or `export`."""
    command = args.get("command")
    if not isinstance(command, str) or _WRITES.search(command):
        return "run"
    for part in re.split(r"\s*(?:&&|\|\||;|\||\n)\s*", command.strip()):
        words = part.split()
        if words and words[0] not in ("cd", "export", "set", "echo"):
            return _PROGRAMS.get(" ".join(words[:2])) or _PROGRAMS.get(words[0], "run")
    return "run"
