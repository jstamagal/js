"""How a tool call came out: ok, an answer of no, or an error.

Every place that shows or counts a call's outcome reads it here: the tool row
and its fold row (`js.tool_display`, `js.console`), `--json-stream`'s
`tool_result` (`js.headless`), the `tool_ok` events, `session.txt` and
`js.toolstats`.

error  The tool or the command failed. A result that says ERROR or is marked
       `is_error` (a command that ran is read by its exit, whatever it
       printed): a refused, unknown or malformed call; a `read` of a file
       that is not there; a `patch` that did not apply; a `fetch` that got an
       HTTP error status (a 404 included) or timed out. A shell command whose
       exit is not 0 and not an answer, among them one killed at its deadline
       (SHELL_KILL_UNFINISHED), which ends on a signal.
no     The command worked and its exit says no: the command that set the exit
       is one SHELL_ANSWER_EXITS lists with that exit (rg 1, diff 1, test 1,
       ...), as `answer` decides from the call's command. The model is not
       told; only the row and the counts show it.
ok     Anything else. Among them a shell job stopped with action="kill" (the
       kill was asked for; its result opens with the `killed handle` line).

Only the result of a tool whose result is a command's (`Presentation.result`
"command", as the shell tool's) is read for the `[exit N, X.Xs]` line it ends
with: a file that `read` returns may hold the same text.
`tool_screen.outcome_of` reads a call's outcome by its tool's name.
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass
from pathlib import Path
from typing import Any

OK = "ok"
NO = "no"
ERROR = "error"

# The last line of a finished shell command's result: its exit and how long it ran.
SHELL_EXIT = re.compile(r"\[exit (-?\d+), \d+(?:\.\d+)?s\]")
# How the result of a shell job stopped with action="kill" opens.
KILLED = "killed handle "


@dataclass(frozen=True)
class Outcome:
    state: str          # OK, NO or ERROR
    words: str = ""     # for NO: what the exit means ("no match")


def shell_exit(text: str) -> tuple[int, str] | None:
    """A finished shell result's exit and the text before its exit line; None
    for text that does not end with one."""
    end = len(text) - text.endswith("\n")
    start = text.rfind("\n", 0, end) + 1
    found = SHELL_EXIT.fullmatch(text, start, end)
    return None if found is None else (int(found.group(1)), text[:start])


def _answer_table() -> Any:
    """SHELL_ANSWER_EXITS as it is set now."""
    from .. import settings as _settings, turn_settings

    return turn_settings.answer_exits(_settings.live_value("SHELL_ANSWER_EXITS"))


def of_text(text: str, is_error: bool, *, command: bool, script: str = "", answers: Any = None) -> Outcome:
    """The outcome of a result whose text is ``text``; ``is_error`` is whether
    the result says it is an error, ``command`` whether the tool's result is
    a command's, ``script`` the command the call ran and ``answers``
    SHELL_ANSWER_EXITS (default: as it is set now)."""
    if is_error:
        return Outcome(ERROR)
    shell = shell_exit(text) if command else None
    if shell is None:
        return Outcome(OK)
    code, output = shell
    if code == 0 or text.startswith(KILLED):
        return Outcome(OK)
    if script:
        answered = answer(script, code, output, _answer_table() if answers is None else answers)
        if answered is not None:
            return Outcome(NO, answered[1])
    return Outcome(ERROR)


_ASSIGNMENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")


# Commands that run the command after them and pass its exit on, and their
# options that take a value.
_WRAPPERS = {"env": {"-u", "--unset", "-C", "--chdir"}, "nice": {"-n", "--adjustment"},
             "nohup": set(), "time": set(), "exec": {"-a"}, "stdbuf": {"-i", "-o", "-e"},
             "timeout": {"-s", "--signal", "-k", "--kill-after"}}
# Options of a program that take the next word as their value, skipped when
# finding the program's subcommand (`git -C DIR grep`).
_SUBCOMMAND_VALUE_OPTIONS = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace"})


# A conservative lexer for simple command lists. Operators are separate
# tokens only outside quotes and escapes. Unsupported syntax leaves one
# unmatched character and makes the result unavailable for attribution.
_SHELL_TOKEN = re.compile(
    r"""[ \t]+|(?P<comment>\#[^\n]*)"""
    r"""|(?P<operator><<<?|>&|<&|>>?|\|&|\|\||&&|[|&;<>\n])"""
    r"""|(?P<word>(?:'[^']*'|"(?:[^"\\$`]|\\.)*"|\\[^\n]|[^ \t\n\r'";&|<>()$\\`])+)"""
)
_LIST_JOINS = frozenset({";", "\n"})
_PIPE_JOINS = frozenset({"|", "|&"})
_REDIRECTS = frozenset({">", ">>", "<", ">&", "<&"})
_CONTINUATION = _PIPE_JOINS | {"&&", "||"}
_RESERVED = frozenset({
    "!", "{", "}", "if", "then", "elif", "else", "fi", "while", "until",
    "for", "select", "case", "esac", "do", "done", "function", "coproc",
})


