from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass

PATH_ARGS = ("file_path", "path")

_PYTHON_FIRST_LINE = re.compile(r"^\s*(?:\S*/)?python[0-9.]*\b")


@dataclass(frozen=True)
class Presentation:
    # The header shows the first of these arguments that the call carries.
    key: tuple[str, ...] = PATH_ARGS
    # The argument the call carries its program or file body in, shown as a
    # highlighted block under the header instead of on it.
    body: str | None = None
    # The body's lexer; "bash" is read as "python" when its first line runs
    # python. None guesses from the call's path.
    lexer: str | None = None
    # The body is a file's text: numbered rows, even when it is one line.
    body_is_file: bool = False
    said: str | None = None
    # The dim note the header opens its other arguments with: "range", the
    # lines read; "lines", the body's line count; "edits", how many `edits`
    # the call carries.
    note: str | None = None
    # How the result reads: "text"; "command", a `shell=… exit=…` envelope
    # around stdout and stderr; "file", a `read`'s lines of a file; "diff",
    # an `edit`'s summary over a unified diff.
    result: str = "text"
    # What the row of a run of calls counts this call as, a key of
    # `tool_display.COUNTED`, or a function of its arguments giving one;
    # "" counts it by the tool's name.
    counts: str | Callable[[dict], str] = ""
    live: bool = False
    # The result names the files the call wrote, a path a line: on the
    # screen each image among them, and a video's first frame, is drawn under
    # the exchange (GENERATE_PREVIEW).
    pictures: bool = False

    def language(self, body: str) -> str | None:
        if self.lexer == "bash" and _PYTHON_FIRST_LINE.match(body.lstrip().split("\n", 1)[0]):
            return "python"
        return self.lexer


GENERIC = Presentation()


_PROGRAMS = {
    **dict.fromkeys(("grep", "rg", "ag", "ack", "find", "fd", "git grep"), "search"),
    **dict.fromkeys(("cat", "head", "tail", "less", "nl", "wc", "bat", "sed"), "read"),
    **dict.fromkeys(("ls", "tree", "du", "eza"), "list"),
}
# Guess at writes: >, tee, sed -i, find -delete or -exec; misses 1> and &>.
_WRITES = r"(?<![0-9&])>>?\s*(?!/dev/null\b|&)\S|\btee\b|\bsed\s+(?:-\w+\s+)*-i|\s-(?:delete|exec)\b"


def command_counts(args: dict) -> str:
    command = args.get("command")
    if not isinstance(command, str) or re.search(_WRITES, command):
        return "run"
    for part in re.split(r"\s*(?:&&|\|\||;|\||\n)\s*", command.strip()):
        words = part.split()
        if words and words[0] not in ("cd", "export", "set", "echo"):
            return _PROGRAMS.get(" ".join(words[:2])) or _PROGRAMS.get(words[0], "run")
    return "run"
