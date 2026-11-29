"""How a tool call came out: ok, an answer of no, or an error.

Every place that shows or counts a call's outcome reads it here: the tool row
and its fold row (`js.tool_display`, `js.console`), `--json-stream`'s
`tool_result` (`js.headless`), the `tool_ok` events, `session.txt` and
`js.toolstats`.

error  The tool or the command failed. A result that says ERROR or is marked
       `is_error`: a refused, unknown or malformed call; a `read` of a file
       that is not there; a `patch` that did not apply; a `fetch` that got an
       HTTP error status (a 404 included) or timed out. A shell command whose
       exit is not 0 and not an answer, among them one killed at its deadline
       (SHELL_KILL_UNFINISHED), which ends on a signal.
no     The command worked and its exit says no: the command that set the exit
       is one SHELL_ANSWER_EXITS lists with that exit (rg 1, diff 1, test 1,
       ...), as `shell.answer` decides. The shell result carries what it
       means in an `answer=` line, which is what tells the model the exit is
       not a failure.
ok     Anything else. Among them a shell job stopped with action="kill" (the
       kill was asked for; its result opens with the `killed handle` line, not
       the shell header) and exit 141 from SIGPIPE when the last stage stopped
       reading early, which the result notes as complete output.

Only the result of a tool whose result is a command's (`Presentation.result`
"command", as the shell tool's) is read for the shell header: a file that
`read` returns may hold the same text. `tool_screen.outcome_of` reads a call's
outcome by its tool's name.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

OK = "ok"
NO = "no"
ERROR = "error"

# The opening lines of a finished shell command's result.
SHELL_HEADER = re.compile(r"shell=[^\n]*\nexit=(-?\d+)\n")
# The `name=value` lines between the header and the output.
_FIELD = re.compile(r"^([a-z_]+)=(.*)$")

# The lines a shell result carries for an exit that is an answer, and the note
# for SIGPIPE output that is complete.
ANSWER_LINES = "answer={words}\nnote={program} exits {code} for this: an answer, not an error"
COMPLETE_NOTE = "the output is complete"
# The note results written before `answer=` carried for grep and rg finding nothing.
_NO_MATCHES_NOTE = "no matches: "


@dataclass(frozen=True)
class Outcome:
    state: str          # OK, NO or ERROR
    words: str = ""     # for NO: what the exit means ("no match")


def shell_fields(text: str) -> tuple[int, dict[str, str]] | None:
    """A shell result's exit and the `name=value` lines after it, the first of
    each name; None for text that does not open with the shell header."""
    header = SHELL_HEADER.match(text)
    if header is None:
        return None
    fields: dict[str, str] = {}
    for line in text[header.end():].split("\n"):
        field = _FIELD.match(line)
        if field is None:
            break
        fields.setdefault(field.group(1), field.group(2))
    return int(header.group(1)), fields


def of_text(text: str, is_error: bool, *, command: bool) -> Outcome:
    """The outcome of a result whose text is ``text``; ``is_error`` is whether
    the result says it is an error, ``command`` whether the tool's result is
    a command's."""
    if is_error:
        return Outcome(ERROR)
    shell = shell_fields(text) if command else None
    if shell is None:
        return Outcome(OK)
    code, fields = shell
    if code == 0:
        return Outcome(OK)
    if fields.get("answer"):
        return Outcome(NO, fields["answer"])
    note = fields.get("note", "")
    if note.startswith(_NO_MATCHES_NOTE):
        return Outcome(NO, "no match")
    if note.startswith(COMPLETE_NOTE):
        return Outcome(OK)
    return Outcome(ERROR)