def _simple_commands(command: str) -> list[tuple[list[str], bool, str]]:
    """Commands paired with their redirection flag and following operator."""
    commands: list[tuple[list[str], bool, str]] = []
    words: list[str] = []
    redirected = False
    offset = 0
    while offset < len(command):
        match = _SHELL_TOKEN.match(command, offset)
        if match is None:
            return []
        offset = match.end()
        kind, value = match.lastgroup, match.group()
        if kind == "word":
            words.append(shlex.split(value)[0])
        elif kind == "operator":
            if value in _REDIRECTS:
                redirected = True
            elif words and value in (_LIST_JOINS | _CONTINUATION):
                if words[0] in _RESERVED:
                    return []
                commands.append((words, redirected, value))
                words, redirected = [], False
            elif value != "\n" or redirected:
                return []
    if words and words[0] not in _RESERVED:
        commands.append((words, redirected, ""))
    elif redirected or words or (commands and commands[-1][2] in _CONTINUATION):
        return []
    return commands


def _unwrapped(words: list[str]) -> list[str]:
    """``words`` without leading NAME=value assignments and the wrappers that
    run the command after them (`timeout 30 rg …` is `rg …`)."""
    while words:
        if _ASSIGNMENT_RE.match(words[0]):
            words = words[1:]
            continue
        valued = _WRAPPERS.get(Path(words[0]).name)
        if valued is None:
            return words
        wrapper, words = Path(words[0]).name, words[1:]
        while words and (words[0].startswith("-") or _ASSIGNMENT_RE.match(words[0])):
            if wrapper == "exec" and words[0] not in {"-a", "-c", "-l", "--"}:
                return []
            words = words[2:] if words[0] in valued else words[1:]
        if wrapper == "timeout" and words:
            words = words[1:]  # the duration
    return words


def _command_keys(words: list[str]) -> tuple[str, ...]:
    """How SHELL_ANSWER_EXITS can name the command ``words`` run: the
    program and its subcommand, then the program alone."""
    program = Path(words[0]).name
    rest = iter(words[1:])
    for word in rest:
        if word in _SUBCOMMAND_VALUE_OPTIONS:
            next(rest, None)
        elif not word.startswith("-"):
            return (f"{program} {word}", program)
    return (program,)


def _meaning(words: list[str], returncode: int, answers: dict) -> tuple[str, str] | None:
    """(key, words) of the table entry for ``words`` exiting ``returncode``."""
    for key in _command_keys(words):
        exits = answers.get(key)
        meaning = exits.get(returncode) if isinstance(exits, dict) else None
        if isinstance(meaning, str) and meaning:
            return key, meaning
    return None


def _quiet_pipeline_stage(words: list[str]) -> bool:
    """Forms whose ordinary failures write a diagnostic."""
    program, *args = words
    if program in {"true", ":", "echo"}:
        return True
    if program == "printf":
        return bool(args and re.fullmatch(r"(?:[^%*?\[\]{}~]|%[s%])+", args[0])
                    and not args[0].startswith("-"))
    if program == "cat":
        return all(arg == "-" or not arg.startswith("-") for arg in args)
    if program == "head":
        return (not args
                or (len(args) == 1 and re.fullmatch(r"-[0-9]+", args[0]) is not None)
                or (len(args) == 2 and args[0] in {"-n", "-c"} and args[1].isascii()
                    and args[1].isdecimal()))
    return False


def _pipeline_answer(commands: list[tuple[list[str], bool, str]], returncode: int,
                     answers: dict) -> tuple[str, str] | None:
    """A plain pipeline whose last stage is the candidate and whose other
    stages are diagnostic: a pipeline exits with its last stage's status."""
    if not 0 < returncode < 126:
        return None
    candidate = None
    last = len(commands) - 1
    for index, (raw, redirected, join) in enumerate(commands):
        if redirected or (index < last and join != "|"):
            return None
        words = _unwrapped(raw)
        if not words:
            return None
        meaning = _meaning(words, returncode, answers)
        if meaning is not None:
            if candidate is not None or index < last:
                return None
            candidate = meaning
        elif not _quiet_pipeline_stage(raw):
            return None
    return candidate


# What bash (failglob) and zsh (nomatch) print when a glob matches nothing
# and the command after it never starts: "bash: line 1: no match: *.x",
# "zsh:1: no matches found: *.x".
_SHELL_NO_MATCH = re.compile(r"^\S*sh\b[^\n]*: no match(?:es found)?: ", re.MULTILINE)


def _said_failure(commands: list[tuple[list[str], bool, str]], output: str) -> bool:
    """Whether ``output`` holds a diagnostic from one of ``commands``: a line
    opening with its name ("cat: x: No such file", "bash: line 1: printf: …")."""
    names = {Path(words[0]).name for raw, _, _ in commands for words in (raw, _unwrapped(raw)) if words}
    if not names:
        return False
    alternatives = "|".join(map(re.escape, sorted(names)))
    said = re.compile(rf"^(?:[^:\n]*: (?:line \d+: )?)?(?:{alternatives}): ", re.MULTILINE)
    return said.search(output) is not None


def answer(command: str, returncode: int, output: str, answers: Any) -> tuple[str, str] | None:
    """(key, words) of the SHELL_ANSWER_EXITS entry when a simple command
    list explains ``returncode``; ``output`` is what it printed (stderr
    merged in)."""
    if not returncode or not isinstance(answers, dict):
        return None
    commands = _simple_commands(command)
    if not commands or any(join in {"|&", "||"} for _, _, join in commands):
        return None
    # A glob can fail in the shell before the named command starts, and an
    # earlier command can fail and say so: either leaves its line in the output.
    if _SHELL_NO_MATCH.search(output) or _said_failure(commands[:-1], output):
        return None
    if any(join == "|" for _, _, join in commands):
        return _pipeline_answer(commands, returncode, answers)
    candidates: list[tuple[str, str]] = []
    for index, (raw, redirected, join) in enumerate(commands):
        words = _unwrapped(raw)
        if not words:
            return None
        if index < len(commands) - 1:
            if join in _LIST_JOINS and raw[0] in {"echo", "printf", "true", ":"}:
                candidates.clear()
                continue
            if join != "&&":
                return None
            if not redirected and raw in (["true"], [":"]):
                continue
        if redirected:
            return None
        if meaning := _meaning(words, returncode, answers):
            candidates.append(meaning)
        elif not (index == len(commands) - 1 and returncode == 1 and raw[0] == "echo" and candidates):
            return None
    if candidates and all(meaning == candidates[-1] for meaning in candidates):
        return candidates[-1]
    return None
