"""Every string js shows the operator, by name.

Code names an entry here and passes the values for its holes; the wording
lives only in this file. Tool results, prompts and tool descriptions, which the
model reads, are not here. The commit helper's entries are: the operator runs
it, and the commit agent reads the same output through a shell.

An entry's name is also its /fset format's (`js.fset`): the screen shows a
message through that format. The entry's fields are its distinct holes, in
the order the text first uses them; the format gets them as words `$0`,
`$1`, ... (`js.fset.words`). By default the format is the entry's text with
`$N` for each field and `$N-` for the last, led by `%G ` for a banner entry.

A `Message` is in one register:

  banner   the client reporting its own state: the banner glyph, the BANNER
           setting, a space, then the text.
  plain    content: tables, lists, headings, prompts the operator answers.

Colour is the format's: `js/fset` gives some entries a coloured glyph.
`say` draws colour only on a stream that is a terminal.
"""

from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from string import Formatter
from typing import Any

from . import fset

# The banner slot: what starts every line the client says about its own
# state, and what $BANNER in a /fset format reads. The BANNER setting sets it
# (`set_banner`).
BANNER = "***"

@dataclass
class Banner:
    value: str = "***"


_BANNER: ContextVar[Banner | None] = ContextVar("js_message_banner", default=None)


@contextmanager
def using_banner(state: Banner):
    """Render and update this assembly's banner for the duration of the body."""
    token = _BANNER.set(state)
    try:
        yield state
    finally:
        _BANNER.reset(token)


def current_banner() -> str:
    state = _BANNER.get()
    return BANNER if state is None else state.value


_FORMATTER = Formatter()


def _replace_key_labels(text: str, replacements: dict[str, str]) -> str:
    pattern = r"(?<![A-Za-z0-9/])(?:" + "|".join(re.escape(label) for label in sorted(replacements, key=len, reverse=True)) + r")(?![A-Za-z0-9/])"
    return re.sub(pattern, lambda match: replacements[match[0]], text)


@dataclass(frozen=True)
class Message:
    template: str
    banner: bool = True
    # The entry's name in this module, and the name of its /fset format.
    name: str = field(default="", compare=False)
    key_labels: tuple[tuple[str, str], ...] = field(default=(), compare=False, repr=False)

    def with_keymap(self, keymap: dict, defaults: dict) -> Message:
        """This hint with changed bindings named from its caller's keymap.

        The shipped labels stay as written while bindings match the defaults.
        Operator /fset formats retain their own wording.
        """
        replacements = {}
        for label, actions in _HINT_ACTIONS.get(self.name, {}).items():
            if any(keymap.get(action, ()) != defaults.get(action, ()) for action in actions):
                sequences = dict.fromkeys(seq for action in actions for seq in keymap.get(action, ()))
                replacements[label] = "/".join(describe_keys(seq) for seq in sequences) or KEY_UNBOUND
        if not replacements:
            return self
        escaped = {label: text.replace("{", "{{").replace("}", "}}") for label, text in replacements.items()}
        return replace(self, template=_replace_key_labels(self.template, escaped), key_labels=tuple(replacements.items()))

    def text(self, **fields: Any) -> str:
        """The message with its holes filled: no slot, no colour. For a
        channel that is not the screen, or that adds the slot itself."""
        return self.template.format(**fields)

    def fields(self) -> list[tuple[str, str, str | None]]:
        """The entry's fields: each distinct hole of its text, as (name,
        spec, conversion), in the order the text first uses it."""
        found: list[tuple[str, str, str | None]] = []
        for _literal, name, spec, conversion in _FORMATTER.parse(self.template):
            if name is not None and (name, spec or "", conversion) not in found:
                found.append((name, spec or "", conversion))
        return found

    def default_format(self) -> str:
        """The /fset format this entry has when nothing sets one: `%G ` for a
        banner entry, then the text with `$N` for field N and `$N-` for the
        last."""
        fields = self.fields()
        parts = ["%G "] if self.banner else []
        for literal, name, spec, conversion in _FORMATTER.parse(self.template):
            if literal.startswith("-") and parts and parts[-1].startswith("$") and not parts[-1].endswith("-"):
                parts.append("%C")  # a - right after $N would read as $N-
            parts.append(fset.escape(literal))
            if name is not None:
                index = fields.index((name, spec or "", conversion))
                parts.append(f"${index}-" if index == len(fields) - 1 else f"${index}")
        return "".join(parts)

    def format(self) -> str:
        """The entry's /fset format: the one set, else `default_format`."""
        if self.key_labels:
            labels = {label: fset.escape(text) for label, text in self.key_labels}
            found = fset.lookup(self.name, transform_default=lambda text: _replace_key_labels(text, labels)) if self.name else None
        else:
            found = fset.lookup(self.name) if self.name else None
        return self.default_format() if found is None else found

    def runs(self, **fields: Any) -> list[fset.Run]:
        """The message through its /fset format as colour runs (`js.fset.runs`).
        Every output target draws from these."""
        return fset.runs(self.format(), fset.words(_holes(self, fields)))

    def line(self, *, colour: bool = True, **fields: Any) -> str:
        """The message as the screen shows it, through its /fset format.
        `colour=False` is the plain text, for a channel that is not a screen."""
        parts = self.runs(**fields)
        return fset.to_ansi(parts) if colour else fset.to_plain(parts)

    def plain(self, **fields: Any) -> str:
        """The message through its /fset format as plain text, for a file or
        a dump that is not a screen."""
        return fset.to_plain(self.runs(**fields))

    def body_runs(self, **fields: Any) -> list[fset.Run]:
        """The entry's runs without the banner glyph its format leads with
        (`%G `, alone or in one colour): a piece of a row, or a line for a
        channel that adds the glyph itself."""
        fmt = _LEADING_GLYPH.sub("", self.format(), count=1)
        return fset.runs(fmt, fset.words(_holes(self, fields)))

    def words(self, **fields: Any) -> str:
        """The entry's wording through its /fset format, plain and without a
        leading banner glyph: for a channel that takes text and no colour, such
        as an argument parser's help or an input prompt."""
        return fset.to_plain(self.body_runs(**fields))

    def body(self, **fields: Any) -> str:
        """`body_runs` as text with 24-bit colour escapes (`js.fset.to_ansi`)."""
        return fset.to_ansi(self.body_runs(**fields))

    def said(self, **fields: Any) -> Said:
        """`text()` that keeps its entry, so a printer shows it with this
        entry's format."""
        return Said(self, fields)

    def sample_fields(self, text: Callable[[int, str], str]) -> dict[str, Any]:
        """A value for every field of the entry that its spec takes:
        ``text(index, name)`` where the spec takes text, else a number (a
        fraction under a `%` spec). A name a spec nests, as in `{tool:<{width}}`,
        is 6."""
        values: dict[str, Any] = {}
        fields = self.fields()
        for _name, spec, _conversion in fields:
            for _literal, nested, _spec, _conv in _FORMATTER.parse(spec):
                if nested is not None:
                    values[nested] = 6
        for index, (name, spec, conversion) in enumerate(fields):
            if name in values:
                continue
            shaped = _FORMATTER.vformat(spec, (), values)
            numbers = (0.42, 3) if shaped.endswith("%") else (1234, 3)
            for candidate in (text(index, name), *numbers):
                try:
                    format(_FORMATTER.convert_field(candidate, conversion), shaped)
                except (ValueError, TypeError):
                    continue
                values[name] = candidate
                break
        return values


class Said(str):
    """A filled message. It is its text; `message` and `fields` are what
    produced it."""

    message: Message
    fields: dict[str, Any]

    def __new__(cls, message: Message, fields: dict[str, Any]) -> Said:
        said = super().__new__(cls, message.text(**fields))
        said.message = message
        said.fields = fields
        return said

    def __getnewargs__(self) -> tuple[Message, dict[str, Any]]:
        return self.message, self.fields

    def words(self) -> str:
        """Its wording through its entry's format, plain (`Message.words`)."""
        return self.message.words(**self.fields)


def banner(text: str) -> str:
    """`text` behind the banner slot, the BANNER setting."""
    return f"{fset.banner_text()} {text}"


def set_banner(value: str) -> None:
    """Make ``value``, the BANNER setting, the banner slot."""
    global BANNER
    state = _BANNER.get()
    if state is None:
        BANNER = value
    else:
        state.value = value


# A format's leading banner glyph: `%G ` alone, or in one colour.
_LEADING_GLYPH = re.compile(r"^(?:%C\d\d)?%G(?:%C)? ")


def _holes(message: Message, fields: dict[str, Any]) -> list[fset.Word]:
    """The entry's fields filled from ``fields``, in order, as text. A
    `said()` entry in a field, or an error raised with one, is drawn through
    its own format: its colour runs, which keep their colours whatever the
    target (`fset.runs`)."""
    values: list[fset.Word] = []
    for name, spec, conversion in message.fields():
        value = _FORMATTER.get_field(name, (), fields)[0]
        if isinstance(value, BaseException) and len(value.args) == 1 and isinstance(value.args[0], Said):
            value = value.args[0]
        spec = _FORMATTER.vformat(spec, (), fields)
        if isinstance(value, Said) and conversion is None:
            values.append(_said_runs(value, spec))
            continue
        value = _FORMATTER.convert_field(value, conversion)
        values.append(format(value, spec))
    return values


def _said_runs(said: Said, spec: str) -> list[fset.Run] | str:
    """A `said()` entry's runs through its own format, padded as ``spec``
    pads it; its words alone when ``spec`` does more than pad."""
    parts = said.message.body_runs(**said.fields)
    words = fset.to_plain(parts)
    shaped = format(words, spec)
    at = shaped.find(words)
    if at < 0:
        return shaped
    return [("", shaped[:at]), *parts, ("", shaped[at + len(words):])]


def is_terminal(stream: Any) -> bool:
    try:
        return bool(stream.isatty())
    except (AttributeError, ValueError, OSError):
        return False


def color_system(stream: Any) -> str | None:
    """The colour a renderer writing straight to ``stream`` draws in, as rich
    names it: 24-bit on a terminal with colour on, none anywhere else."""
    return "truecolor" if is_terminal(stream) and fset.colour_on() else None


def for_stream(text: str, stream: Any = None) -> str:
    """``text``, which may carry colour escapes, as ``stream`` (stdout by
    default) takes it: as it is on a terminal with colour on, plain anywhere
    else. Every printer that writes drawn text goes through here or
    `line_for`."""
    stream = stream if stream is not None else sys.stdout
    return text if is_terminal(stream) and fset.colour_on() else fset.plain(text)


def line_for(message: Message, /, *, file: Any = None, **fields: Any) -> str:
    """The line `say` prints to `file`, stdout by default."""
    stream = file if file is not None else sys.stdout
    return message.line(colour=is_terminal(stream), **fields)


def say(message: Message, /, *, file: Any = None, flush: bool = False, **fields: Any) -> None:
    """Print `message` to stdout, or to `file`."""
    stream = file if file is not None else sys.stdout
    print(line_for(message, file=stream, **fields), file=stream, flush=flush)


def words_of(text: str) -> str:
    """``text`` as plain text for a dump or a file: a `said()` entry worded
    through its format (`Said.words`), any other text as it is."""
    return text.words() if isinstance(text, Said) else text


def of_error(error: BaseException) -> str:
    """What ``error`` says: the `said()` entry it was raised with, which keeps
    its format for wherever it is shown, else its text."""
    if len(error.args) == 1 and isinstance(error.args[0], Said):
        return error.args[0]
    return str(error)


def failure_line(error: str) -> str:
    """A failure as the screen shows it: a `said()` entry through its own
    format, any other text through FAILED's."""
    if isinstance(error, Said):
        return line_for(error.message, **error.fields)
    return line_for(FAILED, error=error)


def say_said(said: Said, /, *, file: Any = None, flush: bool = False) -> None:
    """Print a message `said()` made."""
    say(said.message, file=file, flush=flush, **said.fields)


def warn(message: Message, /, **fields: Any) -> None:
    """Print `message` to stderr."""
    say(message, file=sys.stderr, flush=True, **fields)


class ArgumentParser(argparse.ArgumentParser):
    """argparse with its headings and its refusal in entries. A bad command
    line prints the usage, then ARGUMENTS_REFUSED on stderr, and exits 2."""

    def __init__(self, *args: Any, add_help: bool = True, on_error=None, **kwargs: Any) -> None:
        self.on_error = on_error
        kwargs.setdefault("formatter_class", _HelpFormatter)
        kwargs.setdefault("allow_abbrev", False)
        super().__init__(*args, add_help=False, **kwargs)
        self._positionals.title = ARGS_POSITIONALS.words()
        self._optionals.title = ARGS_OPTIONS.words()
        if add_help:
            self.add_argument("-h", "--help", action="help", help=OPT_HELP_THIS.words())

    def error(self, message: str) -> Any:
        if self.on_error is not None:
            return self.on_error(self, message)
        self.print_usage(sys.stderr)
        warn(ARGUMENTS_REFUSED, error=message)
        self.exit(2)


class _HelpFormatter(argparse.HelpFormatter):
    def add_usage(self, usage: Any, actions: Any, groups: Any, prefix: str | None = None) -> None:
        super().add_usage(usage, actions, groups, ARGS_USAGE_PREFIX.words() + " " if prefix is None else prefix)


def plural(n: int, word: str) -> str:
    """`n word`, with an s when n is not one."""
    return (COUNT_ONE if n == 1 else COUNT_MANY).words(number=n, noun=word)


def duration(seconds: float) -> str:
    """Whole seconds as a running clock reads them: `12s`, `4m12s`, `1h04m12s`."""
    total = max(0, int(seconds))
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return DURATION_HOURS.words(h=hours, m=minutes, s=secs)
    if minutes:
        return DURATION_MINUTES.words(m=minutes, s=secs)
    return DURATION_SECONDS.words(s=secs)


# ---------------------------------------------------------------------------
# The entries. Grouped by where the operator meets them, each group under a
# `# --- Name ---` line, which the demo's headings read (`js.demo`).
# ---------------------------------------------------------------------------

# --- Failures ----------------------------------------------------------------

# Any failure whose text is already a whole sentence (an exception, a returned error).
FAILED = Message("{error}")
# An error that is not js's own, named by its kind.
ERROR_OF_KIND = Message("{kind}: {error}", banner=False)
# A provider's failure: the HTTP status it stands for and the provider's message.
ERROR_OF_STATUS = Message("{status} {error}", banner=False)
FAILED_WARN = Message("{error}")
# A command's refusal that is not an entry of its own: a settings verb's
# complaint, or a script line's.
COMMAND_REFUSED = Message("{error}")

# --- Session -----------------------------------------------------------------

RESUME_HINT = Message("Resume: {command}")

# --- Tool surface ------------------------------------------------------------

TOOL_SURFACE_KEPT = Message("{error}. Tool surface unchanged.")

# --- Compaction --------------------------------------------------------------

# compact_now's result, as `said()`: compaction.compacted() tells a compaction
# from a skip by the entry.
COMPACTED = Message("Compacted. Kept the tail from message {keep_from}/{total}. Summary by {model}.")
COMPACT_SKIPPED_NO_PREFIX = Message("Compaction skipped: no new prefix to summarize.")
COMPACT_SKIPPED_SAVINGS = Message("Compaction skipped: saves {savings} tokens, needs {required}.")
COMPACTION_DONE = Message("{result}")
WINDOW_COMPACT_NO_CHAT = Message("This window has no saved chat to compact.")
AUTO_COMPACT_ARMED = Message("Context {fullness:.0%} full; auto-compaction starts at {start:.0%}.")
AUTO_COMPACT_DUE = Message("Context {fullness:.0%} full; auto-compacting.")
AUTO_COMPACT_PAUSED = Message(
    "Auto-compaction paused after two compactions in a row. It resumes when context drops below the trigger.")
AUTO_COMPACT_BREAKER = Message(
    "Auto-compaction paused after {failures} failed summaries in a row. /compact retries it.")
SUMMARY_SPLIT = Message("Summary too large. Summarizing both halves, depth {depth}.")
CLEARING_FLIGHT_FAILED = Message("Tool-result clearing not run: its flight log could not be opened: {error}")

# --- Model and provider ------------------------------------------------------

MODEL_SET = Message("Model: {model}")
MODELS_LIMIT_NOT_A_NUMBER = Message("/models: {value!r} is not a count; give a whole number from 1.")
NO_PROVIDER = Message("No provider set. Use /provider <id> first.")
MODELS_NOT_LISTED = Message("Models not listed: {error}")
MODEL_ROW = Message("  {model}", banner=False)
MORE_ROWS = Message("{count} more.", banner=False)
PROVIDER_IS = Message("Provider: {provider}")
PROVIDER_UNSET = Message("Provider: unset. The AI Gateway or the model prefix decides.")
PROVIDER_SET = Message("Provider: {provider}")
PROVIDER_CLEARED = Message("Provider credentials cleared for this session.")
BASE_URL_SET = Message("Base URL: set")
BASE_URL_CLEARED = Message("Base URL: cleared")
API_KEY_SET = Message("API key: set")
API_KEY_CLEARED = Message("API key: cleared")
LOGIN_UNKNOWN_PROVIDER = Message(
    "/login: {name!r} is not a known provider. Name the provider type: /login {name} <apikey> <baseurl> <provider>")
LOGIN_SAVED = Message("Login saved and active: {provider}")
CATALOG_REFRESH_FAILED = Message("Model catalog not refreshed: {error}")
CATALOG_REFRESHED = Message("models.dev catalog refreshed at {stamp}: {providers} providers, {models} models. {path}")
OPENCODE_GO_PRICES_REFRESHED = Message("opencode-go price list refreshed: {models} models. {path}")
OPENCODE_GO_PRICES_FAILED = Message("opencode-go price list not refreshed: {error}")

# --- Commands ----------------------------------------------------------------

USAGE = Message("Usage: {usage}")

# --- Config migration --------------------------------------------------------

MIGRATE_TARGET_EXISTS = Message("{path} already exists. Remove it first to migrate again.")
MIGRATE_DELETED = Message("{key}: setting deleted; not carried over.")
MIGRATE_WROTE = Message("Wrote {path} from {legacy}. Review it, then delete {legacy}.")
MIGRATE_MOVED = Message("{path}: moved {count} to {target}. Both files as they were are in {backup}.")
MIGRATE_LOAD_KEPT = Message("{location}: {line} stays; the settings lines of the file it loads stay there.")
MIGRATE_WOULD_CHANGE = Message("{path}: not moved: {keys} would come out different. Both files are as they were.", banner=False)
MIGRATE_FAILED = Message("Not migrated: {error}")
MIGRATE_NOTHING = Message("Nothing to move: no jsrc read here holds a settings line.")
JSRC_HAS_SETTINGS = Message("{path} holds {count}; settings belong in {target} now. `js --migrate-config` moves them there, a copy of each file kept first.")
SAVE_FAILED = Message("Not saved: {error}")
SAVED = Message("Saved {lines} to {path}")
SAVE_SET_BACK = Message("{key}: saved, but {path} sets it back as js starts; edit that file.")
SAVE_NOTHING = Message("Nothing changed this session. Nothing saved.")
SAVED_SERVER = Message("Saved {settings} as the {model} defaults of login {provider}")
SAVE_NO_SERVER = Message("Not saved: no saved login for {provider}. js --login adds one.")
NO_ALIASES = Message("No aliases.")
ALIAS_ROW = Message("alias {name} {body}", banner=False)
NO_ALIAS = Message("No alias {name}.")
ALIAS_IS_COMMAND = Message("alias {name}: {name} is a command.")
LOAD_TOO_DEEP = Message("load: files load each other more than {max} deep.")
LOAD_CYCLE = Message("load: cycle at {path}")
LOAD_NOT_FOUND = Message("load: no script at {path}")
LOAD_UNREADABLE = Message("load: {path} not read: {error}")
LOAD_NEEDS_ONE_PATH = Message("load needs exactly one path.")
SCRIPT_LINE_FAILED = Message("{path}:{lineno}: {error}")
LOADED = Message("Loaded {path}")
RESET_DONE = Message("Context cleared; the session log keeps the conversation.")
WIPE_DONE = Message("Left chat {left} as it is; continuing in a new chat, {fresh}.")
WIPE_NOTHING = Message("This session is not saved; its history is cleared.")
PERSONA_TRUNCATED = Message("System prompt cut here: {shown} of its {size} characters shown.")
REPL_ONLY = Message("{command} is unavailable outside the REPL.")
NO_JOBS = Message("No running jobs.")
JOB_ROW = Message("[{id}] {kind}{label}", banner=False)
JOBS_TASKS = Message("Subagents: {summary}. /agents shows them.", banner=False)

# The agents view (`js.agents_view`, `/agents`): one row per subagent of the
# main agent's tasks, nested under the one that started it.
AGENTS_HEADER = Message("Agents  {counts}   {tokens}   new work: {defaults}", banner=False)
AGENTS_NONE = Message("no subagents", banner=False)
AGENTS_COUNT_RUNNING = Message("{n} running", banner=False)
AGENTS_COUNT_QUEUED = Message("{n} queued", banner=False)
AGENTS_COUNT_PAUSED = Message("{n} paused", banner=False)
AGENTS_COUNT_ERROR = Message("{n} failed", banner=False)
AGENTS_COUNT_DONE = Message("{n} done", banner=False)
AGENTS_COUNT_STOPPED = Message("{n} stopped", banner=False)
AGENTS_SECTION_NEEDS_YOU = Message("Needs you · {n}", banner=False)
AGENTS_SECTION_RUNNING = Message("Running · {n}", banner=False)
AGENTS_SECTION_FINISHED = Message("Finished · {n}", banner=False)
AGENTS_MARK_RUNNING = Message("●", banner=False)
AGENTS_MARK_WAITING = Message("◐", banner=False)
AGENTS_MARK_ASKING = Message("?", banner=False)
AGENTS_MARK_QUEUED = Message("○", banner=False)
AGENTS_MARK_PAUSED = Message("‖", banner=False)
AGENTS_MARK_DONE = Message("✓", banner=False)
AGENTS_MARK_ERROR = Message("✗", banner=False)
AGENTS_MARK_STOPPED = Message("■", banner=False)
AGENTS_ROW_RIGHT = Message("{name}  {model}  {tokens}  {age}", banner=False)
AGENTS_FOLDED = Message("+{n} below", banner=False)
AGENTS_EMPTY = Message("No subagents yet. The tasks the agent starts show here; n starts one.", banner=False)
# One line of the board panel at the top of the REPL screen: who sent a
# message to the main agent's seat, its kind, and its body's first line
# (`js.board_panel`).
BOARD_PANEL_LINE = Message("{seat} {kind}: {text}", banner=False)
# The pane's title rule, and what the status bar says while the pane has the
# focus: the pane's name, then each key and what it does (`screen._agents_pane`).
AGENTS_TITLE = Message("agents", banner=False)
PANE_KEYS = Message("{pane}: {keys}", banner=False)
AGENTS_PANE = Message("AGENTS", banner=False)
AGENTS_KEY_MOVE = Message("move", banner=False)
AGENTS_KEY_FOLD = Message("fold", banner=False)
AGENTS_KEY_WINDOW = Message("window", banner=False)
AGENTS_KEY_MESSAGE = Message("message", banner=False)
AGENTS_KEY_PAUSE = Message("pause", banner=False)
AGENTS_KEY_STOP = Message("stop", banner=False)
AGENTS_KEY_NEW = Message("new", banner=False)
AGENTS_KEY_INPUT = Message("input", banner=False)
AGENTS_KEY_CLOSE = Message("close", banner=False)
AGENTS_KEY_HELP = Message("keys", banner=False)
# An opened row's fields, one a line under it, each after its label.
AGENTS_FIELD_TASK = Message("task", banner=False)
AGENTS_FIELD_TOOLS = Message("tools", banner=False)
AGENTS_FIELD_LATEST = Message("latest", banner=False)
AGENTS_FIELD_BELOW = Message("below", banner=False)
AGENTS_FIELD_INBOX = Message("inbox", banner=False)
AGENTS_FIELD_BOARD = Message("board", banner=False)
AGENTS_FIELD_SESSION = Message("session", banner=False)
AGENTS_FIELD_WINDOW = Message("window", banner=False)
AGENTS_TOOLS = Message("{calls}, latest {names}", banner=False)
AGENTS_BELOW = Message("{subagents} of its own", banner=False)
AGENTS_INBOX = Message("{messages} waiting for its next model call", banner=False)
AGENTS_LATEST_MORE = Message("… {lines} more", banner=False)
AGENTS_WINDOW_OPEN = Message("{number}; o shows it", banner=False)
AGENTS_WINDOW_CLOSED = Message("closed; /window reopen {handle} opens it again", banner=False)
AGENTS_HELP = Message(
    "↑ ↓ k j  move between agents\n"
    "enter     open the agent: its task, tools, latest text, board, session and window; again folds it and what is beneath it\n"
    "o         show the agent's window while it is open\n"
    "m         write a message to the agent on the input line; it reads it at its next tool call\n"
    "p         pause the agent and everything beneath it at their next tool call, or resume them\n"
    "x x       stop the agent and everything beneath it\n"
    "n         start a new task on the input line: agent, then what to do\n"
    "esc       back to the input line; the view stays up and keeps updating\n"
    "q         close the view; /agents or Ctrl-W a brings it back\n"
    "?         these keys", banner=False)
AGENTS_STOP_ARMED = Message("Press x again to stop {handle}.", banner=False)
AGENTS_NOTHING_TO_STOP = Message("{handle} is not running ({state}); nothing to stop.", banner=False)
AGENTS_STOP_ARMED_TREE = Message("Press x again to stop {handle} and the {subagents} beneath it.", banner=False)
AGENTS_NO_WINDOW = Message("{handle} has no window: none was free when it started.", banner=False)
AGENTS_WINDOW_SHUT = Message("{handle}'s window is closed; /window reopen {handle} opens it again.", banner=False)
AGENTS_WINDOW_GONE = Message("{handle}'s window was closed and is no longer kept; /agents list shows its session.", banner=False)
AGENTS_NO_WINDOWS = Message("{handle} has no window.", banner=False)
AGENTS_TREE = Message("{tree}", banner=False)
AGENTS_NO_SUCH = Message("No task or subagent {handle} under the main agent.")
AGENTS_USAGE = Message("/agents [list | stop|pause|resume <handle> | restart [handle] | send <handle> <text> | open <handle> | new <agent> <task>]")
TASK_WAKE = Message("A background task finished; handing its result to the agent.")
BOARD_FOLLOW = Message("Subagents post to the board: js board {room} follows it; every board is in {log}")

# Windows on the REPL screen (`js.subagent_windows`, `/window`).
# The overview, `/window list`: a heading, one row per window drawn as the
# tree of who started whom, then where to find the keys. A row's pieces come
# padded to their column; `tree` is the row's branch glyphs, `state` a
# WINDOW_STATE_* entry's words, WINDOW_VISIBLE's after it when on screen.
WINDOW_LIST_HEADING = Message("{count} windows open of WINDOW_MAX {max}, {visible} on screen. {states}.")
WINDOW_LIST_AGENTS = Message("Agents: {counts}", banner=False)
WINDOW_LIST_NO_AGENTS = Message("No subagent windows", banner=False)
WINDOW_LIST_COUNT = Message("{n} {state}", banner=False)
WINDOW_LIST_CLOSED = Message("{windows} kept: /window closed lists them, /window reopen N opens one again.")
WINDOW_ROW = Message("{number}{mark} {tree}{who}  {state}  {doing}{task}", banner=False)
# The tree's glyphs; each level of the tree is three cells wide.
WINDOW_TREE_BRANCH = Message("├─", banner=False)
WINDOW_TREE_LAST = Message("└─", banner=False)
WINDOW_TREE_STEM = Message("│", banner=False)
WINDOW_NAMED = Message("{name}: {who}", banner=False)
WINDOW_STARTED_BY = Message("{who}, started by {parent}", banner=False)
WINDOW_DOING_TOKENS = Message("out {tokens}", banner=False)
WINDOW_DOING_QUEUED = Message("{lines} queued", banner=False)
WINDOW_KEYS_HINT_KEY = Message("{key} or /window keys lists every window key and /window op.")
WINDOW_KEYS_HINT = Message("/window keys lists every window key and /window op.")
# The line under each window of a split screen.
WINDOW_LABEL = Message(" [{number}{mark}] {who}{parent}  {state}  {doing}{task}", banner=False)
WINDOW_LABEL_PARENT = Message(", from {number}", banner=False)
WINDOW_MAIN = Message("main", banner=False)
WINDOW_STATE_RUNNING = Message("running {elapsed}", banner=False)
WINDOW_STATE_IDLE = Message("idle", banner=False)
WINDOW_STATE_FINISHED = Message("finished after {elapsed}", banner=False)
WINDOW_STATE_FAILED = Message("failed after {elapsed}", banner=False)
WINDOW_STATE_CANCELLED = Message("cancelled after {elapsed}", banner=False)
WINDOW_STATE_NEW = Message("new: the next line starts it", banner=False)
# What the heading counts each state as.
WINDOW_COUNT_RUNNING = Message("running", banner=False)
WINDOW_COUNT_ENDED = Message("ended", banner=False)
WINDOW_COUNT_NEW = Message("new", banner=False)
WINDOW_MARK_CURRENT = Message("*", banner=False)
WINDOW_MARK_ACTIVE = Message("+", banner=False)
WINDOW_VISIBLE = Message(", on screen", banner=False)
# `/window keys` and `/help window`: the window keys as the keymap binds
# them, then every /window op.
WINDOW_KEYS_HEADING = Message("Window keys, as the keymap binds them now:", banner=False)
WINDOW_KEY_ROW = Message("  {keys}  {doc}", banner=False)
WINDOW_KEY_RANGE = Message("{first} to {last}", banner=False)
WINDOW_KEY_DIGITS = Message("Show window N.", banner=False)
WINDOW_OPS_HEADING = Message("/window ops, run in order, as in /window new agent coder name rv:", banner=False)
WINDOW_OP_ROW = Message("  {usage}  {doc}", banner=False)
WINDOW_OP_BARE = Message("N or NAME", banner=False)
WINDOW_PLACEHOLDER_WINDOW = Message("N", banner=False)
WINDOW_PLACEHOLDER_NUMBER = Message("N", banner=False)
WINDOW_PLACEHOLDER_NAME = Message("NAME", banner=False)
WINDOW_PLACEHOLDER_AGENT = Message("AGENT", banner=False)
WINDOW_PLACEHOLDER_MODEL = Message("MODEL", banner=False)
WINDOW_PLACEHOLDER_OP = Message("OP", banner=False)
# An argument an op may go without, as its usage shows it.
WINDOW_OPTIONAL = Message("[{placeholder}]", banner=False)
# `/window help`: every op; `/window help OP`: that op, its
# argument and an example.
WINDOW_HELP_HEADING = Message("/window ops, run in order on the current window:", banner=False)
WINDOW_HELP_HINT = Message("/window help OP shows one op and an example; /window keys adds the keys.",
                           banner=False)
WINDOW_HELP_USAGE = Message("/window {usage}", banner=False)
WINDOW_HELP_DOC = Message("  {doc}", banner=False)
WINDOW_HELP_SHORT = Message("  {short} is short for {op}.", banner=False)
WINDOW_HELP_ARG = Message("  {placeholder} is {what}.", banner=False)
WINDOW_HELP_ARG_OPTIONAL = Message("  {placeholder} is {what}, or nothing.", banner=False)
WINDOW_HELP_EXAMPLE = Message("  Example: {example}", banner=False)
WINDOW_OP_LIST = Message("List every window: who started its agent, its state, what it does now and its task.",
                         banner=False)
WINDOW_OP_NEW = Message("Open a window under this one; the first line typed there launches the current agent in it.",
                        banner=False)
WINDOW_OP_AGENT = Message("Go on in a new conversation with AGENT, as /agent AGENT does.",
                          banner=False)
WINDOW_OP_MODEL = Message("Show the chat's model, or select MODEL for its next turn.", banner=False)
WINDOW_OP_KILL = Message("Stop what runs in this window and close it; the original conversation stays.", banner=False)
WINDOW_OP_KILL_OTHERS = Message("Kill every window but this one and the original conversation.", banner=False)
WINDOW_OP_KILL_FINISHED = Message("Close every window whose agent has finished, failed or been cancelled, now.",
                                  banner=False)
WINDOW_OP_CLOSED = Message("List the closed windows kept, newest first, and where each agent's session is.",
                           banner=False)
WINDOW_OP_REOPEN = Message("Open closed window N from /window closed again, its output and conversation with it.",
                           banner=False)
WINDOW_OP_HIDE = Message("Take this window off a split screen; it keeps running.", banner=False)
WINDOW_OP_HIDE_OTHERS = Message("Leave only this window on screen.", banner=False)
WINDOW_OP_SHOW = Message("Put window N on screen under this one.", banner=False)
WINDOW_OP_SWAP = Message("Window N takes this one's place on screen.", banner=False)
WINDOW_OP_REFNUM = Message("Make window N current; a hidden one takes this one's place.", banner=False)
WINDOW_OP_GOTO = Message("Make the Nth window on screen, from the top, current.", banner=False)
WINDOW_OP_NEXT = Message("Make the next window by number current.", banner=False)
WINDOW_OP_PREVIOUS = Message("Make the previous window by number current.", banner=False)
WINDOW_OP_BACK = Message("Go back to the window that was current before this one.", banner=False)
WINDOW_OP_UP = Message("Make the window of the agent that started this one current.", banner=False)
WINDOW_OP_NAME = Message("Name this window; name - clears it. A named window never closes by itself.",
                         banner=False)
WINDOW_OP_NUMBER = Message("Renumber this window, trading numbers with the window that has N.", banner=False)
WINDOW_OP_MOVE = Message("Move this window N places down the screen, up when negative.", banner=False)
WINDOW_OP_GROW = Message("Ask for N more rows for this window.", banner=False)
WINDOW_OP_SHRINK = Message("Ask for N fewer rows for this window.", banner=False)
WINDOW_OP_SIZE = Message("Ask for exactly N rows for this window.", banner=False)
WINDOW_OP_BALANCE = Message("Share the rows evenly again.", banner=False)
WINDOW_OP_KEYS = Message("List every window key and /window op.", banner=False)
WINDOW_OP_HELP = Message("List every op; with OP, that op, its argument and an example.",
                         banner=False)
WINDOW_QUEUED = Message("Queued for {agent}'s next model call.")
WINDOW_NO_PARENT = Message("No open window started this conversation.")
WINDOW_CLEARED = Message("Closed {windows}; /window closed lists them.")
WINDOW_NONE_CLOSED = Message("No closed windows are kept.")
WINDOW_CLOSED_HEADING = Message("{windows}, newest first; /window reopen N opens one again:")
WINDOW_CLOSED_SESSION = Message("     session {session}", banner=False)
WINDOW_NOT_CLOSED = Message("No closed window {window}; /window closed lists them.")
NO_SUCH_WINDOW = Message("No window {number}.")
WINDOW_MAIN_STAYS = Message("The original conversation stays.")
WINDOW_FULL = Message("WINDOW_MAX ({max}) windows are open; kill one first.")
WINDOW_LAST_ON_SCREEN = Message("Window {number} is the only window on screen.")
WINDOW_NOT_ON_SCREEN = Message("Window {number} is not on screen.")
WINDOW_NO_BACK = Message("There is no window to go back to.")
WINDOW_NUMBER_POSITIVE = Message("Use a positive window number.")
WINDOW_NAME_TAKEN = Message("Window {number} is already named {name}.")
WINDOW_NAME_DIGITS = Message("A window name cannot be all digits: {name}")
WINDOW_UNKNOWN_OP = Message("No /window op {op}; /window help lists them.")
WINDOW_AMBIGUOUS_OP = Message("/window {op} could be {ops}.")
WINDOW_OP_NEEDS = Message("/window {op} takes {what}.")
WINDOW_ARG_WINDOW = Message("a window number or name", banner=False)
WINDOW_ARG_NUMBER = Message("a number", banner=False)
WINDOW_ARG_NAME = Message("a name, or - to clear it", banner=False)
WINDOW_ARG_AGENT = Message("an agent name", banner=False)
WINDOW_ARG_MODEL = Message("a model ID, optionally prefixed with its provider", banner=False)
WINDOW_ARG_CLOSED = Message("a number from /window closed, or a name", banner=False)
WINDOW_ARG_OP = Message("a /window op, or a prefix that names one", banner=False)
# `/agent` and `/window agent`: the agent of the window you are in.
AGENT_OF_WINDOW = Message("Window {number} runs agent {agent}; /agent NAME goes on with a new conversation with NAME.")
WINDOW_AGENT_SET = Message("Window {number}: the next line starts a new conversation with {agent}.")
WINDOW_BENCH_START = Message("Window {number}: running the benchmark suite for {agent}.")
WINDOW_BENCH_LABEL = Message("Benchmark suite", banner=False)
WINDOW_BENCH_INPUT = Message("{agent} is a benchmark agent. Use /agent to select an agent or run the suite again.")
WINDOW_BENCH_EXIT = Message("{agent} benchmark suite exited with status {code}.")
WINDOW_BENCH_CANCELLED = Message("{agent} benchmark suite cancelled.")
WINDOW_AGENT_BUSY = Message("Window {number} still runs {agent}; kill it or wait.")
WINDOW_MODEL = Message("Window {number} — {selection}")
WINDOW_MODEL_BUSY = Message("Window {number} is busy; change its model after the turn ends.")
WINDOW_MODEL_NO_CHAT = Message("Window {number} shows {what} and runs no chat.")
MODEL_SETTING_SCOPE = Message("MODEL is the main chat's model (window {number}: {model}) and the default "
                              "for new chats that inherit it. Existing worker chats were not changed.")
NO_JOB_TO_CANCEL = Message("No job {id}. /jobs lists the running ones.")
NO_TURN_TO_CANCEL = Message("No turn is running.")
WINDOW_RUNS_NO_AGENT = Message("Window {number} shows {what} and runs no agent, so it has none to set. "
                               "/window new opens a window for an agent.")
CANCELLING = Message("Cancelling {jobs}")
CANCEL_WAITING = Message("Still cancelling the turn.")
CANCEL_WAITING_ON_TOOL = Message("Still cancelling the turn: waiting for {tool} to return.")
QUIT_NOT_WAITING = Message("Quitting without waiting for the turn to end.")
QUIT_NOT_WAITING_ON_TOOL = Message("Quitting without waiting for {tool} to return.")
NO_SUCH_SKILL = Message("No skill named {name!r}.")
SKILL_IS_A_TURN = Message("skill {name}: a skill goes to the model as a turn, so only the input line runs it; type /skill {name} there.")
HELP_GROUP_LINE = Message("{text}", banner=False)
HELP_GROUP_SETTINGS = Message("Settings, aliases and scripts:")
HELP_GROUP_MODEL = Message("Model and provider:")
HELP_GROUP_CHAT = Message("This chat:")
HELP_GROUP_AGENT = Message("Agent, tools and skills:")
HELP_GROUP_JOBS = Message("Subagents, jobs and windows:")
HELP_GROUP_FILES = Message("Directories and shell:")
HELP_GROUP_OTHER = Message("Other commands:")
HELP_GROUP_ALIASES = Message("Your aliases:")
HELP_GROUP_COMMAND_FILES = Message("Command files:")
HELP_GROUP_PROMPT = Message("At the prompt:")
HELP_ROW = Message("  {usage} {doc}", banner=False)
HELP_SETTING = Message("{key}", banner=False)
HELP_SETTING_LINE = Message("    {text}", banner=False)
HELP_SETTING_PLACE = Message("In settings.json: tab {tab}, section {section}.", banner=False)
HELP_ALIAS = Message("Alias: {body}")
HELP_PROMPT_COMMAND = Message("Command file {path}: {description}")
HELP_ATTACH = Message("Attach a file or image to that turn. Quote a path with spaces.")
HELP_EXIT = Message("Quit.")
TURNS_COUNT = Message("{messages} in context.")
COST_NONE = Message("No model calls in this session yet.")
COPY_DONE = Message("Copied answer {n} ({chars} characters) to the clipboard.")
COPY_NOTHING = Message("No answer {n} back to copy.")
COPY_USAGE = Message("Usage: /copy [N] — N answers back, 1 the last.")
VIEW_USAGE = Message("Usage: /view [N] — N answers back, 1 the last.")
VIEW_NOTHING = Message("No answer {n} back to view.")
VIEW_NEEDS_SCREEN = Message("/view needs the interactive screen.")
EDITOR_NOT_CONFIGURED = Message("No editor found; set EDITOR_PROGRAM or install nvim, vim, vi, or nano.")
EDITOR_NOT_FOUND = Message("Editor {program} is not executable; check EDITOR_PROGRAM, VISUAL, or EDITOR.")
COPY_NO_CLIPBOARD = Message("No clipboard: set COPY_COMMAND, or run under Wayland (wl-copy) or X11 (xclip).")
COST_TOTAL = Message("Session: {calls}, {cost}.")
COST_TOKENS = Message(
    "  input {input}: cache read {cache_read}, cache write {cache_write}. "
    "Output {output}: reasoning {reasoning}.", banner=False)
COST_MODEL = Message("  {model}: {calls}, {tokens} tokens, {cost}", banner=False)
COST_UNPRICED = Message("no price")
COST_PARTLY_PRICED = Message("{cost} + {calls} with no price")
# The session summary (`js.session_summary`): the box /stats and the REPL's
# exit print, and the lines a -p -d run ends with. Every glyph, word and
# layout is here; defaults/fset colours them with the COLOR_SUMMARY_* roles.
SUMMARY_TOP = Message("┌──────[ js session ]──────────────────────---─--──-- -- -   -", banner=False)
SUMMARY_DIVIDER = Message("├──────[ models ]──────────---─--──-- -- -", banner=False)
SUMMARY_BOTTOM = Message("└──────────────────────────────────────────---─--──-- -- -   -", banner=False)
SUMMARY_EDGE = Message("│", banner=False)
SUMMARY_EDGE_FADE = Message("| : :", banner=False)
SUMMARY_LINE = Message("{edge} {text}", banner=False)
SUMMARY_CHAT = Message("chat     : {chat}", banner=False)
SUMMARY_RESUME = Message("resume   : {command}", banner=False)
SUMMARY_WALL = Message("wall     : {wall}   active: {active} (api {api} · tools {tools})", banner=False)
SUMMARY_TOOLS = Message("tools    : {calls} · {ok} ok · {failed} failed · {rate}", banner=False)
SUMMARY_SUBAGENTS = Message("subagents: {runs} · {calls} · {ok} ok · {failed} failed · {rate}", banner=False)
SUMMARY_MODEL = Message(
    "{model} {tag}{pad}{cost} {filled}{unfilled} {reqs} · {input} in · {cached} cached · {output} out",
    banner=False)
# Each counted thing in one and in many, for its count to read right.
SUMMARY_CALLS_ONE = Message("{count} call", banner=False)
SUMMARY_CALLS_MANY = Message("{count} calls", banner=False)
SUMMARY_RUNS_ONE = Message("{count} run", banner=False)
SUMMARY_RUNS_MANY = Message("{count} runs", banner=False)
SUMMARY_REQS_ONE = Message("{count} req", banner=False)
SUMMARY_REQS_MANY = Message("{count} reqs", banner=False)
SUMMARY_ROWS_ONE = Message("{count} row", banner=False)
SUMMARY_ROWS_MANY = Message("{count} rows", banner=False)
SUMMARY_TAG_SUBAGENTS = Message("subagents", banner=False)
SUMMARY_TAG_LOCAL = Message("local", banner=False)
SUMMARY_BAR = Message("░░░░░░░░░░░░░░░░", banner=False)
SUMMARY_BAR_FILL = Message("▓", banner=False)
SUMMARY_BAR_HALF = Message("▒", banner=False)
SUMMARY_NO_PRICE = Message("—", banner=False)
SUMMARY_PARTLY_PRICED = Message("{cost}+", banner=False)
SUMMARY_TOTAL = Message("total: {cost}{unpriced}   cache saved: {saved} ({share} off {without})", banner=False)
SUMMARY_TOTAL_NO_PRICE = Message("total: {cost}{unpriced}   cache saved: —", banner=False)
SUMMARY_UNPRICED = Message(" ({rows} unpriced)", banner=False)
SUMMARY_NOT_SAVED = Message("This session is not saved, so it has no records to sum; /cost has its totals.")
SUMMARY_NOTHING = Message("No model calls or tool calls in this run yet.")
RUN_PREFIX = Message("-:-", banner=False)
RUN_DONE = Message("{prefix} done in {wall} · {calls}, {ok} ok, {failed} failed · {cost} (cache saved {saved})",
                   banner=False)
RUN_DONE_PARTLY_PRICED = Message(
    "{prefix} done in {wall} · {calls}, {ok} ok, {failed} failed · {cost} (cache saved {saved}) · {models} unpriced",
    banner=False)
RUN_DONE_NO_PRICE = Message("{prefix} done in {wall} · {calls}, {ok} ok, {failed} failed · no price",
                            banner=False)
RUN_DONE_MODEL = Message("{prefix}   {model} {tag}{pad}{cost}  {calls}", banner=False)
RUN_TOOL_CALLS_ONE = Message("{count} tool call", banner=False)
RUN_TOOL_CALLS_MANY = Message("{count} tool calls", banner=False)
RUN_CALLS_ONE = Message("{count} call", banner=False)
RUN_CALLS_MANY = Message("{count} calls", banner=False)
RUN_MODELS_ONE = Message("{count} model", banner=False)
RUN_MODELS_MANY = Message("{count} models", banner=False)
SESSION_TITLED = Message("Session titled: {title}")
SESSION_TITLE = Message("{title}")
SESSION_UNTITLED = Message("This session has no title. /name <text> gives it one; /name auto has the smol role write one.")
SESSION_AUTO_TITLE_NONE = Message("No title written: the smol role names no model (MODEL_ROLES), or the chat has nothing to name yet.")
SESSION_NOT_SAVED_TITLE = Message("This session is not saved. Nothing to title.")
CWD_IS = Message("{path}")
CD_DONE = Message("Working directory: {path}")
CD_NOT_A_DIR = Message("/cd: not a directory: {path}")
CD_OUTSIDE_JAIL = Message("/cd: outside the jail, /add it first. Jail: {root} Path: {path}")
CD_HIDDEN_IN_JAIL = Message("/cd: hidden in the jail, nothing to see there: {path}")
NO_JAIL = Message("There is no jail; /{verb} works under js -C DIR.")
ADD_BAD = Message("/add: {error}")
ADD_MISSING = Message("/add: no such path: {path}")
ADD_DONE = Message(
    "{path} is visible in the jail, {access}, from the next tool call. A running kernel or "
    "terminal session sees it after a restart.")
DROP_ROOT = Message("/drop: {path} is the -C root and cannot be dropped.")
DROP_UNKNOWN = Message("/drop: {path} was not added with /add.")
DROP_CWD = Message("/drop: the working directory is inside it, /cd out of it first: {path}")
DROP_DONE = Message("{path} is no longer visible in the jail.")
NO_QUEUED_PROMPTS = Message("No queued prompts.")
ALIAS_TOO_DEEP = Message("alias {name}: expands more than {max} aliases deep, so one probably leads back to itself.")
ALIAS_UNKNOWN_COMMAND = Message("alias {name}: unknown command {verb}")
KEY_UNBOUND = "unbound"
_HINT_ACTIONS = {
    "INSTALL_ASK_PROVIDER": {"a": ("add",)},
    "TURN_RUNNING": {"^C": ("interrupt",)},
    "STARTUP_HINT": {"Ctrl-D": ("eof",)},
    "PICKER_KEYS": {"↑↓/jk": ("up", "down"), "pgup/pgdn": ("page_up", "page_down"),
                    "/": ("search",), "enter": ("choose",), "q/esc": ("quit",)},
    "PICKER_KEYS_CHECKLIST": {"↑↓/jk": ("up", "down"), "/": ("search",), "space": ("toggle",),
                              "a": ("all",), "n": ("none",), "enter": ("choose",), "q": ("quit",)},
    "PICKER_KEYS_CHECKLIST_EDIT": {"↑↓/jk": ("up", "down"), "/": ("search",), "space": ("toggle",),
                                   "a": ("all",), "n": ("none",), "e": ("edit",),
                                   "enter": ("choose",), "q": ("quit",)},
    "PICKER_KEYS_SEARCH": {"enter": ("choose",), "esc": ("back",)},
    "PICK_HELP": {"tab": ("focus",), "↑↓": ("up", "down"), "enter": ("choose",),
                  "f": ("fetch",), "esc/q": ("quit",)},
    "SKILLS_KEYS": {"space": ("toggle",), "enter": ("choose",), "/": ("search",), "esc": ("back",)},
    "SKILLS_QUERY_KEYS": {"enter": ("choose",), "esc": ("back",)},
    "DEMO_HINT": {"PgUp/PgDn": ("scroll_up", "scroll_down"), "^O": ("fold_toggle",)},
    "STATUS_BELOW": {"PgDn": ("scroll_down",)},
}

TURN_RUNNING = Message("Turn running. {command} would clobber its context. ^C to cancel, or wait.")
UNKNOWN_COMMAND = Message("{verb} is not a command or an alias.")
UNKNOWN_SLASH_COMMAND = Message("Unknown command {verb}. /help lists the commands.")

# --- /help: what each command does -------------------------------------------

CMD_HELP = Message("Show this list. /help set NAME explains a setting and /help fset NAME an /fset entry, "
                   "with the values each takes; /help window lists the window keys and ops.")
CMD_SET = Message("Bare, every setting. A group (/set compaction) or a wildcard (/set *_FILE) lists those; "
                  "NAME shows one and the values it takes; NAME value changes it. NAME.key sets one entry "
                  "of a map such as EXTRA_PARAMS. /set -NAME puts back the value the session started with.")
CMD_FSET = Message("Bare, every entry of how js looks: formats, colours, THEME, CODE_STYLE. NAME or a wildcard "
                   "lists the entries it matches, an exact NAME with the values it takes; NAME value changes "
                   "it, refused when the value does not fit. /fset -NAME drops your value.")
CMD_SHOW = Message("Print settings as /set does without a value: every one, a group, a wildcard's matches or "
                   "one NAME, each with the value the next turn uses.")
CMD_SAVE = Message("Write what you changed this session (settings, model, /fset, handlers, aliases) into the "
                   "settings.json of your home, in place; handlers and aliases into the jsrc beside it. /save server writes this model's settings into its provider's "
                   "saved login instead.")
CMD_LOAD = Message("Run each line of a file as a command, its $NAMEs expanded; # starts a comment line. The "
                   "first failing line stops the file. A relative path starts where js started, or in a "
                   "loaded file at that file's directory.")
CMD_SOURCE = Message("The same as /load.")
CMD_ON = Message("Bare, list the handlers. /on EVENT command runs the command each time EVENT fires "
                 "(turn_start, tool_call, session_end and the rest; Tab completes them), its $NAMEs expanded "
                 "as it runs. Under tool_call, /exec can refuse or rewrite the call.")
CMD_ALIAS = Message("Bare, list the aliases; /alias name shows one and /alias name command defines one. $* in "
                    "the command is what you type after the alias; without $*, that goes on the end. "
                    "/alias -name removes one. A command's own name cannot be an alias.")
CMD_MODEL = Message("Switch the focused chat's model. Bare, the main window opens the picker and a worker "
                    "window shows its model. provider/name changes provider too when it has a saved login "
                    "or API_KEY is set. In main, /save keeps the change.")
CMD_PICK_MODEL = Message("Open the interactive provider and model picker for the focused chat.")
CMD_PROVIDER = Message("Show the provider, or switch this session to one: its saved login's URL, key and "
                       "headers, else the provider's own. A name js does not know is taken as an "
                       "OpenAI-compatible server.")
CMD_BASEURL = Message("Set the provider base URL for this session. Bare clears it.")
CMD_APIKEY = Message("Set the provider API key for this session. Bare clears it.")
CMD_LOGIN = Message("With NAME alone, switch to that provider as /provider does. With a key too, and then a "
                    "base URL and provider type if you give them, save login NAME and switch to it; a NAME "
                    "that is not a known provider needs the type.")
CMD_LOGOUT = Message("Forget this session's provider, base URL, API key and headers. The model and the saved "
                     "logins stay; /provider or /login sets a provider again.")
CMD_MODELS = Message("List the provider's models, fetched from it now: the first 50, or the first N.")
CMD_RESET = Message("Clear the model's context. The session log keeps the conversation.")
CMD_WIPE = Message("Start a new chat: js restarts in it with the same agent and options, and the current "
                   "chat stays saved as it is. An unsaved session is only cleared.")
CMD_PERSONA = Message("Print the system prompt, up to its first 2048 characters.")
CMD_TOOLS = Message(
    "Bare, the verbs and the model's tools now. /tools session ENTRY... changes this chat's tools with "
    "agent.yaml's entries: NAME, NAME:lazy, NAME:ban, globs and tag:NAME, applied in order over the tools "
    "now, a later one winning, e.g. /tools session *:ban, shell. show NAME... prints what the model is "
    "sent; edit NAME edits one tool's description, your home copy; reset goes back to the agent's own; "
    "rules shows the policy table.")
CMD_SKILL = Message(
    "List the enabled skills. Typed at the prompt, /skill name request sends that skill's instructions "
    "with the request; user-only skills work too, ones switched off in /skills do not.")
CMD_SKILLS = Message("Open the skill picker: switch each skill on or off. Enter sets SKILLS_DISABLED.")
CMD_TURNS = Message("Count the messages in context.")
CMD_COST = Message("Show the session's tokens and cost, in total and by model.")
CMD_STATS = Message("Show this run's summary: tool calls, time, and tokens and dollars per model, subagents included.")
CMD_COPY = Message("Copy the last answer, or the one N back, to the clipboard as plain text.")
CMD_VIEW = Message("Open the last answer, or the one N back, in the editor without sending anything.")
CMD_SESSION = Message("Open the session picker; words after it start a search. Picking another session "
                      "restarts js in it, in that session's directory.")
CMD_NAME = Message("Pin a title on this session, or print the one it has. /name auto has the smol role write one from the whole chat.")
CMD_JOBS = Message("List the running jobs (turns, subagents and the rest) with the ids /cancel takes, then "
                   "how the subagents stand.")
CMD_AGENTS = Message("Bare, focus the agents pane, or list the subagents where there is none. list prints the "
                     "tree; stop, pause, resume or open HANDLE acts on one; send HANDLE text messages it; "
                     "restart [HANDLE] reruns interrupted ones; new AGENT task starts one in the background.")
CMD_CANCEL = Message("Cancel the active turn, or the job with that id (/jobs lists them). /cancel queued "
                     "drops the queued prompts, as /flush does.")
CMD_AGENT = Message("Show this window's agent. /agent NAME starts a new conversation with that agent in this "
                    "window, or runs its benchmark suite; in the main window the main chat moves to a new "
                    "window first. A busy window refuses.")
CMD_WINDOW = Message("ircII's /window: ops run in order on the current window. A window number or name makes "
                     "it current, so /window 3 kill kills window 3; an op may be cut to any unique start (k "
                     "is kill, h is hide). Bare, the windows and who started each. /window help lists every "
                     "op, /window keys every key.")
CMD_DEMO = Message("Open a window drawing one of everything js shows, in the theme in force. Name groups to "
                   "draw only those: conversation, tools, notices, chrome, colors.")
CMD_FLUSH = Message("Drop the prompts queued behind the active turn and the lines typed to steer it; the turn "
                    "goes on.")
CMD_FOLD = Message("Bare, unfold every block in the window on screen, or fold them all when none is folded; "
                   "open unfolds them all, close folds them all.")
CMD_COMPACT = Message("Summarize the focused chat's older messages, keeping the recent ones; it must be idle, "
                      "and a worker needs a saved chat. -m (or --model) picks the summary model; the other "
                      "words give the summary a focus. /compact up to here compacts even when it saves "
                      "little. The session log keeps every message.")
CMD_COMPACT_AUTO = Message("Turn auto-compaction on or off.")
CMD_REFRESH_MODEL_CATALOG = Message("Force-refresh the local models.dev catalog now, and opencode-go's price list when you have an opencode-go login.")
CMD_QUIT = Message("Quit. A note after it reaches the model when this session is resumed.")
CMD_CD = Message(
    "Print the working directory, or change it; the model is told with your next message. Under -C, only "
    "inside the jail: the -C directory, a JAIL_BIND path or an /add path.")
CMD_ADD = Message("Under -C, show a path in the jail: read-only, or read-write with :rw. Adding it again "
                  "changes its access.")
CMD_DROP = Message("Under -C, stop showing a path added with /add.")
CMD_EXEC = Message(
    "Run a shell command; when it succeeds, its stdout goes to the model with your next message. In an "
    "/on handler it reads the event as JSON on stdin; under tool_call, exit 2 refuses the call and exit 3 "
    "runs it with the JSON object on stdout as its arguments.")

# --- /exec -------------------------------------------------------------------
EXEC_QUEUED = Message("exec: {lines} queued for the next message.")
EXEC_NO_OUTPUT = Message("exec: no output.")
EXEC_EXITED = Message("exec: {command} exited {status}: {detail}")
EXEC_TIMED_OUT = Message("exec: {command} killed after {seconds}s.")
EXEC_FAILED = Message("exec: {command} did not start: {error}")

# --- js --help ----------------------------------------------------------------

GENERATE_DESCRIPTION = Message("Generate media on a saved login, HTTP endpoint or Hugging Face Space.")

# `js cleanup`.
CLEANUP_DESCRIPTION = Message(
    "Clean agent workspaces on a clock: work unmodified for CLEANUP_ARCHIVE_AGE_MAX moves to the "
    "archive with its junk gone, is gzipped at CLEANUP_GZIP_AGE_MAX and tarred at CLEANUP_TAR_AGE_MAX. "
    "The cleanup agent then describes what was archived.")
CLEANUP_OPT_DIR = Message("A workspace to clean. Default: the CLEANUP_DIRS setting, else the home's work directory.")
CLEANUP_OPT_DRY_RUN = Message("Say what each workspace's run would do, and change nothing. No model is called.")
CLEANUP_OPT_NO_MODEL = Message("Apply the rules only; the cleanup agent does not run.")
CLEANUP_OPT_MODEL = Message("Model for the cleanup agent.")
CLEANUP_OPT_REASONING = Message("Reasoning level for the cleanup agent.")
CLEANUP_NOT_A_DIRECTORY = Message("js cleanup: {directory} is not a directory.")
CLEANUP_WORKSPACE = Message("{workspace} -> {archive}{mode}")
CLEANUP_TOTALS = Message(
    "  freed {freed}: {removed} removed, {moved} moved; {archived} archived, {gzipped} gzipped, "
    "{tarred} tarred; {patches} patches written")
CLEANUP_LEFT = Message("  left for you: {path}: {reason}")
CLEANUP_FAILED = Message("  failed: {path}: {error}")
CLEANUP_AGENT_FAILED = Message(
    "  the cleanup agent did not finish (exit {code}); {pieces} descriptions and {checkouts} checkouts "
    "are left for the next run")
GENERATE_MODEL = Message("media provider/model (default JS_<KIND>_MODEL)")
GENERATE_URL = Message("media endpoint, e.g. http://model@localhost:8888/v1")
GENERATE_SPACE = Message("Hugging Face Gradio Space, owner/name")
GENERATE_API_NAME = Message("Space function (default /generate)")
GENERATE_PARAM_JSON = Message("additional request field or named Space input (repeatable)")
GENERATE_PROMPT = Message("prompt or spoken script, - for stdin")
GENERATE_OUTPUT = Message("file to create, or - for stdout")
GENERATE_FORMAT = Message("output format, inferred from -o when possible")
GENERATE_DRY_RUN = Message("show request and destination without calling an endpoint")
GENERATE_AGENT = Message("writer agent by its full name, e.g. media-agents/h3-image")
GENERATE_ENHANCE_MODEL = Message("writer provider/model")
GENERATE_ENHANCE_URL = Message("writer endpoint, independent of -u")
GENERATE_IMAGE = Message("source image")
GENERATE_REF = Message("ordered reference path or URL (repeatable)")
GENERATE_SUBMIT_ONLY = Message("print the accepted job ID on stdout and exit")
GENERATE_RESUME = Message("retrieve a submitted job on the same route")
GENERATE_WIDTH = Message("width in pixels, with -H")
GENERATE_HEIGHT = Message("height in pixels, with -W")
GENERATE_STEPS = Message("denoising steps (num_inference_steps)")
GENERATE_CFG = Message("classifier-free guidance scale (guidance_scale)")
GENERATE_NEGATIVE_PROMPT = Message("what to keep out of the picture")
GENERATE_SEED = Message("noise seed, -1 for random")
GENERATE_SAMPLER = Message("sampler by ComfyUI's name, e.g. euler, dpmpp_2m")
GENERATE_SCHEDULER = Message("scheduler by ComfyUI's name, e.g. normal, karras")
GENERATE_LORA = Message("LoRA adapter the server has loaded, weight 1 by default (repeatable)")
GENERATE_OPERATIONS = {
    "t2i": Message("Generate an image from text."),
    "i2i": Message("Edit one or more images."),
    "t2v": Message("Generate a clip from text."),
    "i2v": Message("Animate a first frame."),
    "r2v": Message("Generate a shot from reference images."),
    "v2v": Message("Edit a video."),
    "extend-video": Message("Continue a video."),
    "music": Message("Compose a music track."),
    "sfx": Message("Generate a sound effect."),
    "tts": Message("Speak a script."),
    "stt": Message("Transcribe a recording."),
}

# The commands of `js.commands`, as `js --help` lists them.
COMMANDS_HEADING = Message("COMMANDS", banner=False)
COMMANDS_HELP = Message("Show the options of a command.", banner=False)
COMMANDS_ROW = Message("  js {name}   {summary}", banner=False)
COMMAND_GENERATE = Message("Generate images, video, music and speech.", banner=False)
COMMAND_INIT = Message("Make this directory a js project, or make the js home's directories.", banner=False)
COMMAND_ROTATE = Message("Move old sessions and logs to ~/.js/var/archive; --restore puts them back.", banner=False)
COMMAND_CLEANUP = Message("Archive old work in the agent workspaces on a clock, with its junk gone.", banner=False)
COMMAND_SCHEDULE = Message("Run js rotate or js cleanup every day, or js bump-deps every month, on this machine.",
                           banner=False)
COMMAND_BUMP_DEPS = Message("Bump js's dependencies in a worktree; land them when lint and tests pass.", banner=False)
COMMAND_EXPAND = Message("Print a prompt file, or an agent's whole prompt, expanded as a run sends it.", banner=False)
COMMAND_DEMO = Message("Print one of everything js draws, in the theme and settings in force.", banner=False)
COMMAND_BOARD = Message("Follow the agent board: what subagents and swarm agents post while they work.", banner=False)
COMMAND_SAY = Message("Send a message to a running main agent, or to one of its subagents.", banner=False)
COMMAND_AUTH = Message("Log in to a provider from flags with no screen, log out, list the logins.", banner=False)

# `js board` and `js say` (`js.board_cli`).
BOARD_DESCRIPTION = Message("Print the board log's latest entries and follow it as agents post: every board of "
                            "every run, or one.", banner=False)
BOARD_OPT_WHICH = Message("a room (the start of its name, as `-d` prints it) or a seat (main, t1.2): "
                          "only that board", banner=False)
BOARD_OPT_LINES = Message("how many of the latest entries to print first (default 40)", banner=False)
BOARD_OPT_NO_FOLLOW = Message("print them and stop", banner=False)
BOARD_FOLLOWING = Message("Following {log}; ^C stops.")
SAY_DESCRIPTION = Message("Send TEXT to the main agent of the newest running js (a REPL or js -p), or to the "
                          "subagent TARGET names (t1.2). It reads it at its next tool call, or wakes to it.",
                          banner=False)
SAY_OPT_WORDS = Message("main or a subagent's handle, then the message", banner=False)
SAY_OPT_ROOM = Message("the run's room, by the start of its name, when several run", banner=False)
SAY_NO_RUN = Message("No running js has a board to send to.")
SAY_NO_ROOM = Message("No running js has a board named {room}.")
SAY_NOT_THERE = Message("{target} is not on the board of {room}; on it: {members}.")
SAY_EMPTY = Message("the message is empty")
SAY_SENT = Message("Sent #{seq} to {target} on {room}.")

SHORT_HELP = Message(
    'js — one agent, one terminal.\n'
    '\n'
    'JOBS\n'
    '  js -p "task"                         Run a task and print the answer.\n'
    '  echo task | js -p                    Read the task from stdin.\n'
    '  js --agent defaultagent -p "task"    Choose an agent.\n'
    '  js -u http://qwen3:27b@box:11434/v1 -p "hello"\n'
    '                                       Use a custom model endpoint.\n'
    '  js --chat -p "question"              Chat with no tools or environment.\n'
    '  js --session NAME -p "continue"      Resume a session.\n'
    '  js --last -p "continue"              Resume this agent\'s latest session.\n'
    '  js --list-sessions --json            Inspect saved sessions.\n'
    '  js --list-agents                     List agents: what each is for, and whether it works.\n'
    '  js --list-models                     List runnable provider/model names.\n'
    '  js --list-models qwen \'<1.00\'        Narrow by words and by blended price:\n'
    '                                       3 x input + output, over 4, $ per million tokens.\n'
    '  js auth login                        Sign in to a provider on the login screen.\n'
    '  js auth login --help                 Sign in from flags alone, as an agent does.\n'
    '  js --verify                          Check agents and tool configuration.\n'
    '  js expand --agent NAME --trace       Show the prompt a run sends, each directive\n'
    '                                       and what it produced.\n'
    '  js expand FILE                       Print one prompt file expanded.\n'
    '  js --bench AGENT[:NN..MM],...        Run benchmarks: agents, globs, picks.\n'
    '  js --acp                             Serve Agent Client Protocol over stdio.\n'
    '  js --commit                          Run the commit agent.\n'
    '  js --compact SESSION                 Compact a session offline, append-only.\n'
    '  js -p "task" --json                  Print one final JSON object.\n'
    '  js -p "task" --json-stream           Stream JSON Lines during the run.\n'
    '  js -p "task" --loop 10               Repeat fresh turns.\n'
    '  js                                   Open the interactive REPL.\n'
    '\n'
    '{commands}\n'
    '\n'
    'RUN SETTINGS\n'
    '  -r WORD                 Reasoning effort sent to the provider; any word.\n'
    '  --temperature VALUE     Sampling temperature; --help-full lists the rest.\n'
    '  --extra KEY=VALUE       Override a setting for this run.\n'
    '  --home DIR              Use DIR as the js home: configuration, sessions and state.\n'
    '  -f PATH                 Attach a file or image; repeat for more files.\n'
    '  -C DIR                  Work inside DIR, with tools jailed there.\n'
    '  --max-out N             Cap output tokens.\n'
    '  --cap 60m|100k          Stop the run when its time or its tokens run out.\n'
    '  --tools LIST            Replace the agent\'s tools, agent.yaml grammar: "*:ban, jev".\n'
    '  --you-are TEXT          Use TEXT as the persona.\n'
    '  -n, --no-save           Run without saving a resumable session.\n'
    '  -q                      Omit the Continue command.\n'
    '  --debug-file PATH       Write the full request trace.\n'
    '  --help-full             Show every option, grouped by job.\n',
    banner=False)

# argparse: its headings, its refusal, and each option's help.
ARGS_USAGE_PREFIX = Message("Usage: ")
ARGS_POSITIONALS = Message("Arguments")
ARGS_OPTIONS = Message("Options")
ARGUMENTS_REFUSED = Message("{error}")
UNKNOWN_OPTION = Message("unknown option {option}")
BARE_WITH_AGENT = Message("--bare and --agent cannot be used together")
TOOLS_ENTRY_MATCHES_NOTHING = Message("--tools: {entry!r} matches no tool")
TOOLS_LIST_ENTRY_MATCHES_NOTHING = Message("tools: {entry!r} matches no tool")
UNEXPECTED_ARGUMENT = Message("unexpected argument '{word}'")
OPT_HELP_THIS = Message("Show this help and exit.")
OPT_HELP = Message("Show the short usage guide and exit.")
OPT_HELP_FULL = Message("Show the complete option reference and exit.")
OPT_LOGIN = Message("js auth login under its short name. With no other flag it opens the login screen; with flags it logs in with no screen. js --login --help shows them.")
OPT_LOGOUT = Message("js auth logout under its short name: remove a saved login and its cached models.")
OPT_MODELS_EDIT = Message("js auth models under its short name: a saved login's models, on the login screen or from flags.")
OPT_PROMPT = Message("Run one prompt and print the final answer. Reads stdin when the value is omitted or '-'. "
                     "Numbered, -p1 TEXT, it repeats: each -pN and -fN goes in the message by its number, lowest first.")
OPT_FILE = Message("Attach a file or image to a one-shot prompt; with no -p, the files are the prompt. Repeatable. '-' reads stdin bytes. "
                   "Numbered, -f0 FILE, it goes in the message by its number beside the -pN text.")
OPT_AGENT = Message(
    "Select an agent by name. Use '/' between nested directory names, e.g. -a meta/workflow-creator. "
    "Chats live in ~/.js/var/sessions/<project>/<chat>, definitions in ~/.js/etc/agents.")
OPT_MODEL = Message("Override the configured or env model for this session or prompt.")
OPT_URL = Message(
    "Reach an endpoint with no saved login in one string: [wire+]scheme://model[:key]@host/path. "
    "Wire is openai+, responses+ or anthropic+; with none, a path ending in /v1 is OpenAI "
    "chat-completions and anything else is Anthropic. The text after the last colon is the key "
    "when it looks like one; otherwise it stays in the model. No key: JS_API_KEY, else a dummy. "
    "No @: the model is JS_MODEL. E.g. http://qwen3:27b@box:11434/v1  |  "
    "anthropic+https://deepseek-v4-pro:sk-xxxx@api.deepseek.com/anthropic. "
    "Desugars to --extra MODEL/PROVIDER/BASE_URL/API_KEY, "
    "so an explicit --extra still wins.")
OPT_CD = Message(
    "Keep the agent in DIR, for every mode: -p, the REPL, --commit and the rest. DIR is the "
    "working directory. Every tool that starts a process runs under bubblewrap: DIR "
    "read-write, the system read-only, /home hidden except PATH directories and JAIL_BIND "
    "entries, a private /tmp, the network on. File tools refuse paths outside DIR and the "
    "bound paths. Needs bwrap.")
OPT_DEBUG = Message(
    "In prompt mode, stream the concise per-turn diagnostics and the answer live to the terminal: "
    "run header, tool-call lines, per-call timing. The full request trace still goes only to the "
    "chat's debug.log.")
OPT_DEBUG_FILE = Message(
    "Also write the full byte-honest request trace to PATH: unclipped system prompt, full tool-schema JSON "
    "with descriptions, the messages sent each call, and per-call timings. The clean final answer still "
    "prints to stdout. REQUEST_LOG always writes the same trace to the chat's debug.log.")
OPT_SESSION = Message(
    "Resume session NAME, looking in this directory's sessions first, then in all of them; "
    "start it when none is found. With no NAME, open the session picker.")
OPT_SESSION_KEY = Message("Derive a stable session name from agent, cwd and caller key.")
OPT_NO_SAVE = Message("Do not save this run: no session is written, so it cannot be resumed.")
OPT_QUIET = Message("Suppress the resume hint after a one-shot prompt.")
OPT_REASONING = Message(
    "Thinking effort word, sent as typed: off|minimal|low|medium|high|xhigh|max or any other word. "
    "A model js recognizes may take it as its nearest effort; the banner shows what was sent.")
OPT_MAX_OUT = Message("Max output tokens per call.")
OPT_CAP = Message(
    "A hard budget for this run: time as 90s, 60m or 2h; tokens as 100k, 1.5M or a bare number. "
    "Give both, as --cap 60m --cap 100k, and whichever runs out first ends the run. "
    "Tokens count every model call of the run, its subagents included: uncached input, cache writes "
    "and output. Cache reads are not counted. What is left shows on the REPL's status bar, or on "
    "stderr after each model call of a -p run. At zero the run stops as ^C stops it, its chat saved, "
    "and js exits 124.")
OPT_TEMPLATE_KWARGS = Message(
    "Set TEMPLATE_KWARGS: key=value entries sent as chat_template_kwargs, e.g. enable_thinking=false. "
    "A value is read as JSON; one that is not JSON is a string.")
OPT_SETTING_FLAG = Message("Set {setting} for this run.")
OPT_SYSTEM_PROMPT_FILE = Message(
    "Use one file as the full system prompt, with inline directives, and defaultagent's tools. "
    "No agent directory, *-env.md or AGENTS.md.")
OPT_SYSTEM_PROMPT = Message("Use TEXT in place of the agent's *-prompt.md files. Everything else about the agent loads.")
OPT_YOU_ARE = Message(
    "System prompt is only 'You are <model> running inside the js agent', then TEXT. "
    "No tools, envctx, AGENTS.md, skills or MCP; --tools adds tools.")
OPT_APPEND_SYSTEM_PROMPT = Message("Append TEXT to the selected system prompt.")
OPT_NO_ENV = Message("Skip the agent's *-env.md files and envctx output.")
OPT_CHAT = Message(
    "Plain chat: no tools, *-env.md, AGENTS.md, skills or MCP. With --agent, that agent's *-prompt.md is the "
    "persona; without it, no persona. --tools still adds tools.")
OPT_TOOLS = Message(
    "Replaces the agent's tools with LIST, in agent.yaml's grammar: NAME:eager, NAME:lazy, NAME:ban, a bare "
    "NAME meaning NAME:eager, globs and tag:NAME, separated by commas or spaces, e.g. "
    "--tools \"*:ban, shell, fetch:lazy\".")
OPT_NO_TOOLS = Message("Run with zero tools.")
OPT_PI = Message("Use Pi read, bash, edit and write alongside compatible js tools.")
OPT_PI_STRICT = Message("Use only Pi read, bash, edit and write.")
OPT_NO_AGENTS_MD = Message("Do not load JS.md or AGENTS.md instruction files.")
OPT_NO_SKILLS = Message("Disable skill discovery and the skill tool.")
OPT_NO_MCP = Message("Disable MCP servers.")
OPT_BARE = Message("Run the slim agent with no envctx, skills or MCP.")
OPT_VERIFY = Message("Validate configuration, agents, and reachable skills without executing prompts.")
OPT_BENCH = Message(
    "Benchmark mode: run NN-benchmark.md turns each on a clean slate and saved as a chat "
    "of its own, measuring TTFT, tok/s and turn time. SELECTOR is comma-separated AGENT[:PICK]: "
    "AGENT an agent or a glob such as benchmarks/*, PICK NN or NN..MM by file number. "
    "Repeat --bench to queue more; all run one after another. --session RUN finishes an "
    "interrupted run. Pair with --stats-json or --stats-csv.")
OPT_LOCK = Message("Refuse to start while another --lock run of the same agent is running. Works with --bench, --agent, or a bare run.")
OPT_LOOP = Message(
    "Repeat fresh invocations: a count, minutes as 45M, hours as 3H, or bare until Ctrl-C. "
    "The deadline is checked between invocations; all other options carry through.")
OPT_STATS_JSON = Message("Write per-turn stats to PATH as JSON: ttft, tok/s, turn time, tokens.")
OPT_STATS_CSV = Message("Write per-turn stats to PATH as CSV.")
OPT_EXTRA = Message(
    "Set a setting for this run, e.g. --extra SUBAGENT_DEPTH_MAX=3. May be repeated. "
    "Wins over env and every config file.")
OPT_PRESET = Message(
    "Layer the settings.<name>.json and jsrc.<name> preset files on top of the base config, in order. "
    "The last wins. Comma-list and/or repeatable: --preset fast,debug. Looks for them in the home "
    "and in project .js/. Still below env and --extra.")
OPT_NO_LOCAL_CONFIG = Message("Ignore each project .js/ layer: its settings.json, jsrc and their .local files.")
OPT_HOME = Message("Use DIR as the js home, holding all configuration, sessions and state; overrides JS_HOME.")
OPT_NO_GLOBAL_CONFIG = Message("Ignore the home's settings.json, jsrc and its presets.")
OPT_ISOLATE = Message("Use the nearest project .js/ as an isolation border if it is closer than any marker.")
OPT_NO_ISOLATE = Message("Ignore every .isolate marker for this run.")
ISOLATE_TRACKED = Message("{marker} is tracked by git, so it is ignored. A .isolate belongs in your "
                          "global gitignore, not in a commit.")
OPT_MIGRATE_CONFIG = Message("One-shot: move the settings lines of each jsrc read here into the settings.json beside it, and a legacy config.toml into ~/.js/settings.json, then exit.")
OPT_LAST = Message("Resume the most recently used session for this agent.")
OPT_LAST_PROMPT = Message("--last -p: run one prompt in the most recently used session for this agent.")
LAST_PROMPT_WITH_PROMPT = Message("-lp already takes the prompt; drop -p")
PIECE_NEEDS_FILE = Message("{option} needs a file after it")
PIECES_MIXED = Message("number every -p and -f (-p1 TEXT, -f0 FILE), or none of them")
OPT_ACP = Message("Serve Agent Client Protocol over stdio.")
ACP_UNSUPPORTED = Message("--acp cannot be combined with {option}.")
ACP_HELP_UNSUPPORTED = Message("Run help separately from --acp.")
OPT_JSON = Message("Print the completed run or listing as one JSON object.")
OPT_JSON_STREAM = Message("Stream JSON Lines while the run executes.")
OPT_LIST_SESSIONS = Message("List saved sessions; requires --json.")
OPT_LIST_AGENTS = Message(
    "List the agents: what each is for, its kind, its layer and whether it works, with the reason when it does not. "
    "FILTER is comma-separated terms: a kind, which is subagent, chat, benchmark, stage or none; healthy or "
    "unhealthy; NS: for a namespace; or a glob over names.")
OPT_LIST_PROVIDERS = Message("List providers; requires --json.")
OPT_LIST_LOGINS = Message("List saved logins; requires --json.")
JSON_FLAGS_EXCLUSIVE = Message("--json and --json-stream cannot be used together")
JSON_UNSUPPORTED = Message("{mode} is not supported with {command}")
LIST_REQUIRES_JSON = Message("{command} requires --json")
SWARM_CLI = Message("Post on a swarm bus, list who is on it, ask whether it is quiet, see or post work, "
                    "or run a spec of agents in one process.")
SWARM_SEND = Message("Post a message. A text of - or no text reads stdin.")
SWARM_SEND_TO = Message("An agent's name, or * for everyone else on the bus.")
SWARM_SEND_KIND = Message("say, ask, reply, done, or stop. A stop ends the agent after its current turn.")
SWARM_MEMBERS = Message("Who is on the bus, asleep or working, and what each holds.")
SWARM_QUIET = Message("Exit 0 when every agent on the bus is asleep with an empty inbox, else 1.")
SWARM_CELLS = Message("The work board: open and taken tasks first, done ones last.")
SWARM_POST = Message("Put a task on the work board. A body of - reads stdin.")
SWARM_RUN = Message("Run every agent in a JSON spec in this one process; events go to stdout.")
OPT_LIST_MODELS = Message(
    "List every logged-in provider's models, one provider/model per line, the exact --model value. "
    "TERM words narrow it: each line kept contains every word, case-insensitive; ^word matches the "
    "line's start; * and ? glob. A provider name lists that provider's models. "
    "'<1.00', '<=', '>', '>=' keep models by blended price: 3 x input + output, over 4, per million tokens.")
OPT_REFRESH_MODEL_CATALOG = Message("Force-refresh js's local models.dev catalog now, and opencode-go's price list when you have an opencode-go login.")
OPT_COMMIT = Message(
    "Run the built-in commit agent against the target dir, the cwd by default. A missing repo is initialized.")
OPT_COMPACT = Message("Compact an existing session id or path offline, append-only.")
# `js init` and `js init agent NAME`.
INIT_DESCRIPTION = Message("Make the current directory a js project: git init outside a repository, and a .js/ "
                           "with a settings.json, an empty jsrc, etc/agents/, etc/commands/, lib/skills/, bin/ and the links "
                           "agents -> etc/agents and skills -> lib/skills. Never overwrites. "
                           "js init agent NAME makes a new agent in the home instead.")
INIT_EPILOG = Message("In the js home, in the directory holding it as .js, or with --home naming it, js init "
                      "makes the home's directories, a settings.json and an empty jsrc instead; it never runs git there and "
                      "copies no stock files: the shipped defaults/ are read where they are, and a file put "
                      "in the home replaces the shipped one of the same name.")
INIT_OPT_FULL = Message("For a project: also a README.md, an MIT LICENSE and a .gitignore, each only if missing.")
INIT_OPT_ARCHIVE = Message("For the home: what --backup does, then HOME-YYYY-MM-DD.tar.gz of the moved home, "
                           "beside the home or in DIR, by tar czvf. Then it asks before deleting the moved home.")
INIT_OPT_BACKUP = Message("For the home: move it aside to HOME-YYYY-MM-DD, then make a new, empty home. "
                          "Sessions, logs, logins and everything else stay in the old one.")
INIT_AGENT_DESCRIPTION = Message("Make a new agent NAME in the home's agents directory: an agent.yaml from the "
                                 "scaffold template and an empty 01-prompt.md.")
INIT_AGENT_EPILOG = Message("Examples: js init agent -t shell,kernel,toolbox -p \"You review diffs.\" "
                            "reviewer; js init agent -j '{{\"agent\": \"reviewer\", \"tools\": [\"shell\", \"fetch:lazy\"], "
                            "\"model\": \"...\", \"reasoning\": \"high\", \"prompt\": \"...\"}}'.")
INIT_OPT_AGENT_NAME = Message("The agent's name; a:b makes agent b inside agent a. With -j it may come from the "
                              "object's agent key instead.")
INIT_OPT_AGENT_TOOLS = Message("The agent.yaml tools, replacing the scaffold's, in agent.yaml's grammar: "
                               "NAME:eager, NAME:lazy, NAME:ban, a bare NAME meaning NAME:eager, globs and "
                               "tag:NAME, separated by commas or spaces, e.g. -t \"*:ban, shell, patch:lazy\".")
INIT_OPT_AGENT_MODEL = Message("The agent.yaml model.")
INIT_OPT_AGENT_SECONDARY_MODEL = Message("The agent.yaml secondary_model.")
INIT_OPT_AGENT_REASONING = Message("The agent.yaml reasoning effort.")
INIT_OPT_AGENT_MAX_TOKENS = Message("The agent.yaml max_tokens, the per-call output cap.")
INIT_OPT_AGENT_PROMPT = Message("The text of 01-prompt.md; without it the file is empty.")
INIT_OPT_AGENT_JSON = Message("The whole order as one JSON object: agent (the name), prompt, and any agent.yaml "
                              "key (tools, model, secondary_model, reasoning, max_tokens, sampling, models, "
                              "aliases). tools is a list of entries as in agent.yaml, e.g. [\"*:ban\", \"shell\", "
                              "\"fetch:lazy\"]. Goes alone, without the other flags.")
INIT_AGENT_NAME_MISSING = Message("the agent needs a NAME, or an agent key in the -j object")
INIT_AGENT_JSON_ALONE = Message("-j carries the whole order; put {flags} in the JSON object instead")
INIT_AGENT_JSON_INVALID = Message("-j is not JSON: {error}")
INIT_AGENT_JSON_NOT_OBJECT = Message("-j must be a JSON object")
INIT_AGENT_JSON_NAME_DIFFERS = Message("NAME {name} and the -j agent {agent} differ")
INIT_AGENT_JSON_PROMPT_NOT_TEXT = Message("the -j prompt must be a string")
INIT_OPT_AGENT_KIND = Message(
    "What the agent is written for, its agent.yaml kind: subagent, delegated to by another agent; "
    "chat, talking with you; benchmark, run with --bench; or stage, one step of a pipeline.")
INIT_OPT_AGENT_DESCRIPTION = Message("What the agent is for, in one line: its agent.yaml description.")
INIT_MADE = Message("Made {made} in {directory}")
INIT_MADE_LEFT_ALONE = Message("Made {made}, left alone: {kept}. In: {directory}")
INIT_NOTHING_MADE = Message("Nothing to make, already there: {kept}. In: {directory}")
INIT_IN_USER_HOME = Message("Not here: {directory} is your home directory, and its .js is not the js home. "
                            "Run js init there with --home naming the js home to set that up.")
INIT_FULL_IN_HOME = Message("--full is for a project; in the js home, js init makes the home's directories, a settings.json and an empty jsrc.")
INIT_HOME_ONLY = Message("{flag} is for the js home; in a project, js init never replaces anything.")
INIT_HOME_MADE = Message("Made {made} in {home}")
INIT_HOME_MADE_REST_THERE = Message("Made {made}; the other {kept} of the layout were already there. In: {home}")
INIT_HOME_NOTHING_MADE = Message("Nothing to make; left alone {kept} already there. In: {home}")
INIT_HOME_MOVED = Message("Moved {home} to {moved}.")
INIT_HOME_ARCHIVED = Message("created {path}")
INIT_HOME_ARCHIVE_DIR_MISSING = Message("{directory} is not a directory; nothing moved")
INIT_HOME_ARCHIVE_DIR_READ_ONLY = Message("{directory} is not writable; nothing moved")
INIT_HOME_ARCHIVE_DIR_IN_HOME = Message("{directory} is inside the home, which moves; nothing moved")
INIT_HOME_DELETE_ASK = Message("Delete: {path} [y/N] ", banner=False)
INIT_HOME_KEPT = Message("Kept {moved}.")
INIT_HOME_ARCHIVE_FAILED = Message("tar did not finish {path}: {error}. {moved} is as it was.")
INIT_HOME_REMOVE_FAILED = Message("Removing {moved} stopped: {error}")
INIT_TEMPLATE_MISSING = Message("Scaffold template missing: {path}")
INIT_AGENT_EXISTS = Message("Agent {agent} already exists, nothing made: {path}")
INIT_AGENT_SHADOWS_STOCK = Message("Agent {agent} shadows the stock agent of that name.")
INIT_AGENT_MADE = Message("Made agent {agent} at {path}")
OPT_IM_A_PUSSY = Message(
    "Opt out of inline-code execution for this run: !{{sh|python|c|node ...}} directives and ```!lang fences "
    "stay as written instead of running. Inline code runs by default. Set INLINE_CODE off or "
    "JS_INLINE_CODE=0 to make that permanent. {{{{VAR}}}} env expansion and !{{env}}/!{{file}} are "
    "always on.")
OPT_NO_SHELL_HISTORY = Message(
    "Keep your recent shell commands out of the prompt for this run: envctx skips its recent_shell block. "
    "Set ENVCTX_HIST=0 in your environment to make that permanent.")
OPT_TARGET = Message("Target path for built-in commit mode.")

# `python -m js.toolstats`, `python -m js.tooldiag`.
TOOLSTATS_DESCRIPTION = Message(
    "Summarize one js session's tool traffic as a single JSON object: calls per tool, results that came "
    "back as errors, assistant turns, bytes of arguments and results, and shell commands that reached for "
    "a plain Unix tool where a dedicated tool may exist.")
OPT_TOOLSTATS_PATH = Message("Session JSONL to summarize.")
OPT_TOOLSTATS_LATEST = Message("Summarize the newest session instead of a path.")
OPT_TOOLSTATS_DATA_DIR = Message("Directory holding var/sessions/. The js home by default.")
OPT_TOOLSTATS_AGENT = Message("Restrict --latest to this agent's sessions.")
OPT_TOOLSTATS_TAG = Message("Prefix the JSON line with this word, e.g. TOOLSTATS.")
OPT_TOOLSTATS_EXTRA = Message("Extra key=value to include. Repeatable.")
TOOLSTATS_NEEDS_PATH = Message("Give a session path or --latest.")
TOOLDIAG_DESCRIPTION = Message("Per-tool byte cost of model-facing descriptions and parameter schemas.")
OPT_TOOLDIAG_SURFACE = Message("Tool entries as js --tools takes them, e.g. \"shell, read, fetch:lazy\". The full "
                               "default registry by default.")

# --- js --list ------------------------------------------------------------------


# --- One-shot and startup ----------------------------------------------------

BAD_REASONING = Message("--reasoning {value}: {error}")
BAD_FLAG_VALUE = Message("{flag} {value}: {error}")
PROMPT_EMPTY = Message("Prompt is empty.")
TURN_INTERRUPTED = Message("Turn interrupted.")
# --cap (js/run_cap.py): a value it does not take, a mode it does not run in,
# what is left after a -p run's model call, and the cap that ran out.
CAP_BAD_VALUE = Message("--cap {value}: give time as 90s, 60m or 2h, or tokens as 100k, 1.5M or a bare number, above 0.")
CAP_MODE = Message("--cap budgets the REPL or a -p run; {option} is neither.")
CAP_LEFT = Message("cap: {left} left")
CAP_RAN_OUT_TIME = Message("--cap {cap} ran out after {elapsed}: the run stopped.")
CAP_RAN_OUT_TOKENS = Message("--cap {cap} ran out at {spent} tokens: the run stopped.")
TURN_INTERRUPTED_KEPT = Message("Turn interrupted. Partial work kept.")
TURN_ABORTED = Message("Turn cancelled before the model answered; the prompt was dropped.")
NO_ANSWER = Message("The model returned no answer.")
CONTINUE_HINT = Message("Continue: {command}")

# One-shot: what a turn is doing, while nothing else shows it.

# --- Benchmarks --------------------------------------------------------------

NO_BENCHMARKS = Message("Agent {agent!r} has no NN-benchmark.md files.")
BENCH_SELECTOR_EMPTY = Message("--bench {selector!r}: an item is empty; items are comma-separated AGENT[:PICK]")
BENCH_PICK_INVALID = Message("--bench {item!r}: PICK is NN or NN..MM, not {pick!r}")
BENCH_PICK_DASH = Message("--bench {item!r}: a range is written NN..MM, so {pick!r} is {range}")
BENCH_PICK_BACKWARDS = Message("--bench {item!r}: the range {pick} ends before it starts")
BENCH_PICK_NONE = Message("--bench {item!r}: {agent} has no benchmark in that pick; its numbers are {numbers}")
BENCH_PICK_DUPLICATE = Message(
    "--bench {item!r}: {agent} has more than one benchmark numbered {number} ({files}), so a pick is ambiguous")
BENCH_GLOB_NONE = Message("--bench {item!r}: no agent matching {pattern} has benchmark files")
BENCH_RUN_NOT_FOUND = Message("--bench --session {session}: no bench run has that name")
BENCH_SKIPPED = Message("bench {name}: finished in {session}, skipped")
BENCH_CONTINUE = Message("bench {name}: continuing {session}")
BENCH_RESUMED = Message("{name} (resumed)", banner=False)
BENCH_START = Message("bench {name}: {prompt}")
BENCH_DIRECTORY = Message("bench {name}: working in {directory}")
BENCH_FRESH_DIR_VALUES = Message("BENCH_FRESH_DIR is one of {values}, not {value!r}")
BENCH_FAILED = Message("{name}: {error}")
BENCH_ROW = Message("{name}: {tokens} tok  {tps:.1f} tok/s  ttft {ttft}  wall {wall:.2f}s")
STATS_WRITTEN = Message("Stats: {path}")

# --- Commit agent ------------------------------------------------------------

COMMIT_TARGET_MISSING = Message("Commit target does not exist: {path}")
COMMIT_TARGET_NOT_DIR = Message("Commit target is not a directory: {path}")
GIT_INIT_FAILED = Message("git init failed in {path}: {error}")
SNAPSHOT_FAILED = Message("Worktree snapshot not saved, so this commit run has no backup to go back to: {error}")
SNAPSHOT_SAVED = Message("Worktree snapshot saved: {path}")
SURVEY_FAILED = Message("Commit survey failed for {path}: {error}")
SURVEY_EXITED = Message("commit_helper survey exited {code}")

# --- Model listing, presets, binaries ---------------------------------------

NO_LOGINS = Message("No providers logged in. Run js --login <provider>.")
MODEL_LIST_FAILED = Message("{provider}: models not listed: {error}")
MODEL_NO_MATCH = Message("No model matches {term!r}.")
MODEL_NO_MATCH_SKIPPED = Message("No model matches {term!r} (not searched: {skipped}).")
MODEL_SEARCH_NEEDS_KEY = Message("{provider} needs a key")
MODEL_PRICE_FILTER_BAD = Message(
    "Price filter {word!r} is not <N, <=N, >N or >=N (N: dollars per million tokens, e.g. '<1.00').")
MODEL_SEARCH_UNREACHABLE = Message("{provider} unreachable")
PRESET_NOT_FOUND = Message("--preset {name}: no settings.{name}.json or jsrc.{name}. Looked in {looked}.")
PRESET_NO_CONFIG_DIRS = Message(
    "--preset {name}: nowhere to look for settings.{name}.json or jsrc.{name}: --no-global-config, "
    "--no-local-config or an .isolate border leaves this run reading neither the home nor a project .js/.")
BINARY_MISSING = Message("{name} not in tools/bin or PATH. {user} uses it. just install provisions it.")

# --- The REPL ----------------------------------------------------------------

NO_SKILLS = Message("No skills found.")
SKILL_ROW = Message("{name} {source} {description}", banner=False)
SKILL_ROW_USER_ONLY = Message("{name} user-only {source} {description}", banner=False)
SKILL_HINT = Message("/skill <name> [request] sends one with your request.")
DROPPED_QUEUED = Message("Dropped {prompts}.")
QUEUED = Message("Queued. {ahead} ahead.")

# --- Command-line flags ------------------------------------------------------

BAD_URL_SPEC = Message("-u: {error}")
BAD_BASE_URL = Message("JS_BASE_URL: {error}")
JAIL_REFUSED = Message("{error}")
LIST_EXCLUSIVE = Message(
    "--list-sessions only lists: run it without -p, --session, --session-key, --agent, --commit, --compact, "
    "--bench or --target.")
LAST_WITH_SESSION = Message("--last and --session are mutually exclusive.")
NO_PREVIOUS_SESSION = Message("--last: agent {agent} has no session to resume yet. Run without --last to start one.")
DEBUG_FLAGS_EXCLUSIVE = Message("--debug and --debug-file are mutually exclusive.")
MODES_EXCLUSIVE = Message("--commit and --compact are mutually exclusive.")
FILE_NEEDS_PROMPT_MODE = Message("-f/--file works only with a prompt or a pipe. Use @path in the REPL.")
BENCH_EXCLUSIVE = Message("--bench is its own mode. Name the agents as --bench SELECTOR, without --agent or a built-in mode.")
COMMIT_WITH_AGENT = Message("--commit always uses the built-in commit agent. Omit --agent.")
STDIN_TWICE = Message("stdin cannot be both the prompt and an attachment.")
STDIN_ATTACHMENT_NOT_PIPED = Message("-f - requires piped stdin bytes.")
# Raised as exception text and shown through FAILED.
ATTACHMENT_NOT_FOUND = Message("Attachment not found: {path}")
ATTACHMENT_TRUNCATED = Message("Attachment {path} cut to {kept} of {size} bytes: the whole file needs about {need} tokens, and {left} are left for it in a request whose chat already takes {used} of {limit}.")
ATTACHMENT_REFERENCED = Message("Attachment {path} referenced by path ({size} bytes exceeds the {cap}-byte inline budget).")
ATTACHMENT_LEFT_AS_TEXT = Message("{word} names no file: it stays in the text, nothing attached.")
ATTACHMENT_NOT_A_FILE = Message("Attachment is not a regular file: {path}")
ATTACHMENT_UNREADABLE = Message("Attachment {path} not read: {error}")
# The paste-image key (js.clipimage): one line, and the input line is unchanged.
CLIPBOARD_NONE = Message("No clipboard: no Wayland or X11 display. PASTE_IMAGE_COMMAND names a command that prints the image.")
CLIPBOARD_TOOL_MISSING = Message("Clipboard image not read: {tool} is not installed.")
CLIPBOARD_READ_FAILED = Message("Clipboard image not read: {tool}: {error}")
CLIPBOARD_NO_IMAGE = Message("No image on the clipboard.")
SESSION_NAME_ABSOLUTE = Message("Session name is not a relative path: {session}")
SESSION_NAME_REFUSED = Message("Not a session name: {session!r}: {why}")
SESSION_NAME_NESTED = Message("A new session's name is one directory name, without /: {session}")
NOT_SAVED_NO_RESUME = Message("-n: not saved, so this run cannot be resumed.")

# --- REPL startup ------------------------------------------------------------

# Each a line of the REPL's opening lines; js/fset gives them their colours.
STARTUP_TITLE = Message("me — js agent", banner=False)
STARTUP_AGENT = Message("Agent:  {agent}", banner=False)
STARTUP_MODEL = Message("Model:  {model}", banner=False)
STARTUP_PROMPT = Message("Prompt: {prompt}", banner=False)
STARTUP_MEMORY = Message("Memory: {memory}", banner=False)
STARTUP_ISOLATED = Message("Config: isolated at {layer} ({by})", banner=False)
STARTUP_HINT = Message("Type exit or Ctrl-D to quit. /help lists commands.", banner=False)
RESUMED_MODEL = Message("Model: {model}")
RESUME_MODEL_FALLBACK = Message("No login for {stamped}, the model this session last ran on. Continuing on {model}.")
RESUMED = Message("Resumed: {messages}.")
EMPTY_SESSION = Message("Empty session. Nothing to resume: {path}")
# One line per subagent the chat's killed process left mid-turn (`task_records`).
SUBAGENT_INTERRUPTED = Message("Interrupted subagent {handle} · {label} · {agent} · {folder}")
SUBAGENT_INTERRUPTED_NO_CHAT = "no chat yet"
SUBAGENTS_INTERRUPTED_HINT = Message("/agents restart restarts them all, /agents restart <handle> one; the agent was told too.")
PROMPT_CHANGED = Message("Agent prompt changed on disk. Session keeps the one it started with.")
NO_SUCH_AGENT = Message(
    "No such agent: {agent}. Looked in project .js/etc/agents, {agents_dir}, and repo prompts. "
    "Create {new_dir}/ with NN-*.md prompt files and an optional agent.yaml manifest.")

# --- A turn ------------------------------------------------------------------

# The turn's own report lines. `label` is "" or the caller's, "Subagent 2: ".
RUN_LINE = Message("run  {fields}")
CALL_STATS = Message("{label}{ms}ms  finish={finish}  tool_calls={tool_calls}  {tokens} tok  {tps:.1f} tok/s{ttft}{cache}")
RETRY_BUDGET_EXHAUSTED = Message("Turn stopped: the model call failed on every retry.")
MCP_EAGER_SERVER_DOWN = Message("MCP server {server!r} is eager but did not start, so its tools are not on the surface: {error}")
RESPONSE_INCOMPLETE = Message("Response incomplete: {reason}")
MAX_OUTPUT_ESCALATED = Message("Reply hit its output cap of {before}; sending again with {after}.")
MAX_OUTPUT_DEFAULT_ESCALATED = Message("Reply hit the provider's default output cap; sending again with {after}.")
SIGNED_REASONING_DROPPED = Message(
    "The provider refused replayed reasoning; dropped it from {messages} messages and sending again.")
IMAGES_REFUSED = Message(
    "{model} takes no images; dropped them, sending again, and sending it none for the rest of the run.")
THINKING_TURN_RESTARTED = Message(
    "The provider refused this turn's thinking; restarted the turn from {messages} messages and sending again.")
MAX_OUTPUT_RESUMING = Message("Reply hit its output cap; asking the model to resume, {n} of {limit}.")
RETRY_WAIT = Message("Retry {n}/{of} in {seconds:.1f}s: {failure}")
RETRY_GAVE_UP = Message("Gave up after {n} retries: {failure}")
RETRY_DROPS_PARTIAL_REPLY = Message("The reply above was cut off mid-stream and is dropped; the retry's reply follows.")
RETRY_COUNTDOWN = Message("Retry {n}/{of} in {seconds:.0f}s")
FIRST_BYTE_COUNTER = Message("Waiting for first byte {waited}")
STEERED = Message("Steered.")

# A subagent's run, from launch to end. `handle` is its run's path from the
# chat (`defaultagent-02/coder-01`: coder-01, started by defaultagent-02), or
# its agent when it is not saved; `position` is "" or SUBAGENT_POSITION's
# words; `label` says what it is for; `effort` is "" or SUBAGENT_EFFORT's
# words; `tokens` is "" or SUBAGENT_TOKENS's; `window` is "",
# SUBAGENT_WINDOW's or SUBAGENT_NO_WINDOW's words.
SUBAGENT_STARTED = Message("Subagent {name}{position} started: {label}  {model}{effort}{window}")
SUBAGENT_FINISHED = Message("Subagent {name}{position} {outcome}: {label}  {elapsed}{tokens}")
SUBAGENT_POSITION = Message(" ({index} of {total})", banner=False)
SUBAGENT_EFFORT = Message(" effort {effort}", banner=False)
SUBAGENT_WINDOW = Message("  window {number}", banner=False)
SUBAGENT_NO_WINDOW = Message("  no window: WINDOW_MAX ({max}) windows are open", banner=False)
SUBAGENT_OUTCOME_OK = Message("ok", banner=False)
SUBAGENT_OUTCOME_ERROR = Message("error", banner=False)
SUBAGENT_OUTCOME_CANCELLED = Message("cancelled", banner=False)
SUBAGENT_TOKENS = Message("  {prompt_tokens:,} tok in  {output_tokens:,} tok out", banner=False)
FLIGHT_LOG_FAILED = Message("Compaction flight log not written; the compaction goes on without it: {error}")
COMPACTION_FAILED = Message("Compaction failed: {error}")

# --- The network channel -----------------------------------------------------

# A network line built from pieces, and a line behind its caller's label.
NET_LINE = Message("{text}")
NET_LABELLED = Message("{label}: {text}")
NET_CONNECTING = Message("Connecting: {url}")
NET_CONNECTED = Message("Connected: {host}  {ms}ms")
NET_ROLE_CONNECTING = Message("{role}: connecting {url}")
NET_ROLE_CONNECTING_AGENT = Message("{role}: connecting {url}  agent={agent}")
NET_ROLE_CONNECTED = Message("{role}: connected: {host}  {ms}ms")
NET_COMPACTING = Message("Compacting: {model} via {url}")
NET_CACHE_BREAK = Message(
    "Prompt cache break: cache read {before} -> {after} tokens, down {drop:.0%}, {idle}s since the last request")
# A failed request: what failed (an HTTP status, or one of the kinds below,
# each painted in COLOR_ERROR), then what it names.
NET_FAILURE = Message("{kind}: {detail}", banner=False)
NET_STATUS_FAILURE = Message("{status} {reason}", banner=False)
NET_FAILURE_STATUS = Message("{status}", banner=False)
NET_FAILURE_TYPE = Message("{name}", banner=False)
NET_DNS_FAILURE = Message("DNS failure", banner=False)
NET_TIMEOUT = Message("Timeout", banner=False)
NET_CONNECT_FAILED = Message("Connection failed", banner=False)
NET_OUTAGE_OVERLOADED = Message("{service} is overloaded right now.", banner=False)
NET_OUTAGE_UNAVAILABLE = Message("{service} is unavailable right now{status}.", banner=False)
NET_OUTAGE_EMPTY = Message("{service} closed the connection before sending a reply.", banner=False)
NET_OUTAGE_ACCOUNT = Message("The proxy has no usable account right now.", banner=False)
NET_OUTAGE_ACCOUNT_OVERLOAD = Message("The proxy has no usable account after {service} reported overload.", banner=False)
NET_OUTAGE_RETRY = Message("{failure} Retrying in {seconds:.1f}s (attempt {n}/{of}).")
NET_OUTAGE_STOP = Message("{failure} Stopped after {n} retries; try again later or choose another provider.")
NET_OUTAGE_ACTION = Message("{failure} Try again later or choose another provider.")
NET_FAILURE_REPEATED = Message("{failure} (repeated {count} times)", banner=False)
NET_RETRY_RECOVERED = Message("Recovered after {count} repeated failures.")

# --- Login -------------------------------------------------------------------

BUILTIN_VALUE = Message("default")
NONE_VALUE = Message("none")
LOGIN_ENV_MODEL = Message("The environment asks for {model} as this provider's model.", banner=False)
LOGIN_PROVIDER_NOT_CHANGED = Message("Provider not changed: {error}", banner=False)
LOGIN_NOT_CLIPROXYAPI = Message("{problem}; saved anyway. grok_search and other cpa-only features will not work through it.", banner=False)
LOGIN_REFETCH_FAILED = Message("Fetch failed: {error}. The model list is unchanged.", banner=False)
LOGIN_FAILED = Message("Login failed: {error}")
LOGIN_LISTING_NOT_PROOF = Message("This provider lists models without checking the key: press t to prove it can answer.", banner=False)
LOGIN_NOT_SAVED = Message("Login not saved: {error}")
PROVIDER_ADDED = Message("Provider added: {provider}. Cached {models}.")
LOGIN_NO_CACHED_MODELS = Message("{provider} is not a saved login, so it has no models to edit", banner=False)
LOGIN_CACHED = Message("Kept {models} for {provider}", banner=False)
LOGOUT_FAILED = Message("Logout failed: {error}")
LOGGED_OUT = Message("Logged out of {provider}")
NOT_LOGGED_IN = Message("Not logged in to {provider}")
LOGIN_SCREEN_NEEDS_A_TERMINAL = Message(
    "the login screen needs a terminal on stdin and stdout. To log in without one, use js auth login with flags "
    "(js auth login --help).", banner=False)

# js auth: logging in from the command line, with no screen (`js.auth_cli`).
AUTH_USAGE = Message("js auth COMMAND [...]", banner=False)
AUTH_DESCRIPTION = Message(
    "Log in to model providers, log out, and see what is saved.\n"
    "\n"
    "commands:\n"
    "  login [NAME] [options]   save a login from flags with no screen, or open the login screen\n"
    "  logout NAME              remove a login and its cached models\n"
    "  list [--json]            the saved logins: endpoint, key, models, which has the default\n"
    "  models NAME [options]    a saved login's models: the screen, or login's model flags\n"
    "\n"
    "js --login, js --logout and js --models-edit are login, logout and models under\n"
    "their short names, with the same flags. js auth COMMAND --help says more.", banner=False)
AUTH_EPILOG = Message(
    "examples:\n"
    "  js auth login --base-url http://vader:8099/v1 --api-key sk-your-key --provider openai-completions "
    "--name cpa-openai --default-model opencode-go/deepseek-v4.1-flash-fast --add-model claude-opus-5-5\n"
    "  js auth login --base-url http://vader:8099/v1 --api-key sk-your-key --provider openai-completions "
    "--name cpa-openai --all-models --default-model deepseek-v4.1-1214\n"
    "  js auth login --base-url http://vader:8099/v1 --api-key sk-your-key --provider openai-completions "
    "--name cpa-openai --all-models --non-interactive\n"
    "  js auth list\n"
    "  js auth logout cpa-openai", banner=False)
AUTH_LOGIN_USAGE = Message("{prog} [NAME] [options]", banner=False)
AUTH_LOGIN_DESCRIPTION = Message(
    "Log in to a model provider and save the login.\n"
    "\n"
    "With no flags it opens the login screen, on NAME's page when you name one.\n"
    "With any flag it never opens a screen: it saves what the flags say, asks on the\n"
    "command line for a piece it still needs when it runs on a terminal, and prints\n"
    "what it did. An agent with no terminal gives every piece as a flag; with\n"
    "--non-interactive a person's terminal works the same way.\n"
    "\n"
    "NAME is a saved login to update, or a provider js knows: deepseek, openrouter,\n"
    "ollama and the rest of js --list-providers --json. An endpoint of your own takes\n"
    "--provider with its API shape and --name with what to call it. The shapes:\n"
    "  {shapes}", banner=False)
AUTH_MODELS_DESCRIPTION = Message(
    "A saved login's models.\n"
    "\n"
    "With no flags it opens the login screen on NAME's models. With flags it is\n"
    "js auth login NAME with those flags, for a login that is already saved:\n"
    "--all-models lists the endpoint again and caches every model, --add-model and\n"
    "--remove-model edit the list, --no-fetch leaves the endpoint out of it.", banner=False)
AUTH_LOGIN_EPILOG = Message(
    "what gets saved, where the login screen saves it:\n"
    "  the login, key and all   {logins}\n"
    "  the models it caches     {cache}\n"
    "  the default model        MODEL in {settings}\n"
    "\n"
    "which models are cached:\n"
    "  --all-models       every model the endpoint lists, and each --add-model.\n"
    "  --add-model alone  only the models named, listed or not.\n"
    "  neither            a new login caches every model listed; a saved one keeps\n"
    "                     its list. A terminal asks.\n"
    "  --no-fetch         the endpoint is not contacted; the saved list stays, with\n"
    "                     --add-model and --remove-model applied.\n"
    "  A model the endpoint does not list is cached anyway, and the output says so.\n"
    "\n"
    "the default model:\n"
    "  --default-model sets it. A bare id means NAME/ID. An id led by a provider js\n"
    "  knows, like opencode-go/..., is used as written, so the default can be\n"
    "  another provider's model.\n"
    "  --non-interactive with no --default-model picks one and says which: the\n"
    "  current default when it is a model of this login, else the provider's own\n"
    "  default model, else the first cached chat model, one whose id names no image,\n"
    "  video, audio, speech or embedding kind.\n"
    "  Otherwise the default model stays as it is; a terminal asks.\n"
    "\n"
    "when the endpoint does not answer:\n"
    "  The login is saved anyway and the command exits 1. With --strict nothing is\n"
    "  saved. A failed --test works the same way.\n"
    "\n"
    "exit status:\n"
    "  0  saved, and everything asked for happened\n"
    "  1  something asked for failed; the output says what was saved\n"
    "  2  the command line cannot run as written: a bad flag, or a missing piece\n"
    "     where js cannot ask for it\n"
    "\n"
    "examples:\n"
    "  An OpenAI-compatible endpoint, one model cached, another provider's model as\n"
    "  the default:\n"
    "    js auth login --base-url http://vader:8099/v1 --api-key sk-your-key --provider openai-completions "
    "--name cpa-openai --default-model opencode-go/deepseek-v4.1-flash-fast --add-model claude-opus-5-5\n"
    "\n"
    "  Every model it lists, one of them the default:\n"
    "    js auth login --base-url http://vader:8099/v1 --api-key sk-your-key --provider openai-completions "
    "--name cpa-openai --all-models --default-model deepseek-v4.1-1214\n"
    "\n"
    "  Every model it lists, and js picks the default:\n"
    "    js auth login --base-url http://vader:8099/v1 --api-key sk-your-key --provider openai-completions "
    "--name cpa-openai --all-models --non-interactive\n"
    "\n"
    "  The key from the environment, so it stays out of shell history, proven with\n"
    "  one request:\n"
    "    js auth login deepseek --api-key-env DEEPSEEK_API_KEY --non-interactive --test\n"
    "\n"
    "  For an agent, one JSON object out and never a prompt:\n"
    "    js auth login --provider ollama --base-url http://box:11434/v1 --all-models --json\n"
    "\n"
    "  One more model for a saved login, without contacting it:\n"
    "    js auth login cpa-openai --no-fetch --add-model gpt-6.2-sol", banner=False)
AUTH_GROUP_WHERE = Message("what to log in to", banner=False)
AUTH_GROUP_KEY = Message("the key", banner=False)
AUTH_GROUP_MODELS = Message("models", banner=False)
AUTH_GROUP_RUN = Message("how it runs", banner=False)
AUTH_OPT_TARGET = Message("A saved login to update, or a provider js knows. Alone, with no flags, it opens "
                          "the login screen on it.", banner=False)
AUTH_OPT_PROVIDER = Message("A provider js knows, such as deepseek or openrouter, or the API shape of an "
                            "endpoint of your own: {shapes}.", banner=False)
AUTH_OPT_NAME = Message("What to call the login: the provider part of NAME/model. Default: the provider's id.",
                        banner=False)
AUTH_OPT_BASE_URL = Message("The endpoint, such as http://vader:8099/v1. Needed for an API shape, and for a "
                            "provider that runs on your own machines.", banner=False)
AUTH_OPT_HEADER = Message("A header sent with every request. Repeat it for more; NAME= removes a saved one.",
                          banner=False)
AUTH_OPT_API_KEY = Message("The API key; - reads it from stdin. A key typed here lands in shell history, "
                           "one from --api-key-env does not.", banner=False)
AUTH_OPT_API_KEY_ENV = Message("Read the key from environment variable VAR; the .env js loads can set it.",
                               banner=False)
AUTH_OPT_ALL_MODELS = Message("Cache every model the endpoint lists.", banner=False)
AUTH_OPT_ADD_MODEL = Message("Cache this model too, listed or not. Repeatable. Without --all-models only the "
                             "named models are cached.", banner=False)
AUTH_OPT_REMOVE_MODEL = Message("Drop this model from the cache. Repeatable.", banner=False)
AUTH_OPT_DEFAULT_MODEL = Message("Make ID js's default model, MODEL in the home's settings.json. A bare id "
                                 "means NAME/ID.", banner=False)
AUTH_OPT_NO_FETCH = Message("Save without contacting the endpoint.", banner=False)
AUTH_OPT_NON_INTERACTIVE = Message("Never ask: a missing piece is an error naming its flag. With no "
                                   "--default-model, pick a default model and say which.", banner=False)
AUTH_OPT_TEST = Message("Send one tiny request, 1+1=, to prove the key can generate: to the default model when "
                        "it is on this login, else to the first cached chat model.", banner=False)
AUTH_OPT_STRICT = Message("Save nothing when the endpoint cannot list its models or --test fails.", banner=False)
AUTH_OPT_JSON = Message("Print one JSON object saying what was done, for agents. Never asks.", banner=False)
AUTH_OPT_LOGOUT_NAME = Message("The saved login to remove.", banner=False)
AUTH_OPT_LIST_JSON = Message("Print the logins as one JSON array, for agents.", banner=False)
AUTH_LOGOUT_DESCRIPTION = Message(
    "Remove the saved login NAME and its cached models. The keys in the .env stay.\n"
    "\n"
    "  the login        {logins}\n"
    "  its models       {cache}", banner=False)
AUTH_LIST_DESCRIPTION = Message(
    "Every saved login: its provider or API shape, base URL, the ends of its key,\n"
    "how many models are cached, and which login the default model is on. --json\n"
    "shows keys as PARANOID_MODE does.\n"
    "The logins are in {logins}.", banner=False)
AUTH_ASK_PROVIDER = Message("Provider id, or an API shape: {shapes}", banner=False)
AUTH_ASK_NAME = Message("Name for this login", banner=False)
AUTH_ASK_SHAPE = Message("API shape of {name}: {shapes}", banner=False)
AUTH_ASK_MODELS = Message("Models to cache for {name}: {choices}, or type ids separated by commas", banner=False)
AUTH_ASK_MODELS_ALL = Message("Enter caches all {count}", banner=False)
AUTH_ASK_MODELS_KEEP = Message("Enter keeps the {models}, all caches all {count}", banner=False)
AUTH_ASK_DEFAULT = Message("Default model: Enter keeps {current}, auto takes {pick}, or type a model id",
                           banner=False)
AUTH_MISSING = Message("{flag} is needed: {why}")
AUTH_WHY_PROVIDER = Message("which provider or API shape to log in to.", banner=False)
AUTH_WHY_MODELS_NAME = Message("which saved login's models.", banner=False)
AUTH_WHY_NEW_NAME = Message("{name} is not a saved login or a provider js knows, so name its API shape.",
                            banner=False)
AUTH_WHY_URL = Message("{provider} has no endpoint of its own.", banner=False)
AUTH_WHY_URL_LOCAL = Message("{provider} runs on your own machines; its usual address is {url}.", banner=False)
AUTH_WHY_KEY = Message("{provider} takes an API key.{hint}", banner=False)
AUTH_ENV_KEY_HINT = Message(" {name} is set; --api-key-env {name} uses it.", banner=False)
AUTH_UNKNOWN_PROVIDER = Message("--provider {provider}: not a provider js knows. Name one from js "
                                "--list-providers --json, or an API shape: {shapes}.")
AUTH_TOO_MANY_NAMES = Message("NAME, --name and --provider are all given; NAME stands for one of the other two.")
AUTH_BAD_NAME = Message("'{name}' cannot name a login: use letters, digits, '.', '_' and '-'.")
AUTH_BAD_HEADER = Message("--header {header}: write it NAME=VALUE; NAME= with no value removes a saved header.")
AUTH_BAD_URL = Message("{url} is not an http:// or https:// URL.")
AUTH_KEY_ENV_UNSET = Message("--api-key-env {name}: {name} is not set in the environment or in {dotenv}.")
AUTH_KEY_STDIN_EMPTY = Message("--api-key -: nothing came on stdin.")
AUTH_CONFLICT = Message("{first} and {second} do not go together.")
AUTH_NOT_SAVED_YET = Message("Not logged in to {name}; js auth login {name} with its flags logs in first.")
AUTH_TEST_NEEDS_MODEL = Message("--test needs a model to ask, and {name} has none cached: add --add-model ID "
                                "or --default-model ID.")
AUTH_CANCELLED = Message("Login cancelled. Nothing saved.")
AUTH_NO_SCREEN = Message("The login screen needs a terminal. With no terminal, log in with flags: "
                         "js auth login --help shows them.")
AUTH_FETCHING = Message("Listing the models at {url}.")
AUTH_FETCHED = Message("It lists {models}.")
AUTH_FETCH_FAILED = Message("Could not list the models at {url}: {error}")
AUTH_FETCH_LATER = Message("Saved without the endpoint's model list; js auth login {name} --all-models lists it "
                           "once {url} answers.")
AUTH_LISTING_NOT_PROOF = Message("{name}'s model list does not prove the key can generate; --test sends one "
                                 "tiny request.")
AUTH_NOT_LISTED = Message("{url} does not list {models}; cached anyway.")
AUTH_ALSO_SERVED = Message("{name} also serves {model}; --default-model {name}/{model} runs it through {name}.")
AUTH_SAVED = Message("Saved login {name} to {path}: {shape} at {url}, key {key}.")
AUTH_HEADERS = Message("Headers sent with every request: {headers}.")
AUTH_CACHED = Message("Cached {models} for {name}: {listed}.")
AUTH_CACHE_KEPT = Message("Kept the {models} of {name}: {listed}.")
AUTH_CACHED_NONE = Message("No models cached for {name}. --all-models or --add-model ID caches some.")
AUTH_AND_MORE = Message("{models} and {count} more", banner=False)
AUTH_DEFAULT_SET = Message("Default model is now {model}, was {previous}. Saved in {path}.")
AUTH_DEFAULT_PICKED = Message("Default model is now {model}, picked as {why}; was {previous}. Saved in {path}.")
AUTH_PICK_CURRENT = Message("the current default, a model of this login", banner=False)
AUTH_PICK_PROVIDER = Message("{provider}'s own default model", banner=False)
AUTH_PICK_FIRST_CHAT = Message("the first chat model cached for {name}", banner=False)
AUTH_PICK_FIRST = Message("the first model cached for {name}", banner=False)
AUTH_DEFAULT_SAME = Message("Default model stays {model}.")
AUTH_DEFAULT_KEPT = Message("Default model stays {model}, picked as {why}.")
AUTH_DEFAULT_NONE = Message("No default model picked: {name} has no models cached.")
AUTH_DEFAULT_NOT_SET = Message("Could not set the default model to {model}: {error}")
AUTH_DEFAULT_OVERRIDDEN = Message("Here MODEL is still {model}: a project setting, a jsrc or JS_MODEL sets it "
                                  "over the home settings.")
AUTH_STRICT_NOT_SAVED = Message("--strict: nothing saved.")
AUTH_TRY = Message("Try it: {command}")
AUTH_LOGGED_OUT = Message("Logged out of {name}: its login is gone from {path}, and its {models}.")
AUTH_LOGOUT_DEFAULT_LEFT = Message("The default model, {model}, was on that login. Pick another with js auth "
                                   "login NAME --default-model ID, or set MODEL in {path}.")
AUTH_LIST_EMPTY = Message("No saved logins. js auth login --help shows how to add one.")
AUTH_LIST_HEAD_NAME = Message("NAME", banner=False)
AUTH_LIST_HEAD_SHAPE = Message("PROVIDER", banner=False)
AUTH_LIST_HEAD_URL = Message("BASE URL", banner=False)
AUTH_LIST_HEAD_KEY = Message("KEY", banner=False)
AUTH_LIST_HEAD_MODELS = Message("MODELS", banner=False)
AUTH_LIST_DEFAULT_MARK = Message(" *", banner=False)
AUTH_LIST_DEFAULT = Message("Default model: {model}. The * marks its login.")
AUTH_LIST_DEFAULT_ELSEWHERE = Message("Default model: {model}, on no saved login.")

LOGIN_ASK_BASE_URL = Message("Base URL")
LOGIN_ASK_KEY = Message("Enter API key")
LOGIN_ASK_KEY_OPTIONAL = Message("Enter API key. Enter for none")
LOGIN_TEST_USER = Message("[user] {prompt}")
LOGIN_TEST_FAILED = Message("Test call to {model} failed: {error}")
LOGIN_TEST_ANSWER = Message("[assistant] {answer}")
LOGIN_PLACEHOLDER_KEY = Message("No key given. Storing placeholder '{key}'; local endpoints ignore it.")
# js --login's screen: Providers, Keys, Roles and Settings.
LOGIN_SCREEN_TITLE = Message("login", banner=False)
LOGIN_TAB_PROVIDERS = Message("Providers", banner=False)
LOGIN_TAB_KEYS = Message("Keys", banner=False)
LOGIN_TAB_ROLES = Message("Roles", banner=False)
LOGIN_TAB_SETTINGS = Message("Settings", banner=False)
LOGIN_FAULT = Message("Something went wrong here: {error}", banner=False)
LOGIN_WORKING = Message("working…", banner=False)
LOGIN_HINT_TABS = Message("⇥ next tab · esc quit", banner=False)
LOGIN_HINT_CONFIRM = Message("y yes · n no", banner=False)
LOGIN_HINT_PROMPT = Message("⏎ save · esc cancel · ^U clear", banner=False)
LOGIN_HINT_PICK = Message("type to filter · ↑↓ move · ⏎ choose · esc back", banner=False)
LOGIN_PICK_NOTHING = Message("Nothing matches what you typed.", banner=False)
LOGIN_EXAMPLE = Message("e.g. {example}", banner=False)

# Providers
LOGIN_FRAME_PROVIDERS = Message("providers", banner=False)
LOGIN_HINT_PROVIDERS = Message("⏎ open · a add · t test · m models · u update · r rename · d remove", banner=False)
LOGIN_HINT_PROVIDERS_ADD = Message("⏎ choose · a add provider · c custom endpoint", banner=False)
LOGIN_NO_PROVIDERS = Message("No saved providers yet: add one below.", banner=False)
LOGIN_ADD_PROVIDER = Message("+ Add provider…", banner=False)
LOGIN_ADD_PROVIDER_HELP = Message(
    "Log in to any provider js knows: Anthropic, OpenAI, OpenRouter, DeepSeek, a local llama.cpp or Ollama and "
    "dozens more. Type a few letters to find it; js fills in its usual address and asks for the key.", banner=False)
LOGIN_ADD_ENDPOINT = Message("+ Custom endpoint…", banner=False)
LOGIN_ADD_ENDPOINT_HELP = Message(
    "A server js has no entry for, under a name you choose: a vLLM or llama-server on your network, a proxy such as "
    "CLIProxyAPI, or a gateway. You pick the API it speaks, give its address and key, and pick its models.",
    banner=False)
LOGIN_FACT_SHAPE = Message("speaks {shape}", banner=False)
LOGIN_FACT_KEY = Message("key {key}", banner=False)
LOGIN_FACT_HEADERS = Message("headers: {headers}", banner=False)
LOGIN_FACT_DEFAULTS = Message("server defaults: {defaults}", banner=False)
LOGIN_NO_MODELS_CACHED = Message("No models kept yet: press m to fetch its model list.", banner=False)
LOGIN_NEEDS_KEY = Message("No API key saved, and this provider needs one: press u to add it.", banner=False)
LOGIN_MAIN_MODEL_HERE = Message("Your main model, {model}, runs here.", banner=False)
LOGIN_CONFIRM_REMOVE = Message("Remove {provider} and its {models}?", banner=False)
LOGIN_FRAME_RENAME = Message("rename {provider}", banner=False)
LOGIN_RENAME_HELP = Message(
    "The new name of this login: letters, digits, '.', '_' and '-'. Models are then written new-name/model, so update "
    "MODEL or a role that names the old one.", banner=False)
LOGIN_RENAMED = Message("Renamed {old} to {new}", banner=False)
LOGIN_PROVIDER_UPDATED = Message("{provider} saved", banner=False)
LOGIN_NOTHING_CHANGED = Message("Nothing changed", banner=False)

# A saved login's details
LOGIN_HINT_DETAIL = Message("⏎ choose · u update · m models · D defaults · t test · r rename · d remove · esc back",
                            banner=False)
LOGIN_LABEL_URL = Message("address", banner=False)
LOGIN_LABEL_KEY = Message("key", banner=False)
LOGIN_LABEL_SHAPE = Message("speaks", banner=False)
LOGIN_LABEL_MODELS = Message("models", banner=False)
LOGIN_LABEL_HEADERS = Message("headers", banner=False)
LOGIN_LABEL_DEFAULTS = Message("defaults", banner=False)
LOGIN_ACTION_UPDATE = Message("Update connection", banner=False)
LOGIN_ACTION_UPDATE_HELP = Message(
    "Change {provider}'s address, API key or headers. Save keeps its models as they are; Save and fetch models lists "
    "them again from the server so you can pick new ones.", banner=False)
LOGIN_ACTION_MODELS = Message("Models", banner=False)
LOGIN_ACTION_MODELS_HELP = Message(
    "Choose which of {provider}'s models js keeps: they are the ones /model, the Roles tab and --list-models offer. "
    "Re-fetch to see what the server serves now, add an id it does not list, or give a model its own defaults.",
    banner=False)
LOGIN_ACTION_DEFAULTS = Message("Defaults", banner=False)
LOGIN_ACTION_DEFAULTS_HELP = Message(
    "Settings every run on {provider} takes, such as its context size, effort or temperature. They beat your settings "
    "files but not an environment variable, a flag or a /set.", banner=False)
LOGIN_ACTION_TEST = Message("Test", banner=False)
LOGIN_ACTION_TEST_HELP = Message(
    "Send 1+1= to one of {provider}'s models and show the answer as it arrives: proof the address, key and model work "
    "together.", banner=False)
LOGIN_ACTION_RENAME = Message("Rename", banner=False)
LOGIN_ACTION_RENAME_HELP = Message("Give {provider} another name; its key, models and defaults go with it.",
                                   banner=False)
LOGIN_ACTION_REMOVE = Message("Remove", banner=False)
LOGIN_ACTION_REMOVE_HELP = Message(
    "Log out of {provider}: its saved login and its kept models are deleted. js asks first.", banner=False)
LOGIN_FRAME_DEFAULTS = Message("defaults for {provider}", banner=False)
LOGIN_DEFAULTS_SERVER_HELP = Message(
    "Applies to every model on {provider}; a model's own default beats it. Empty falls back to your settings.",
    banner=False)
LOGIN_FRAME_MODEL_DEFAULTS = Message("defaults for {model}", banner=False)
LOGIN_DEFAULTS_MODEL_HELP = Message(
    "Applies only when {model} runs on {provider}, over the server's defaults. Empty falls back to them.",
    banner=False)
LOGIN_DEFAULTS_MODEL_PENDING_HELP = Message(
    "Applies only when {model} runs on {provider}; saved with the login. Empty falls back to the server's defaults.",
    banner=False)
LOGIN_DEFAULT_IS = Message("set here: {value}", banner=False)
LOGIN_DEFAULT_SAVED = Message("{setting}: {value}", banner=False)
LOGIN_VALUE_FALLS_BACK = Message("not set here", banner=False)
LOGIN_HINT_DEFAULTS = Message("⏎ change · ←→ cycle · r clear · esc back", banner=False)

# Adding a provider
LOGIN_FRAME_ADD = Message("add a provider", banner=False)
LOGIN_PICK_PROVIDER_PLACEHOLDER = Message("type a provider, e.g. openrouter", banner=False)
LOGIN_PICK_SECTION_SAVED = Message("Saved logins", banner=False)
LOGIN_PICK_SECTION_ENV = Message("Set up in your environment", banner=False)
LOGIN_PICK_SECTION_REGISTRY = Message("Providers js knows", banner=False)
LOGIN_PICK_SAVED_HELP = Message("{provider} is saved already: this logs in to it again, at {url}.", banner=False)
LOGIN_PICK_ENV_HELP = Message(
    "{provider}: its key or address is set in your environment, and js can offer to save it. Usual address: {url}.",
    banner=False)
LOGIN_PICK_REGISTRY_HELP = Message("{provider}. Usual address: {url}.", banner=False)
LOGIN_NO_DEFAULT_URL = Message("none, you give it", banner=False)
LOGIN_FRAME_NEW = Message("log in to {provider}", banner=False)
LOGIN_FRAME_CUSTOM = Message("custom endpoint", banner=False)
LOGIN_FRAME_UPDATE = Message("update {provider}", banner=False)
LOGIN_FIELD_NAME = Message("Name", banner=False)
LOGIN_FIELD_NAME_HELP = Message(
    "What js calls this login: models on it are written name/model, e.g. box/qwen3-32b. Letters, digits, '.', '_' "
    "and '-'.", banner=False)
LOGIN_FIELD_SHAPE = Message("API", banner=False)
LOGIN_FIELD_SHAPE_HELP = Message(
    "The protocol the server speaks. Most local servers and gateways speak OpenAI chat completions; pick Anthropic for "
    "a Claude-style /v1/messages server, and cliproxyapi for a CLIProxyAPI proxy. ←→ or space to change.",
    banner=False)
LOGIN_FIELD_URL = Message("Address", banner=False)
LOGIN_FIELD_URL_HELP = Message("The server's base URL, usually ending in /v1, e.g. http://box:8000/v1.", banner=False)
LOGIN_FIELD_URL_FROM_ENV = Message("Filled in from {names} in your environment.", banner=False)
LOGIN_FIELD_URL_DEFAULT = Message("Empty uses its usual address, {url}.", banner=False)
LOGIN_FIELD_URL_LOCAL = Message("It runs on your own box or network, so give the address it really listens on.",
                                banner=False)
LOGIN_FIELD_URL_NONE = Message("its usual address", banner=False)
LOGIN_FIELD_URL_NEEDED = Message("e.g. http://box:8000/v1", banner=False)
LOGIN_FIELD_KEY = Message("API key", banner=False)
LOGIN_FIELD_KEY_HELP = Message("The key the server wants, pasted as it is.", banner=False)
LOGIN_FIELD_KEY_SAVED = Message("It holds the saved key; ^U clears it to type another.", banner=False)
LOGIN_FIELD_KEY_OPTIONAL = Message("This server can run without one: leave it empty and js saves a placeholder.",
                                   banner=False)
LOGIN_FIELD_KEY_HIDDEN = Message("PARANOID_MODE is on, so it shows as dots.", banner=False)
LOGIN_FIELD_KEY_NONE = Message("none needed", banner=False)
LOGIN_FIELD_KEY_FROM_ENV = Message("the key in ${name}", banner=False)
LOGIN_FIELD_ENV_KEY = Message("use ${name} from the environment: {key}", banner=False)
LOGIN_FIELD_ENV_KEY_TITLE = Message("Key from the environment", banner=False)
LOGIN_FIELD_ENV_KEY_HELP = Message(
    "${name} is set where js started. Space saves that key with the login instead of the one typed above; js never "
    "takes it unasked.", banner=False)
LOGIN_FIELD_HEADERS = Message("Headers", banner=False)
LOGIN_FIELD_HEADERS_HELP = Message(
    "Extra HTTP headers every request to it carries, as Name=value pairs split by commas, e.g. X-Pool=fofa, "
    "X-Team=me. Most servers need none.", banner=False)
LOGIN_FIELD_HEADERS_NONE = Message("none", banner=False)
LOGIN_BUTTON_FETCH = Message("Fetch models", banner=False)
LOGIN_BUTTON_FETCH_HELP = Message(
    "Ask the server for its models, then pick the ones to keep and save the login.", banner=False)
LOGIN_BUTTON_SAVE_ONLY = Message("Save without models", banner=False)
LOGIN_BUTTON_SAVE_ONLY_HELP = Message(
    "Save the login now without asking the server, e.g. while it is down. Fetch its models later from Models.",
    banner=False)
LOGIN_BUTTON_SAVE = Message("Save", banner=False)
LOGIN_BUTTON_SAVE_HELP = Message("Save the address, key and headers; its models stay as they are.", banner=False)
LOGIN_BUTTON_SAVE_FETCH = Message("Save and fetch models", banner=False)
LOGIN_BUTTON_SAVE_FETCH_HELP = Message("Save, then list the server's models again to pick from.", banner=False)
LOGIN_HINT_FORM = Message("↑↓ field · ⏎ next · ^U clear · esc back", banner=False)
LOGIN_HINT_FORM_CHOICE = Message("←→/space change · ↑↓ field · esc back", banner=False)
LOGIN_HINT_FORM_BUTTON = Message("⏎ press · ←→ button · ↑↓ field · esc back", banner=False)
LOGIN_NEEDS_NAME = Message("give it a name", banner=False)
LOGIN_BAD_NAME = Message("letters, digits, '.', '_' and '-' only", banner=False)
LOGIN_NAME_TAKEN = Message("{provider} is saved already: open it to update it", banner=False)
LOGIN_BAD_URL = Message("an address starts with http:// or https://", banner=False)
LOGIN_NO_KEY_GIVEN = Message("this provider needs a key", banner=False)
LOGIN_BAD_HEADER = Message("{piece} is not Name=value", banner=False)
LOGIN_SAVED_WITHOUT_MODELS = Message("{provider} saved without models: fetch them from Models", banner=False)

# Fetching models
LOGIN_FRAME_FETCH = Message("models of {provider}", banner=False)
LOGIN_FETCHING_FROM = Message("Asking {url} for its models", banner=False)
LOGIN_FETCH_HELP = Message("A server that is slow to wake can take a while; esc gives up.", banner=False)
LOGIN_FETCH_FAILED = Message("{url} did not list its models", banner=False)
LOGIN_FETCH_FAILED_TITLE = Message("fetch failed", banner=False)
LOGIN_FETCH_FAILED_HELP = Message(
    "Check the address and key, or that the server is up. r tries again, e goes back to edit the connection, and s "
    "saves the login without models, to fetch them later.", banner=False)
LOGIN_HINT_FETCHING = Message("esc give up", banner=False)
LOGIN_HINT_FETCH_FAILED = Message("r try again · e edit · s save without models · esc back", banner=False)

# Which models to keep
LOGIN_FRAME_MODELS = Message("models of {provider}", banner=False)
LOGIN_MODELS_KEPT = Message("{kept} of {total} kept", banner=False)
LOGIN_MODELS_NEW = Message("{count} new", banner=False)
LOGIN_FILTERED_BY = Message("filter: {query}", banner=False)
LOGIN_FILTER_MODELS = Message("filter models", banner=False)
LOGIN_REFETCHING = Message("fetching…", banner=False)
LOGIN_REFETCHED = Message("The server lists {models}, {new} new", banner=False)
LOGIN_TAG_NEW = Message("new", banner=False)
LOGIN_TAG_GONE = Message("not listed", banner=False)
LOGIN_TAG_ADDED = Message("added", banner=False)
LOGIN_ADD_MODEL_ID = Message("+ Add a model id…", banner=False)
LOGIN_ADD_MODEL_ID_HELP = Message(
    "A model the server serves but does not list, e.g. a model loaded after it started. Several ids can be split by "
    "commas.", banner=False)
LOGIN_FRAME_ADD_MODEL = Message("add a model to {provider}", banner=False)
LOGIN_FIELD_MODEL_ID = Message("Model id", banner=False)
LOGIN_MODEL_IS_NEW = Message("New since the models were last kept.", banner=False)
LOGIN_MODEL_IS_GONE = Message("Kept before, but the server no longer lists it.", banner=False)
LOGIN_MODEL_DIALECT = Message("models.dev says this model speaks {dialect} on this gateway.", banner=False)
LOGIN_MODEL_DEFAULTS = Message("its own defaults: {defaults} (e to edit)", banner=False)
LOGIN_HINT_MODELS = Message("⏎ save · space keep · a all/none · / filter · e defaults · t test · + add id · "
                            "r re-fetch · esc back", banner=False)
LOGIN_CONFIRM_DROP_MODELS = Message("Leave without saving the models you picked?", banner=False)
LOGIN_HINT_MODELS_FILTER = Message("type to filter · space keep · ⏎ done · esc clear", banner=False)

# Test
LOGIN_FRAME_TEST = Message("test {provider}", banner=False)
LOGIN_FRAME_TEST_MODEL = Message("model to test on {provider}", banner=False)
LOGIN_TEST_MODEL = Message("model", banner=False)
LOGIN_TEST_YOU = Message("you", banner=False)
LOGIN_TEST_REPLY = Message("reply", banner=False)
LOGIN_TEST_WAITING = Message("waiting for the answer… {seconds}s", banner=False)
LOGIN_TEST_ANSWERED = Message("answered in {seconds}s: the address, key and model work", banner=False)
LOGIN_TEST_FAILED_SHORT = Message("failed after {seconds}s", banner=False)
LOGIN_TEST_HELP = Message(
    "One short request, as a turn sends it: your extra headers and the scrub header go with it. It costs a few tokens.",
    banner=False)
LOGIN_TEST_NEEDS_MODEL = Message("{provider} has no models kept to test with: fetch them from Models first",
                                 banner=False)
LOGIN_HINT_TEST = Message("⏎ send again · m other model · esc back", banner=False)

# What the catalog says of a model
LOGIN_FACT_CONTEXT = Message("{tokens} context", banner=False)
LOGIN_FACT_OUTPUT = Message("{tokens} output", banner=False)
LOGIN_FACT_PRICE = Message("${input} in / ${output} out per million tokens", banner=False)
LOGIN_FACT_IMAGES = Message("reads images", banner=False)
LOGIN_FACT_UNKNOWN = Message("The model catalog knows nothing of this model.", banner=False)
LOGIN_FACT_ROLES = Message("holds: {roles}", banner=False)
LOGIN_FACT_NO_ROLES = Message("no role uses it yet", banner=False)

# Keys
LOGIN_FRAME_KEYS = Message("keys", banner=False)
LOGIN_HINT_KEYS = Message("⏎ edit · a add · d clear", banner=False)
LOGIN_KEY_IN_FILE = Message(".env", banner=False)
LOGIN_KEY_IN_ENVIRONMENT = Message("environment", banner=False)
LOGIN_KEY_MISSING = Message("missing", banner=False)
LOGIN_ADD_KEY = Message("+ Add key…", banner=False)
LOGIN_ADD_KEY_HELP = Message(
    "Any other variable js and the programs its tools run should have, such as a key a skill or an MCP server reads. "
    "It is saved in the .env, which js reads as it starts.", banner=False)
LOGIN_FRAME_ADD_KEY = Message("add a key", banner=False)
LOGIN_FIELD_KEY_NAME = Message("Name", banner=False)
LOGIN_FRAME_KEY = Message("{name}", banner=False)
LOGIN_KEY_PASTE = Message("paste the key", banner=False)
LOGIN_KEY_VALUE_HELP = Message("The value saved for this name in the .env.", banner=False)
LOGIN_KEY_USED_BY = Message("Used by {use}.", banner=False)
LOGIN_KEY_EXTRA_HELP = Message("A key of your own in the .env: js puts it in its environment as it starts.",
                               banner=False)
LOGIN_KEY_WHERE_FILE = Message("Saved in {path}.", banner=False)
LOGIN_KEY_WHERE_ENV = Message(
    "Set in the environment js started from, which wins over the .env.", banner=False)
LOGIN_KEY_WHERE_MISSING = Message("Not set anywhere: ⏎ to add it.", banner=False)
LOGIN_KEY_SHADOWED = Message("The .env has another value for it, which js does not use while the environment sets one.",
                             banner=False)
LOGIN_KEY_RESTART = Message("js reads keys as it starts: restart a running js to use a change.", banner=False)
LOGIN_BAD_KEY_NAME = Message("{name}: a name is letters, digits and _, and does not start with a digit", banner=False)
LOGIN_CONFIRM_CLEAR_KEY = Message("Clear {name} from the .env?", banner=False)
LOGIN_KEY_SAVED = Message("{name} saved to the .env", banner=False)
LOGIN_KEY_CLEARED = Message("{name} cleared from the .env", banner=False)
LOGIN_KEY_NOT_IN_FILE = Message("{name} is not in the .env; it comes from the environment", banner=False)
LOGIN_KEY_UNCHANGED = Message("{name} unchanged", banner=False)

# Roles
LOGIN_FRAME_ROLES = Message("roles", banner=False)
LOGIN_HINT_ROLES = Message("⏎ assign · e effort · n new role · d clear", banner=False)
LOGIN_ROLES_COL_ROLE = Message("ROLE", banner=False)
LOGIN_ROLES_COL_MODEL = Message("MODEL · EFFORT", banner=False)
LOGIN_ROLES_COL_USE = Message("FOR", banner=False)
LOGIN_ROLE_AUTO = Message("auto → {model}", banner=False)
LOGIN_ROLE_UNSET = Message("—", banner=False)
LOGIN_ROLE_CUSTOM = Message("a role of your own", banner=False)
LOGIN_NEW_ROLE = Message("+ New role…", banner=False)
LOGIN_NEW_ROLE_HELP = Message(
    "A role of your own, named in lowercase letters, digits and '-', such as review. Give it a model and an effort; "
    "code and skills that ask for it by name get them.", banner=False)
LOGIN_FRAME_NEW_ROLE = Message("new role", banner=False)
LOGIN_FIELD_ROLE_NAME = Message("Role name", banner=False)
LOGIN_ROLE_DEFAULT_HELP = Message(
    "js's main model and how hard it thinks: the MODEL and EFFORT settings, what a chat runs on when you pass no -m.",
    banner=False)
LOGIN_ROLE_ABOUT_SMOL = Message(
    "Small, cheap jobs beside your chat. Naming untitled chats (Name Chats Automatically) is the job that uses it "
    "today; a fast, inexpensive model fits.", banner=False)
LOGIN_ROLE_ABOUT_VISION = Message(
    "Looks at pictures when the main model cannot see them. Pick a model that reads images.", banner=False)
LOGIN_ROLE_ABOUT_FAST = Message(
    "Quick answers where speed matters more than depth. smol and task-fast fall back to it.", banner=False)
LOGIN_ROLE_ABOUT_SLOW = Message(
    "The hardest thinking, when time and cost are no object. task-high falls back to it.", banner=False)
LOGIN_ROLE_ABOUT_TASK_FAST = Message("Subagent work that wants speed more than depth.", banner=False)
LOGIN_ROLE_ABOUT_TASK_MEDIUM = Message("Everyday subagent work.", banner=False)
LOGIN_ROLE_ABOUT_TASK_HIGH = Message("Subagent work that needs the best model you have.", banner=False)
LOGIN_ROLE_ABOUT_VISUAL_DESIGN = Message(
    "UI, layout, CSS and image-aware design work. It falls back to vision, so it can see screenshots.",
    banner=False)
LOGIN_ROLE_CUSTOM_HELP = Message("{role} is a role of your own; d removes it.", banner=False)
LOGIN_ROLE_FALLS_BACK = Message("With no model of its own it runs on: {chain}", banner=False)
LOGIN_ROLE_NOT_WIRED = Message("Nothing in js asks for this role yet: setting it is ready for when something does.",
                               banner=False)
LOGIN_ROLE_DEFAULT_FROM = Message("{setting} here comes from {path}, which beats your home settings file.",
                                  banner=False)
LOGIN_ROLE_NEEDS_MODEL = Message("{role} has no model of its own: ⏎ to give it one", banner=False)
LOGIN_ROLE_EXISTS = Message("{role} is a role already", banner=False)
LOGIN_BAD_ROLE_NAME = Message("{name}: a role name is lowercase letters, digits and -", banner=False)
LOGIN_FRAME_PICK = Message("model for {role}", banner=False)
LOGIN_FRAME_PICK_SETTING = Message("{setting}", banner=False)
LOGIN_PICK_MODEL_PLACEHOLDER = Message("type to search, or a model id", banner=False)
LOGIN_PICK_PROVIDER_PILLS = Message("from", banner=False)
LOGIN_PICK_ALL = Message("all", banner=False)
LOGIN_MODELS_OF = Message("models kept for {provider}", banner=False)
LOGIN_PICK_TYPED = Message("use {model} as typed", banner=False)
LOGIN_PICK_TYPED_HELP = Message(
    "No saved login lists {model}. Use it as written: provider/model, or a model name the main provider serves.",
    banner=False)
LOGIN_PICK_TYPED_WORD = Message("{word} is not one of the known values; it is used as typed.", banner=False)
LOGIN_PICK_NO_MODELS = Message("No kept model matches. Type a model id to use it as typed.", banner=False)
LOGIN_PICK_OPEN = Message("Known values; type any other to use it", banner=False)
LOGIN_HINT_MODEL_PICK = Message("type to search · ⇥ provider · ↑↓ move · ⏎ choose · esc back", banner=False)
LOGIN_HINT_MODEL_PICK_LOCKED = Message("type to search · ↑↓ move · ⏎ choose · esc back", banner=False)
LOGIN_FRAME_EFFORT = Message("effort for {role}", banner=False)
LOGIN_HINT_EFFORT = Message("↑↓ effort · ⏎ save · esc back", banner=False)
LOGIN_EFFORT_AUTO = Message("auto", banner=False)
LOGIN_EFFORT_STOCK = Message("stock", banner=False)
LOGIN_EFFORT_STOCK_HELP = Message(
    "No effort of your own: js's stock EFFORT applies, {effort}.", banner=False)
LOGIN_EFFORT_NONE = Message("none", banner=False)
LOGIN_EFFORT_MEANS_INHERIT = Message(
    "No effort of its own: requests carry none, and the model thinks as hard as its provider decides.", banner=False)
LOGIN_EFFORT_MEANS_OFF = Message("No thinking: the fastest and cheapest answers.", banner=False)
LOGIN_EFFORT_MEANS_MINIMAL = Message("The least thinking that still thinks.", banner=False)
LOGIN_EFFORT_MEANS_LOW = Message("A little thinking: quick answers to plain questions.", banner=False)
LOGIN_EFFORT_MEANS_MEDIUM = Message("The everyday balance of speed, cost and care.", banner=False)
LOGIN_EFFORT_MEANS_HIGH = Message("More careful: slower and pricier, better at hard problems.", banner=False)
LOGIN_EFFORT_MEANS_XHIGH = Message("Very careful: for the hardest work, when time and cost matter less.",
                                   banner=False)
LOGIN_EFFORT_MEANS_MAX = Message("As hard as the model can think. The slowest and most expensive.", banner=False)
LOGIN_EFFORT_TAKES = Message("This model takes: {efforts}", banner=False)
LOGIN_EFFORT_CUSTOM = Message("Set now to {effort}, a word of your own.", banner=False)
LOGIN_EFFORT_NEAREST = Message("This model has no {effort}: js sends its nearest, {nearest}.", banner=False)
LOGIN_ROLE_SET = Message("{role} → {model}", banner=False)
LOGIN_ROLE_SET_EFFORT = Message("{role} → {model} · {effort}", banner=False)
LOGIN_ROLE_SHADOWED = Message("{role} saved to your home settings, but a project file here overrides it",
                              banner=False)
LOGIN_ROLE_CLEARED = Message("{role} is back to auto", banner=False)
LOGIN_ROLE_REMOVED = Message("{role} removed", banner=False)
LOGIN_ROLE_STILL = Message("{role} still runs {model}: another settings file sets it", banner=False)
LOGIN_ROLE_NOT_SET = Message("{role} has no model of its own", banner=False)
LOGIN_CONFIRM_CLEAR_ROLE = Message("Take {role} back to auto?", banner=False)
LOGIN_CONFIRM_REMOVE_ROLE = Message("Remove the role {role}?", banner=False)
LOGIN_CONFIRM_CLEAR_DEFAULT = Message("Take {role} back to js's stock model and effort?", banner=False)

# Settings
LOGIN_FRAME_SETTINGS = Message("settings", banner=False)
LOGIN_HINT_SETTINGS = Message("⏎/space change · ←→ tab · / search · r reset", banner=False)
LOGIN_HINT_SETTINGS_SEARCH = Message("type to search · ↑↓ move · ⏎ change · ^R reset · esc done", banner=False)
LOGIN_HINT_SETTING_EDIT = Message("⏎ save · esc cancel · ^U clear", banner=False)
LOGIN_HINT_JSON = Message("^S save · esc cancel · ⏎ new line", banner=False)
LOGIN_FRAME_JSON = Message("{setting}", banner=False)
LOGIN_SEARCH_SETTINGS = Message("search every setting", banner=False)
LOGIN_SEARCH_HELP = Message("Type a few words: a setting's name, what it does or its /set name.", banner=False)
LOGIN_SEARCH_NOTHING = Message("No setting matches.", banner=False)
LOGIN_SOURCE_HOME = Message("home", banner=False)
LOGIN_SOURCE_JSRC = Message("jsrc", banner=False)
LOGIN_SOURCE_PROJECT = Message("project", banner=False)
LOGIN_SOURCE_LOCAL = Message("local", banner=False)
LOGIN_SOURCE_ENV = Message("env", banner=False)
LOGIN_VALUE_NOT_SENT = Message("not sent", banner=False)
LOGIN_VALUE_NONE = Message("none", banner=False)
LOGIN_VALUE_OFF = Message("off", banner=False)
LOGIN_VALUE_HIDDEN = Message("<set>", banner=False)
LOGIN_VALUE_EMPTY_TEXT = Message("empty", banner=False)
LOGIN_META_STOCK = Message("stock: {value}", banner=False)
LOGIN_META_SET_IN = Message("set in {path}", banner=False)
LOGIN_META_FROM_ENV = Message("set by ${variable}", banner=False)
LOGIN_WHEN_NOW = Message("a running js takes it at once", banner=False)
LOGIN_WHEN_NEXT_TURN = Message("a running js takes it from its next turn", banner=False)
LOGIN_WHEN_NEW_AGENTS = Message("a running js takes it from its next turn; running subagents keep theirs",
                                banner=False)
LOGIN_WHEN_RESTART = Message("read as js starts: restart a running js, or /set it there", banner=False)
LOGIN_WHEN_NEXT_COMMAND = Message("used the next time that command runs", banner=False)
LOGIN_SETTING_IS_A_KEY = Message("Keys live in the Keys tab: ⏎ opens it on ${variable}.", banner=False)
LOGIN_SETTING_SAVED = Message("{setting}: {value}", banner=False)
LOGIN_SETTING_RESET = Message("{setting} is back to stock: {value}", banner=False)
LOGIN_SETTING_SHADOWED = Message("Saved, but {path} sets {setting} too and wins here: {value}", banner=False)
LOGIN_NOT_SAVED_SETTING = Message("Not saved: {error}", banner=False)

# --- just install ------------------------------------------------------------
INSTALL_ASK_KEY = Message("{name} for {use}. Enter skips")
INSTALL_KEY_SAVED = Message("Saved {name} to {path}")
INSTALL_KEYS_MISSING = Message("Not set: {names}. Run just install in a terminal to save them to {path}")
INSTALL_MODEL_UNROUTED = Message("Default model {model} has no provider to run on")
INSTALL_MODEL_UNSET = Message("No default model is set")
INSTALL_LOGINS = Message("Saved logins: {logins}")
INSTALL_LOGIN_ROW = Message("{provider} with {models}", banner=False)
INSTALL_ASK_PROVIDER = Message("a adds a provider, Enter skips")

# --- Tool binaries -----------------------------------------------------------

URLLIB_FALLBACK = Message(
    "aria2c unavailable. {purpose} falls back to urllib: no segmented transfer, no resume across attempts.")

# --- The home ------------------------------------------------------------------

HOME_OLD_LAYOUT = Message("{home} has sessions in the old layout, which js no longer reads.")
HOME_LINK_ELSEWHERE = Message("{link} leads to {target}, which js does not read; js reads {layout}.")
HOME_PREVIOUS_LAYOUT = Message("{home} is in the layout before etc/ and var/, which js does not read. "
                               "js init -b starts a new home instead. Old directories: {dirs}")
HOME_PREVIOUS_LAYOUT_STOP = Message("Not starting: js does not read {home}")
# Old-layout directories with files in them, in a home of the current layout.
HOME_STRAY_DIRS = Message("js starts, but does not read the files in {dirs}: {what} of the layout before etc/ and "
                          "var/, in a home of the current one.")
PROJECT_OLD_SHAPE = Message("{layer} is in the shape before etc/ and lib/; js does not read its agents, skills, "
                            "commands or toolbox there.")
INIT_HOME_PREVIOUS_LAYOUT = Message("Not laying out {home}: it is in the layout before etc/ and var/, which js does "
                                    "not read. js init -b starts a new home instead.")

ROTATE_OLD_LAYOUT = Message("Not rotating: {home} is in a layout js no longer reads, which js leaves as it is.")
CLEANUP_RUNNING = Message("Another js cleanup is still running on {area}")
CLEANUP_OLD_LAYOUT = Message("Not cleaning {directory}: {home} is in a layout js no longer reads, which js leaves as it is.")

# --- Agent manifests to agent.yaml -------------------------------------------

AGENT_MIGRATE_CONVERTED = Message("{file} -> agent.yaml")
AGENT_MIGRATE_PRUNED = Message("{file} rewritten")
AGENT_MIGRATE_BOTH = Message("both agent.yaml and {file} exist; merge by hand")
AGENT_MIGRATE_ZERO_MD = Message(
    "{files} were ignored beside {file} and would load as prompt text after migration; move them first")
AGENT_MIGRATE_BAD_YAML = Message("{file}: invalid YAML: {error}")
AGENT_MIGRATE_NOT_A_MAPPING = Message("{file} is not a mapping")
AGENT_MIGRATE_UNKNOWN_KEYS = Message("{file}: unknown keys {keys}")
AGENT_MIGRATE_RESTORED = Message("restored {file} (agent.yaml did not load: {error})")
AGENT_MIGRATE_SYMLINK = Message("symlink to {target}; convert it where it lives")

# --- Session files -----------------------------------------------------------

SESSION_AMBIGUOUS = Message("Session {session} is in more than one directory: {paths}")
SESSION_NOT_RESERVED = Message("No free session name in {directory}")
SESSION_RESTORED = Message("Restored rotated session {path} from the archive.")
SESSION_WAITING = Message("Waiting for {path}: another process holds it alone.")
CHAT_OPEN_ELSEWHERE = Message("This chat is open in pid {pid}. Close that js first, or kill it with: kill {pid} · chat {path}")
CHAT_READ_ONLY = Message("This chat is open read-only because pid {pid} holds it: nothing from this run is saved to it · chat {path}")
ROTATE_BAD_AGE = Message("Not an age: {age!r}. Use 30d, >30d, <7d, 12h or 2w.")
ROTATE_BAD_FORMAT = Message("ROTATE_FORMAT is {format!r}; it takes one of: {formats}.")
ROTATE_SIZE_BYTES = Message("{count} B", banner=False)
ROTATE_SIZE = Message("{value:.1f} {unit}", banner=False)
ROTATE_WOULD = Message("{size:>10}  {path}", banner=False)
ROTATE_WOULD_SKIP = Message("    in use  {path}", banner=False)
ROTATE_DRY_SUMMARY = Message("Would rotate {files} files: {before} now, about {after} as {format}, freeing about {freed}.")
ROTATE_SUMMARY = Message("Rotated {files} files: {before} before, {after} after; {skipped} skipped. Archive: {archive}")
ROTATE_SKIPPED = Message("Skipped {path}: {why}")
ROTATE_SKIP_IN_USE = Message("in use", banner=False)
ROTATE_SKIP_CHANGED = Message("written to while it was archived", banner=False)
ROTATE_SKIP_CONFLICT = Message("its archive {archive} holds other bytes", banner=False)
RESTORE_WOULD = Message("{size:>10}  {path}", banner=False)
RESTORE_DRY_SUMMARY = Message("Would restore {files} files, {size} archived.")
RESTORE_SUMMARY = Message("Restored {files} files, {size} in all.")
# `js expand`.
EXPAND_DESCRIPTION = Message(
    "Expand prompt files the way a run does and print what the model would be sent; no model is "
    "called and nothing is saved. With FILE, each file is read as its name makes it and expanded "
    "with the run's built-ins, environment, directory and INLINE_CODE. With no FILE and nothing "
    "piped in, the agent's whole system prompt is assembled and expanded, in the order it is sent. "
    "Code directives run, as they do in a run.")
EXPAND_OPT_FILE = Message("A prompt file to expand; - reads stdin. A file in an agent's directory is "
                          "expanded as that agent's.")
EXPAND_OPT_SESSION = Message("Expand as a resume of saved session NAME: its built-ins, its model, and "
                             "its recorded system prompt when it has one.")
EXPAND_OPT_PROMPT = Message("The run's -p text: the PROMPT built-in of user files, sent as the last "
                            "turn under --messages. Implies --mode headless.")
EXPAND_OPT_MODE = Message("Expand as the REPL or as a -p run starts: sets JS_MODE, and whether a jsrc "
                          "MODEL keeps agent.yaml's model out. repl by default, headless with -p.")
EXPAND_OPT_MESSAGES = Message("After the system prompt, the agent's message files as the turns they send.")
EXPAND_OPT_TRACE = Message("Show where each part came from and every directive: what it produced, "
                           "why it produced nothing, its exit and stderr, and its time.")
EXPAND_OPT_JSON = Message("Print one JSON object: the text, each part and its directives.")
EXPAND_STDIN = Message("stdin", banner=False)
EXPAND_PROMPT_ORIGIN = Message("-p", banner=False)
EXPAND_RECORDED_ORIGIN = Message("recorded in session {session}", banner=False)
EXPAND_SECTION = Message("── {role} {origin}", banner=False)
EXPAND_DIRECTIVE = Message("  {line:>5}  {status:<7}  {seconds:>8}  {source}{detail}", banner=False)
EXPAND_DETAIL_BYTES = Message("  {bytes} bytes", banner=False)
EXPAND_DETAIL_EXIT = Message("  exit {code}: {stderr}", banner=False)
EXPAND_DETAIL_EXIT_SILENT = Message("  exit {code}, no stderr", banner=False)
EXPAND_DETAIL_REASON = Message("  {reason}", banner=False)
EXPAND_DETAIL_UNKNOWN = Message("  stayed literal in its body: {names}", banner=False)
EXPAND_TRACE_TOTAL = Message("Directives: {count}, {seconds} in all", banner=False)
EXPAND_TURN_PASS = Message("Ends on %%PASS%%: nothing of this file is sent; the next exchange follows.", banner=False)
EXPAND_TURN_ENDS = Message("Ends on %%{word}%%: nothing of this file is sent, and the exchanges end here.",
                           banner=False)
EXPAND_TURN_ANSWERED = Message("No agent file pairs with this one: the model answers it, so what follows "
                               "depends on that answer.", banner=False)
EXPAND_RECORDED_NOTE = Message("The session sends the system prompt it recorded, not the agent's files.",
                               banner=False)
EXPAND_HAS_MESSAGES = Message("Session {session} has messages: its agent's message files are not sent again.")
EXPAND_NOT_A_FILE = Message("No such file: {path}")
# `js rotate`.
ROTATE_DESCRIPTION = Message("Move sessions and logs not modified in AGE to ~/.js/var/archive, compressed one file "
                             "per original; with --restore, put archived files back. Rotated sessions are still "
                             "listed, searched and resumed.")
ROTATE_OPT_AGE = Message("30d, >30d, <7d, 12h, 2w; the ROTATE_AGE setting by default.")
ROTATE_OPT_RESTORE = Message("Put rotated files back: every one, or SESSION's record, text, subagent runs and logs.")
ROTATE_OPT_DRY_RUN = Message("List what would move and the bytes, and change nothing.")
ROTATE_RESTORE_WITH_AGE = Message("--restore takes a session, not an age: {age}")
SCHEDULE_DESCRIPTION = Message(
    "Run js rotate or js cleanup every day, or js bump-deps on the 1st of every month, for this user, "
    "on the systemd user manager, else in the crontab. With no JOB, list what js has scheduled here "
    "and when each next runs. Nothing is scheduled unless asked for here.")
SCHEDULE_JOB = Message("rotate, cleanup or bump-deps.")
SCHEDULE_AT = Message("Time of day the job runs, 24-hour (default {at}; bump-deps {bump_at}).")
SCHEDULE_REMOVE = Message("Remove JOB's schedule. Removing one that is not there is not an error.")
SCHEDULE_CLEANUP_WARNING = Message(
    "js cleanup runs with nobody watching, and it deletes and archives files in the directories "
    "it is pointed at. Most people should run js cleanup by hand and read what it reports instead.")
SCHEDULE_ALLOW_CLEANUP = Message("Needed to schedule cleanup. {warning}")
SCHEDULE_CLEANUP_REFUSED = Message("Not scheduled. To schedule it anyway: js schedule cleanup --allow-unattended-cleanup")
SCHEDULE_BAD_AT = Message("Not a time of day: {at!r}. Use HH:MM, as in 05:00.")
SCHEDULE_NO_LAUNCHER = Message("No js launcher at {path} and no js on PATH; run just install first.")
SCHEDULE_TEMPLATE_MISSING = Message("Schedule template missing: {path}")
SCHEDULE_TEMPLATE_EMPTY = Message("Schedule template is empty: {path}")
SCHEDULE_TEMPLATE_BAD = Message("Schedule template {path}: {error}")
SCHEDULE_COMMAND_FAILED = Message("{command} failed: {error}")
SCHEDULE_NO_BACKEND = Message("No systemd user manager and no crontab here. Add this line to whatever runs your daily jobs:")
SCHEDULE_DONE_SYSTEMD = Message("js {job} runs {every} at {at}: systemd timer {unit}, output in the journal (journalctl --user -u {service}). Timer directory: {directory}")
SCHEDULE_DONE_CRON = Message("js {job} runs {every} at {at}: a line in your crontab. Output goes to: {log}")
SCHEDULE_REMOVED = Message("js {job} is no longer scheduled.")
SCHEDULE_NOT_SCHEDULED = Message("js {job} was not scheduled.")
SCHEDULE_REMOVE_NEEDS_JOB = Message("--remove needs a JOB: rotate, cleanup or bump-deps.")
SCHEDULE_NOTHING = Message("Nothing is scheduled by js here.")
SCHEDULE_ROW = Message("{job:<9} {backend:<8} next {next}  home {home}", banner=False)
SCHEDULE_NEXT_UNKNOWN = Message("unknown")
SCHEDULE_DAILY = Message("every day", banner=False)
SCHEDULE_MONTHLY = Message("on the 1st of every month", banner=False)
SCHEDULE_NO_CHECKOUT = Message("Not scheduled: {error}")
# `js bump-deps`.
BUMP_DESCRIPTION = Message(
    "Bump the dependencies of the js checkout js runs from, in a fresh worktree of its main: uv lock "
    "--upgrade, declared floors follow the lock, js's patch version up one, uv lock, then just lint "
    "and just test. All green: commit, fast-forward main, push, just install, remove the worktree. "
    "Anything failing lands nothing and appends one dated line saying what failed to "
    "BUMP_DEPS_THREADS_FILE. A second run while one is going does nothing.")
BUMP_OPT_REPO = Message("The checkout to bump; the one this js runs from by default.")
BUMP_OPT_DRY_RUN = Message("Bump, lint, test and commit in the worktree, then stop: main is not touched.")
BUMP_RUNNING = Message("$ {command}   (in {directory})")
BUMP_NO_OUTPUT = Message("no output")
BUMP_STEP_FAILED = Message("{step} failed: {error}")
BUMP_NO_VERSION = Message("pyproject.toml has {count} lines of the form version = \"X.Y.Z\", not one")
BUMP_CHANGE = Message("{name} {old} → {new}", banner=False)
BUMP_CHANGE_ADDED = Message("{name} {new} (new)", banner=False)
BUMP_CHANGE_DROPPED = Message("{name} {old} (dropped)", banner=False)
BUMP_MORE = Message(" and {count} more", banner=False)
BUMP_TRACING_MAIN = Message("Tracing the failure: does it happen on main's own lock?")
BUMP_TRACING = Message("Tracing the failure: {change} alone")
BUMP_ON_MAIN = Message("on main without the bump too", banner=False)
BUMP_WITH = Message("with {packages}", banner=False)
BUMP_TOGETHER = Message("with the upgrades together but with no one alone ({packages})", banner=False)
BUMP_LINT_FAILS = Message("just lint fails {culprits}: {findings}", banner=False)
BUMP_TESTS_FAIL = Message("tests fail {culprits}: {tests}", banner=False)
BUMP_LOG_HINT = Message(" Log: journalctl --user -u {unit}", banner=False)
BUMP_NOT_A_CHECKOUT = Message("{path} is not the top of a git checkout")
BUMP_LINKED_WORKTREE = Message("{path} is a linked worktree; bump the main checkout (--repo DIR)")
BUMP_ALREADY_RUNNING = Message("A dependency bump of {repo} is already running (pid {pid}); this one does nothing.")
BUMP_LEFTOVER = Message("Removing the worktree an earlier bump left behind: {path}")
BUMP_NO_UPSTREAM = Message("main in {repo} has no remote to push to (git config branch.main.remote)")
BUMP_NOT_ON_MAIN = Message("{repo} does not have main checked out")
BUMP_DIRTY = Message("{repo} has uncommitted changes to {files}")
BUMP_PUSH_FAILED = Message("git push {remote} main failed, so main is back at {base}: {error}")
BUMP_WORKTREE = Message("Bumping in {tree}, off main at {base}.")
BUMP_NOTHING = Message("Nothing to bump: every locked package is already the newest pyproject.toml allows.")
BUMP_MOVED = Message("  {change}", banner=False)
BUMP_COMMIT_SUBJECT = Message("Bump dependencies", banner=False)
BUMP_COMMIT_BODY = Message("uv lock --upgrade, by js bump-deps: {changes}. {floors} Version {version}. "
                           "just lint and the offline suite pass.", banner=False)
BUMP_COMMIT_FLOORS = Message("Declared floors follow the lock: {floors}.", banner=False)
BUMP_COMMIT_NO_FLOORS = Message("No declared floor moved.", banner=False)
BUMP_DRY_PASSED = Message("Dry run: {commit} (version {version}) passes just lint and just test; main is left as it is.")
BUMP_LANDED = Message("Landed {commit} on main and pushed it: version {version}.")
BUMP_INSTALL_SKIPPED = Message("Not running just install: the js launcher does not run {repo}.")
BUMP_INSTALL_FAILED = Message("landed {commit} on main and pushed it, but just install failed: {error}", banner=False)
BUMP_REMOVED = Message("Removed the worktree {tree} and its branch {branch}.")
BUMP_MISSING_PROGRAM = Message("{program} is not on PATH")
BUMP_MAIN_MOVED = Message("main moved while the bump was tested; starting over from the new main.")
BUMP_MAIN_KEPT_MOVING = Message("main moved during each of {count} runs", banner=False)
BUMP_FAILED = Message("The dependency bump failed, nothing landed: {what}")
BUMP_LANDED_BUT = Message("The dependency bump {what}")
BUMP_THREAD_FAILED = Message("- {date} monthly dependency bump failed, nothing landed: {what}.{log}", banner=False)
BUMP_THREAD_LANDED = Message("- {date} monthly dependency bump {what}.{log}", banner=False)
BUMP_THREAD_WRITTEN = Message("Said so in {path}.")
BUMP_THREAD_UNWRITTEN = Message("Could not append the failure to {path}: {error}")
SESSION_BRANCH_NO_MESSAGE = Message("{path} has no message {message}")
SESSION_RECORDS_SKIPPED = Message(
    "{path}: skipped {records} from an incompatible schema version. No migration to {version} yet. "
    "History may be incomplete.")

# --- The ex line -------------------------------------------------------------

BUFFER_WRITTEN = Message("Not sent. Buffer written to: {path}")
EX_UNKNOWN = Message("Not an editor command, js command or program: {verb}")
EX_FAILED = Message(":{verb}: {error}")

# --- The keys file -----------------------------------------------------------

KEYS_BAD_KEY = Message("not a key name: {key!r}. Key names are like c-r, escape, enter, pageup, f5, x")
KEYS_BIND_USAGE = Message("bind needs a key and an action: bind KEY... ACTION")
KEYS_UNBIND_USAGE = Message("unbind needs a key: unbind KEY...")
KEYS_UNKNOWN_ACTION = Message("unknown action: {action}")
KEYS_UNKNOWN_VERB = Message("unknown command {verb!r}: expected bind or unbind")
KEYS_UNREADABLE = Message("{path} not read: {error}")
# Under the input line after the interrupt or eof key arms the exit.
EXIT_ARMED = Message("Press {key} again to exit", banner=False)

# --- Agents, tools, skills, settings at load time ----------------------------

TOOLSTATS_NO_SESSION = Message("toolstats: no session found.")
TOOLDIAG_NO_TOOLS = Message("tooldiag: the surface matched no tools.")
AGENT_DIR_UNREADABLE = Message("Agent directory {path} not read: {error}. Its agents are left out.")
TOOL_ENTRY_UNMATCHED = Message("Tool entry {entry!r} in {where} names no tool; ignored.")
TOOL_PROFILE_LEAVES_NO_TOOLS = Message("The tool profile for models matching {match} leaves no tools, so it is ignored.")
DESCRIPTION_PROBLEM = Message("{problem}")
# `label` is "Tool description NAME: " or "A tool description: ".
DESCRIPTION_NESTED_BLOCK = Message(
    "{label}a nested {{{{#if}}}}/{{{{#unless}}}} block is not supported; the model sees it as written.")
DESCRIPTION_BLOCK_NAMES_NO_TOOL = Message(
    "{label}a {{{{#if}}}}/{{{{#unless}}}} block names no tool; the model sees it as written.")
DESCRIPTION_UNBALANCED = Message(
    "{label}an {{{{#if}}}}/{{{{#unless}}}} tag has no partner; the model sees it as written.")
SKILL_SKIPPED = Message("Skill {path} skipped: {error}")
SKILL_DUPLICATE = Message("Skill {path} skipped: {root} already has a skill named {name!r} at {prior}")
SKILL_NAME_OFF_SPEC = Message("Skill {path}: name {name!r} is not lowercase letters, digits and single hyphens, at most 64 characters; loaded anyway")
SKILL_NAME_NOT_DIRECTORY = Message("Skill {path}: name {name!r} does not match its directory {directory!r}; loaded anyway")
ENV_SETTING_IGNORED = Message("{name}: {error}. Ignored.")
DIRECTIVE_NOT_EXPANDED = Message("Directive not expanded: {error}")
# Why a directive was not expanded: the {error} hole of DIRECTIVE_NOT_EXPANDED.
DIRECTIVE_UNKNOWN_SUBSYSTEM = Message("Unknown inline subsystem {name!r}. Known: {known}")
DIRECTIVE_CODE_OFF = Message(
    "Inline {name!r} runs code, and inline code is off: "
    "--im-a-pussy, set INLINE_CODE off or JS_INLINE_CODE=0")
DIRECTIVE_ENV_NEEDS_NAME = Message("!{{env ...}} needs a variable name. Got {body!r}")
DIRECTIVE_NOT_ON_PATH = Message("{label}: {program!r} not found on PATH")
DIRECTIVE_TIMED_OUT = Message("{label}: timed out after {seconds}s")
DIRECTIVE_EXITED = Message("{label}: exited {code}: {stderr}")
DIRECTIVE_EXITED_SILENT = Message("{label}: exited {code}. No stderr")
DIRECTIVE_EXITED_OUTPUT_USED = Message("{label}: exited {code}. Its output was used")
FLIGHT_AUTOLOG_FAILED = Message("Compaction not noted in the chat's debug.log: {error}. Its flight log: {path}")
FLIGHT_NOTICE = Message("Compaction {stage} {id}: operation={operation} {detail} Flight log: {path}")

# --- Settings verbs ----------------------------------------------------------

UNKNOWN_SETTING = Message("Unknown setting: {key}. /set lists them.")
EXTRA_UNKNOWN_SETTING = Message("--extra: unknown setting: {key}")
SETTING_IS = Message("The value of {key} is: {value}")
SETTING_CHANGED = Message("Value of {key} changed to: {value}")
SETTING_LATER_AGENTS = Message("{key} reaches the main agent's next turn and agents started from now on; subagents already running keep the value they started with ({count} running).")
SETTING_NEXT_TURN = Message("{key} reaches each running subagent at its next turn ({count} running).")
SETTING_ROW = Message("{key} {value}")
SETTING_LIVE = Message("{line}  live: {source}", banner=False)
NO_EVENT_HANDLERS = Message("No event handlers.")
ON_NEEDS_TWO = Message("on needs an event and a handler.")
ON_HANDLER_NEEDS_REPL = Message("on {event}: {command} needs the REPL and does not run outside it.")
SET_NEEDS_TWO = Message("set needs a key and a value: {line!r}")
EXPECTED_CHOICE = Message("{value!r} is not a choice; nearest: {nearest}")
EXPECTED_COLOUR = Message("expected a #rrggbb colour, got {value!r}")
EXPECTED_COLOUR_VALUE = Message("expected #rrggbb, a palette slot 00-98 or $NAME, several joined by |, got {value!r}")
EXPECTED_KEY = Message("expected prompt_toolkit key names such as c-v or escape v, got {value!r}")
EXPECTED_URL = Message("expected a URL starting with http:// or https://, got {value!r}")
EXPECTED_INTEGER = Message("expected an integer")
EXPECTED_NUMBER = Message("expected a number")
EXPECTED_FINITE_NUMBER = Message("expected a finite number")
# A number outside its bound; {bound} is one of the BOUND_* below.
EXPECTED_BOUND = Message("expected {bound}")
VALUE_INTEGER = Message("an integer", banner=False)
VALUE_NUMBER = Message("a number", banner=False)
BOUND_AT_LEAST = Message("{kind} >= {low}", banner=False)
BOUND_AT_MOST = Message("{kind} <= {high}", banner=False)
BOUND_ABOVE = Message("{kind} > {low}", banner=False)
BOUND_FROM_TO = Message("{kind} from {low} to {high}", banner=False)
BOUND_ABOVE_AT_MOST = Message("{kind} > {low} and <= {high}", banner=False)
EXPECTED_JSON = Message("expected a JSON value")
EXPECTED_JSON_OBJECT = Message("expected a JSON object")
EXPECTED_ENV_NAMES = Message("expected a JSON list of non-empty environment-variable names")
EXPECTED_SKILL_NAMES = Message("expected a JSON list of non-empty skill names")
EXPECTED_JSON_LIST = Message("expected a JSON list")
EXPECTED_EFFORT_WORD = Message("expected one word, got {value!r}")
EXPECTED_TEMPLATE_KWARGS = Message("expected key=value entries split by ',', got {entry!r}")
TEMPLATE_KWARGS_TWICE = Message("{key!r} is given twice")
EXPECTED_STRING_LIST = Message("expected a JSON list of strings")
JAIL_SYSTEM_DIRS_ENTRIES = Message('expected a JSON list of entries of /, such as ["/usr", "/etc"]')
EXPECTED_ANSWER_EXITS = Message('expected a JSON object of commands to exits and what each means, as {{"rg": {{"1": "no match"}}}}')
EXPECTED_ALIAS_PROFILES = Message("expected profiles with match and aliases")
EXPECTED_NONEMPTY_ALIASES = Message("expected non-empty aliases")
EXPECTED_NONEMPTY_MATCH = Message("expected non-empty match values")
EXPECTED_CANONICAL_TOOL_NAMES = Message("expected canonical tool names matching [A-Za-z0-9_-]+")
EXPECTED_ALIAS_NAMES = Message("expected alias names matching [A-Za-z0-9_-]+")
EXPECTED_UNIQUE_ALIASES = Message("expected unique alias names")
EXTRA_NOT_KEY_VALUE = Message("--extra expects KEY=VALUE. Got {arg!r}")
EXTRA_EMPTY_KEY = Message("--extra key is empty: {arg!r}")
EXTRA_EMPTY_VALUE = Message("--extra value is empty: {arg!r}")
EXTRA_BAD_VALUE = Message("--extra {key}: {error}")
UNKNOWN_PROVIDER_ID = Message("unknown provider id: {provider!r}; nearest: {nearest}. Pick a known id or add a custom one with js --login.")

# --- What a setting or /fset entry takes (js/setting_choices.py) --------------

# One line of the list `/set NAME`, `/fset NAME` and `/show NAME` print
# under the value.
CHOICES_LINE = Message("  {text}", banner=False)
# The headings of that list.
CHOICES_ALL = Message("choices", banner=False)
CHOICES_KNOWN = Message("known (any other word is taken too)", banner=False)
CHOICES_TAKES = Message("takes", banner=False)
CHOICES_DARK = Message("dark background", banner=False)
CHOICES_LIGHT = Message("light background", banner=False)
# Where /help says the choices come from.
HELP_CHOICES_FROM = Message("Choices, from {source}:", banner=False)
CHOICES_FROM_PYGMENTS = Message("the Pygments styles installed, by the style's background colour", banner=False)
CHOICES_FROM_THEMES = Message("the theme files in {searched}", banner=False)
CHOICES_FROM_PROVIDERS = Message("the provider table and the saved logins", banner=False)
# What each value of a setting does.
CHOICE_NO_THEME = Message("no theme: the palette is js/fset's", banner=False)
CHOICE_STEER_NOW = Message("joins the running turn at its next tool boundary", banner=False)
CHOICE_STEER_BATCH = Message("every line typed during the turn is one message after it", banner=False)
CHOICE_STEER_ONE = Message("each line is its own turn, in order", banner=False)
CHOICE_HISTORY_LAST = Message("every prompt, newest first", banner=False)
CHOICE_HISTORY_CWD = Message("this directory's prompts first, then the rest", banner=False)
CHOICE_WINDOW_CLOSE_ENDED = Message("a window closes once its agent has ended and it is off screen", banner=False)
CHOICE_WINDOW_CLOSE_SEEN = Message("it waits until its output has been on screen too", banner=False)
CHOICE_WINDOW_CLOSE_NEVER = Message("it closes only by hand, or for a new window", banner=False)
CHOICE_KERNEL_QUIET = Message("errors and interrupts only", banner=False)
CHOICE_KERNEL_NORMAL = Message("code, output, timing, namespace", banner=False)
CHOICE_KERNEL_VERBOSE = Message("stdout, stderr and display apart, kernel lifecycle, toolbox activity", banner=False)
CHOICE_BENCH_OFF = Message("the run's directory", banner=False)
CHOICE_BENCH_RUN = Message("a new directory for the run, shared by its benchmarks", banner=False)
CHOICE_BENCH_BENCHMARK = Message("a new directory for each benchmark", banner=False)
CHOICE_GENERATE_PREVIEW_AUTO = Message("kitty in kitty and ghostty, sixel in foot, else symbols", banner=False)
CHOICE_GENERATE_PREVIEW_KITTY = Message("the image itself, kitty graphics placeholders", banner=False)
CHOICE_GENERATE_PREVIEW_SIXEL = Message("the image itself, sixel drawn over blank rows", banner=False)
CHOICE_GENERATE_PREVIEW_SYMBOLS = Message("chafa's coloured character cells", banner=False)
CHOICE_GENERATE_PREVIEW_OFF = Message("no picture", banner=False)
CHOICE_JAIL_ROOT_AUTO = Message("the model's MODEL_POLICY jail_root, else full", banner=False)
CHOICE_JAIL_ROOT_FULL = Message("the host's / read-only", banner=False)
CHOICE_JAIL_ROOT_SYSTEM = Message("only JAIL_SYSTEM_DIRS of the host's /", banner=False)
CHOICE_REASONING_0 = Message("hidden", banner=False)
CHOICE_REASONING_1 = Message("streams, then folds to a token count when the answer starts", banner=False)
CHOICE_REASONING_2 = Message("stays visible", banner=False)
CHOICE_REASONING_3 = Message("stays visible, with the provider's token count", banner=False)
CHOICE_NET_0 = Message("nothing", banner=False)
CHOICE_NET_1 = Message("failures and what changes the session", banner=False)
CHOICE_NET_2 = Message("also prompt cache breaks", banner=False)
CHOICE_NET_3 = Message("also every request's connection, catalog refreshes, stream stats", banner=False)
CHOICE_TOOLS_0 = Message("nothing", banner=False)
CHOICE_TOOLS_1 = Message("what matters: quiet calls fold into one row per tool", banner=False)
CHOICE_TOOLS_2 = Message("every call, with the first TOOLS_PREVIEW_LINES result lines", banner=False)
CHOICE_TOOLS_3 = Message("every call whole", banner=False)

# --- Provider failures -------------------------------------------------------

# Raised as exception text and shown through FAILED.
NO_PROVIDER_SET = Message("No provider set: prefix the model with one, as provider/model, set PROVIDER, or run js --login.")
PROVIDER_NOT_LOGGED_IN = Message(
    "Provider {provider!r} is not logged in. Run `js --login {provider}`. `js --list-models` lists what is runnable.")
MODEL_UNCONFIGURED = Message(
    "Model {model!r} has no provider and no login. Set PROVIDER or JS_PROVIDER, run `js --login`, "
    "or prefix a logged-in provider. `js --list-models` lists what is runnable.")
PROVIDER_NEEDS_KEY = Message(
    "Provider {provider!r} needs an API key. Run `js --login {provider}` or `set API_KEY <value>`.")
PROVIDER_NO_AUTH_METHOD = Message(
    "Provider {provider!r} needs an API key: the SDK found no way to authenticate. "
    "Run `js --login {provider}` or `set API_KEY <value>`.")
PROVIDER_UNKNOWN = Message(
    "Unknown provider {provider!r}. Run `js --login {provider}`. `js --list-models` lists what is runnable.")
PROVIDER_AUTH_FAILED = Message(
    "Provider {provider!r} authentication failed: {detail}. "
    "Run `js --login {provider}` or `set API_KEY <value>`.")
PROVIDER_NOT_CONFIGURED = Message(
    "Provider {provider!r} is not configured: {detail}. "
    "Run `js --login {provider}` or `set API_KEY <value>`.")

# --- Tool policy table (/tools) ----------------------------------------------

# tools.yaml and tool-chain entries that cannot be resolved: exception text.
POLICY_UNREADABLE = Message("{path}: tools.yaml not read: {error}")
POLICY_NOT_A_MAPPING = Message("{path}: tools.yaml must be a mapping of tags and ban.")
POLICY_UNKNOWN_KEYS = Message("{path}: unknown keys {keys}. Allowed: tags, ban.")
POLICY_TAGS_NOT_A_MAPPING = Message("{path}: tags must map a tag name to a list of entries.")
POLICY_TAG_NAME_EMPTY = Message("{path}: tag name {name!r} must be a non-empty string.")
POLICY_TAG_INTRINSIC = Message("{path}: tag {name!r} is intrinsic and cannot be redefined.")
POLICY_TAG_NOT_A_LIST = Message("{path}: tags.{name} must be a list of tool entries, e.g. [read, fetch:lazy].")
POLICY_BAN_NOT_A_MAPPING = Message("{path}: ban must map a tool name to a list of argument patterns.")
POLICY_BAN_NOT_A_LIST = Message("{path}: ban.{tool} must be a list of non-empty strings.")
POLICY_ENTRY_NOT_A_STRING = Message("{where}: tool entry {entry!r} must be a string like read or fetch:lazy.")
POLICY_ENTRY_SHAPE = Message("{where}: tool entry {entry!r} is not NAME or NAME:MODIFIER, e.g. read, fetch:lazy, "
                             "shell:ban, tag:NAME.")
POLICY_TAG_MODIFIER = Message("{where}: tool entry {entry!r}: only an intrinsic tag takes a modifier.")
POLICY_BAD_MODIFIER = Message("{where}: tool entry {entry!r}: modifier must be eager, lazy or ban.")
POLICY_TOOLS_NOT_A_LIST = Message("{where}: tools must be a list of tool entries, e.g. [read, fetch:lazy, \"*:ban\"].")
POLICY_UNKNOWN_TAG = Message("{where}: {entry!r} names no tag in {config}. Known: {known}")
POLICY_TAG_CYCLE = Message("{config}: tag cycle {cycle}")

TOOL_CHAIN_ROW = Message("{tool:<{width}}  {state:<8}{decided}", banner=False)
TOOL_CHAIN_TOOL = Message("Tool")
TOOL_CHAIN_STATE = Message("State")
TOOL_CHAIN_DECIDED_BY = Message("Decided by")
TOOL_CHAIN_BAN = Message("ban {tool}: {patterns}", banner=False)

# /tools and its verbs.
TOOLS_VERBS = Message(
    "/tools                  the model's tools now, below\n"
    "/tools session ENTRY... change this chat's tools: NAME, NAME:lazy, NAME:ban, globs or tag:NAME,\n"
    "                        applied in order, a later one winning: *:ban, shell keeps only shell\n"
    "/tools show NAME        what the model is sent for a tool\n"
    "/tools edit NAME        edit a tool's description, your home copy\n"
    "/tools reset            back to the agent's own tools\n"
    "/tools rules            each tool's policy state and the rule behind it", banner=False)
TOOLS_NOW = Message("Tools: {names}")
TOOLS_NONE = Message("The model has no tools.")
TOOLS_MCP_SERVERS = Message("MCP servers: {servers}")
TOOLS_MCP_SERVER = Message("{name} {load}")
TOOLS_MCP_SERVER_DOWN = Message("{name} {load} (down; tool_discovery says why)")
TOOLS_ADDED = Message("added: {names}")
TOOLS_REMOVED = Message("removed: {names}")
TOOLS_LAZY = Message("lazy, loadable through tool_discovery: {names}")
TOOLS_NOT_LOADABLE = Message("no longer loadable through tool_discovery: {names}")
TOOLS_UNCHANGED = Message("Tools unchanged.")
TOOLS_UNKNOWN = Message("No tool matches {name}.")
TOOLS_CANNOT_RUN = Message("{name} cannot run here, so it is not added.")
TOOLS_DISCOVERY_NOT_LAZY = Message("{name} is how the model loads lazy tools, so it cannot be lazy itself.")
TOOLS_UNKNOWN_VERB = Message("/tools {verb}: the verbs are session, show, edit, reset and rules.")
TOOLS_NEEDS_NAME = Message("/tools {verb} needs a tool name.")
TOOLS_EDIT_ONE = Message("/tools edit takes one tool; {name} matches {count}.")
TOOLS_NO_DESCRIPTION_FILE = Message("{name} has no description file to edit.")
TOOLS_EDIT_NO_HOME = Message("This run reads no home directory, so an edited description would not be read.")
TOOLS_DESCRIPTION_EDITED = Message("{name}: description from {path}, from the next model call.")
TOOLS_DESCRIPTION_REJECTED = Message("{name}: the edit is not usable ({error}), so the description from before it stays. The edit is saved as {path}.")

# --- Status bar --------------------------------------------------------------

# Each field of the status bar, drawn only when it has a value.
STATUS_CLOCK = Message("[{clock}]", banner=False)
STATUS_ROUTE = Message("{route}", banner=False)
STATUS_CONTEXT = Message("ctx {tokens}", banner=False)
STATUS_SPINNER = Message("{spinner}", banner=False)
STATUS_PHASE = Message("{phase}", banner=False)
STATUS_REPLY = Message("out {tokens}", banner=False)
STATUS_WHO = Message("{who}", banner=False)
STATUS_CACHE = Message("cache {pct}%", banner=False)
# The idle cache keepalive's next refresh (js/cache_keepalive.py).
STATUS_KEEPALIVE = Message("warm {at}", banner=False)
STATUS_COST = Message("{cost}", banner=False)
# What is left of the run's --cap (js/run_cap.py).
STATUS_CAP = Message("cap {left}", banner=False)
# Shown only where STATUS_FORMAT names them (%e, %k): the reasoning effort the
# next turn asks for, and the input's editing mode.
STATUS_EFFORT = Message("effort {effort}", banner=False)
STATUS_EDITING = Message("{mode}", banner=False)
STATUS_COMPACTING = Message("compacting", banner=False)
STATUS_WINDOW = Message("[{number}]", banner=False)
STATUS_ACTIVITY = Message("[Act: {numbers}]", banner=False)
# Output has landed under a view that does not follow the tail; the key that pages down to it.
STATUS_BELOW = Message("▼ new output below · PgDn", banner=False)
# The head of a long activity list and how many windows the rest names.
STATUS_ACTIVITY_MORE = Message("{numbers} +{more}", banner=False)

# --- Reasoning ---------------------------------------------------------------

REASONING_HEADING = Message("reasoning", banner=False)
REASONING_COUNT = Message("{tokens} tok", banner=False)

# --- Folds -------------------------------------------------------------------

# The hint on the first row of a block that folds (reasoning, a folded tool
# row, a long result). The marked block, the one the fold_toggle key acts on,
# names that key; every other names the keys that move the mark.
FOLD_HINT_EXPAND = Message("▸ {key} to expand", banner=False)
FOLD_HINT_FOLD = Message("▸ {key} to fold", banner=False)
FOLD_HINT_CHOOSE = Message("{keys} to choose", banner=False)
FOLD_NONE = Message("Nothing in this window folds.")

# --- Tool exchanges ----------------------------------------------------------

TOOL_ARGS_UNPARSED = Message("<arguments are not a JSON object>")
TOOL_MORE_LINES = Message("… {count} lines hidden")
TOOL_TRIES_LEFT = Message("{left} of {allowed} tries left")
TOOL_NO_OUTPUT = Message("no output")
TOOL_RUNNING = Message("running {elapsed}")
# Before a call's last word on the row under its header.
TOOL_RESULT_LEAD = Message("⎿")

# --- The kernel panel --------------------------------------------------------

KERNEL_MORE_LINES = Message("... {count} more lines. The model got the full text.")
KERNEL_MORE_CODE_LINES = Message("... {count} more lines of code.")
KERNEL_EVENT_MORE_LINES = Message("... {count} more lines.")
KERNEL_CELL = Message("Kernel cell {cell}:")
KERNEL_CELL_INTERRUPTED = Message("Cell interrupted.")
KERNEL_STOPPED = Message("SIGINT sent. Namespace intact.")
KERNEL_PANEL_TITLE = Message("Kernel cell {cell}")
KERNEL_STARTED = Message("Kernel started in {cwd}")
KERNEL_RESTARTED = Message("Kernel restarted. Namespace cleared.")
DEFAULTS_MISSING = Message("Stock settings file {path} is missing or unreadable, so js cannot start; restore it in the js checkout.")
DEFAULTS_BAD_LINE = Message("{location}: {error}")
DEFAULTS_BROKEN = Message("{error}. That is the stock settings file, so js cannot start; restore it in the js checkout.")
DEFAULTS_SHAPE = Message("{where}: the stock file holds tabs of sections of settings, and nothing else", banner=False)
DEFAULTS_UNLISTED = Message("{path} does not hold {keys} as it should: every registered setting, and no /fset entry, has its stock value there.")

# --- Settings files (js/settings_file.py) -------------------------------------

SETTINGS_FILE_NOT_JSON = Message("{location}: not JSON: {error}", banner=False)
SETTINGS_FILE_NOT_OBJECT = Message("{location}: not a JSON object of settings", banner=False)
SETTINGS_FILE_TWICE = Message("{location}: {key} is set twice", banner=False)
SETTINGS_FILE_BAD_VALUE = Message("{location}: {key}: {error}", banner=False)
SETTINGS_FILE_BAD_KEY = Message("{location}: {error}", banner=False)
SETTINGS_FILE_UNKNOWN = Message("{key} is no setting and no /fset entry", banner=False)
SETTINGS_FILE_SPELLED = Message("{key} is spelled {name} in a settings file", banner=False)
SETTINGS_FILE_SECTION_NOT_OBJECT = Message("{key} is a section, so its value is a JSON object", banner=False)
SETTINGS_FILE_WANTS = Message("expected {wanted}, not {value}", banner=False)
SETTINGS_FILE_UNREADABLE = Message("{location}: not read: {error}", banner=False)
SETTINGS_FILE_SKIPPED = Message("{error}. None of that file's settings are in use.")
SETTINGS_FILE_KEPT = Message("{error}. The settings stay as they were until the file is fixed.")
SETTINGS_FILE_RELOADED = Message("{path} changed: {count}.")
SETTINGS_FILE_RELOADED_NOTHING = Message("{path} changed; no setting did.")
SETTINGS_FILE_PALETTE_HELP = Message("Palette slot {slot}: a #rrggbb.", banner=False)
SETTINGS_FILE_FORMAT_HELP = Message("Format of the message {text!r}.", banner=False)
SETTINGS_FILE_NEW_COMMENT = Message("Your js settings. Every setting, what it does and its stock value: defaults/settings.json in js, laid out the same way. A key starting with _ is a comment.", banner=False)

# --- The model picker --------------------------------------------------------

PICK_HELP = Message("tab panes • ↑↓ move • enter select • f fetch • /login adds providers • esc/q quit")
PICK_NO_LOGINS = Message("No logged-in providers. Use /login or js --login.")
PICK_NO_MODELS = Message("No cached models. Press f to fetch.")
PICK_NO_CACHED = Message("{provider}: no cached models. Press f to fetch.")
PICK_PROVIDER_DETAIL = Message("{provider} [{source}]: {models}")
PICK_NOT_LOGGED_IN = Message("{provider}: not logged in. Use /login first.")
PICK_FETCH_FAILED = Message("Fetch failed: {error}")
PICK_FETCHING = Message("Fetching…")
PICK_PROVIDERS = Message("Providers")
PICK_MODELS = Message("Models")
PICK_PROVIDER_ROW = Message("● {provider}  {name}")

# --- The skill picker ----------------------------------------------------------

SKILLS_TITLE = Message(" SKILLS  {on} of {total} on", banner=False)
SKILLS_KEYS = Message("space=on/off  enter=keep  /=search  esc=close", banner=False)
SKILLS_QUERY_KEYS = Message("enter=keep  esc=clear", banner=False)
SKILLS_NONE = Message("No skills match.", banner=False)
SKILLS_ON = Message("[x]", banner=False)
SKILLS_OFF = Message("[ ]", banner=False)

# --- The session picker --------------------------------------------------------

# The picker itself is the js-sessions binary (rust/sessions); these are what js says around it.
SESSIONS_BINARY_MISSING = Message("The session picker is not built: {path} is missing. Build it with `just install` (or `just rust-build`) in {repo}.")
SESSIONS_INDEXING = Message("Indexing {count} sessions for the picker…")
SESSIONS_NEEDS_TERMINAL = Message("The session picker needs a terminal. Name a session: --session NAME.")
SESSIONS_ALREADY_HERE = Message("Already in that session.")
SESSIONS_SWITCHING = Message("Switching to session {name} in {dir}")
SESSIONS_DIR_GONE = Message("The session's directory is gone: {dir} Resuming in: {cwd}")
SESSIONS_BRANCHED = Message("Branched {parent} at {point} into {name}")

# --- The demo (/demo, js demo) --------------------------------------

# A group's heading, a section's under it, and the label over one sample.
DEMO_GROUP = Message("━━ {group} ━━ {about}", banner=False)
DEMO_SECTION = Message("── {title}", banner=False)
DEMO_ITEM = Message("{label}", banner=False)
DEMO_HINT = Message("PgUp/PgDn page, ^O unfolds, a group name shows one group, all shows every group, "
                    "q closes. /fset and /set redraw it.")
DEMO_UNKNOWN_GROUP = Message("No demo group {group}. Groups: {groups}")
DEMO_OPT_GROUPS = Message("The groups to draw, in the demo's order; all of them by default: {groups}.")
DEMO_OPT_OUTPUT = Message("Write it to FILE with its colours kept, whatever FILE is; - is stdout.")
DEMO_OPT_WIDTH = Message("Draw it N columns wide; the terminal's width by default.")
DEMO_OPT_THEME = Message("Draw it in theme NAME, as fset THEME NAME would.")
DEMO_WROTE = Message("Demo written to {path}: {lines} lines. less -R shows its colours.")
DEMO_WINDOW = Message("the demo", banner=False)
DEMO_WINDOW_SHOWS = Message("showing {groups}", banner=False)
DEMO_ABOUT_CONVERSATION = Message("a user line, an answer in every Markdown element, reasoning, steering",
                                  banner=False)
DEMO_ABOUT_TOOLS = Message("every tool at each TOOLS_DISPLAY level, each state, folds, diffs, the kernel",
                           banner=False)
DEMO_ABOUT_NOTICES = Message("every *** line: subagents, compaction, retries, usage, then every message",
                             banner=False)
DEMO_ABOUT_CHROME = Message("the status bar, a split screen, the window list, keys and help, the agents pane, "
                            "the spinner, the pickers",
                            banner=False)
DEMO_ABOUT_COLORS = Message("each COLOR_* entry and palette slot drawn in itself, the display settings",
                            banner=False)
DEMO_USER = Message("user lines", banner=False)
DEMO_ANSWER = Message("an answer, MARKDOWN on", banner=False)
DEMO_ANSWER_PLAIN = Message("an answer, MARKDOWN off", banner=False)
DEMO_REASONING = Message("reasoning at REASONING_DISPLAY {level}", banner=False)
DEMO_STEERED = Message("a line typed during a turn, steering it", banner=False)
DEMO_TOOLS_EVERY = Message("every tool at TOOLS_DISPLAY {level}", banner=False)
DEMO_TOOLS_STATES = Message("each state at TOOLS_DISPLAY {level}", banner=False)
DEMO_TOOLS_QUIET = Message("quiet calls folded to one row a tool, at TOOLS_DISPLAY 1", banner=False)
DEMO_TOOLS_LONG = Message("a long result folded, at TOOLS_DISPLAY {level}", banner=False)
DEMO_TOOLS_NONE = Message("TOOLS_DISPLAY 0 draws no exchange at all.", banner=False)
DEMO_KERNEL = Message("the kernel at KERNEL_VERBOSITY {verbosity}", banner=False)
DEMO_STATE_LIVE = Message("running, its output live", banner=False)
DEMO_STATE_OK = Message("ok", banner=False)
DEMO_STATE_NO = Message("an answer of no: the command worked and its exit says no", banner=False)
DEMO_STATE_FAILED = Message("failed", banner=False)
DEMO_STATE_TRIES = Message("failed, with tries left", banner=False)
DEMO_STATE_CANCELLED = Message("cancelled: the turn interrupted, its command killed", banner=False)
DEMO_STATE_REFUSED = Message("refused before running", banner=False)
DEMO_STATE_TIMED_OUT = Message("timed out", banner=False)
DEMO_STATE_HANDLE = Message("still running: a handle back", banner=False)
DEMO_STATE_MALFORMED = Message("arguments that are not JSON", banner=False)
DEMO_STATE_IMAGE = Message("an image result", banner=False)
DEMO_STATE_AGENT = Message("a subagent call still running", banner=False)
DEMO_KINDS = Message("*** lines: info, warning, error", banner=False)
DEMO_RUN_LINE = Message("the run line", banner=False)
DEMO_SUBAGENTS = Message("subagents starting and ending", banner=False)
DEMO_SUBAGENT_ONE = Message("one subagent, in a window", banner=False)
DEMO_SUBAGENT_FAN_OUT = Message("a fan-out of three: only the first to find no window free says so", banner=False)
DEMO_SUBAGENT_NESTED = Message("a subagent a subagent started, named by its run's path", banner=False)
DEMO_SUBAGENT_ENDS = Message("their ends: ok, error, cancelled, one that made no model call", banner=False)
DEMO_COMPACTION = Message("compaction", banner=False)
DEMO_NETWORK = Message("retries and the network", banner=False)
DEMO_NET_LEVEL = Message("lines NET_DISPLAY {level} and up shows", banner=False)
DEMO_RETRIES = Message("retries, a repeated outage folded into one line, a recovery", banner=False)
DEMO_USAGE = Message("usage", banner=False)
DEMO_CONTINUE = Message("the Continue and Resume lines", banner=False)
DEMO_BACKGROUND = Message("a background task's result arriving", banner=False)
DEMO_ENTRIES = Message("message format samples: {section}", banner=False)
DEMO_STATUS = Message("the status bar and the input line", banner=False)
DEMO_BAR_IDLE = Message("idle", banner=False)
DEMO_BAR_TURN = Message("a turn streaming", banner=False)
DEMO_BAR_TOOL = Message("tools running", banner=False)
DEMO_BAR_COMPACTING = Message("compacting", banner=False)
DEMO_BAR_FIRST_BYTE = Message("waiting for the first byte", banner=False)
DEMO_BAR_RETRY = Message("waiting to retry", banner=False)
DEMO_BAR_WINDOWS = Message("in window 2, window 3 with output not seen", banner=False)
DEMO_BAR_WARM = Message("idle, the cache kept warm, a session spend", banner=False)
DEMO_BAR_NARROW = Message("too narrow for every field", banner=False)
DEMO_SPINNER = Message("the spinner, SPINNER_FRAMES", banner=False)
DEMO_SPLIT = Message("a split screen: five windows, two on screen", banner=False)
DEMO_WINDOW_LIST = Message("/window list: the tree of who started whom", banner=False)
DEMO_WINDOW_CLOSED = Message("/window closed", banner=False)
DEMO_WINDOW_KEYS = Message("/window keys", banner=False)
DEMO_WINDOW_HELP = Message("/window help, and /window help OP", banner=False)
DEMO_AGENTS = Message("the agents pane, /agents: the subagent tree", banner=False)
DEMO_AGENTS_HELP = Message("the agents pane with its keys, ?", banner=False)
DEMO_PICKER_SKILLS = Message("the skill picker, /skills", banner=False)
DEMO_PICKER_MODELS = Message("the model picker, /pick-model", banner=False)
DEMO_THEME = Message("THEME {theme}  CODE_STYLE {style}  HOST_COLOR {host}", banner=False)
DEMO_ROLES = Message("COLOR_* entries", banner=False)
DEMO_PALETTE = Message("palette slots", banner=False)
DEMO_UNSET = Message("the terminal's own", banner=False)
DEMO_SETTINGS = Message("the display settings this is drawn under", banner=False)

# --- The commit helper ---------------------------------------------------------

# `python -m js.commit_helper` prints these with .text(): the commit agent reads
# its output through a shell and its survey goes into the agent's prompt, so no
# colour or slot is added.
COMMIT_HELPER_HELP = Message(
    "Usage: python3 -m js.commit_helper [-C DIR|--repo DIR] <command>\n"
    "\n"
    "  survey\n"
    "      Branch, porcelain status, staged and unstaged text diffs with every hunk\n"
    "      numbered per file, untracked files and recent log.\n"
    "  stage <file> <hunks|all>\n"
    "      Stage the named unstaged hunks of one tracked file, such as 1,3, or all of it.\n"
    "      An untracked file takes only `stage <file> all`.\n"
    "  commit <message-file> [--amend]\n"
    "      Commit the staged changes with the message read from a file.", banner=False)
COMMIT_HELPER_USAGE = Message("Usage: python3 -m js.commit_helper {usage}", banner=False)
GIT_NOT_A_REPO = Message("Not a git repository: {repo}")
GIT_FAILED = Message("Git failed in {repo}: git {argv}: {detail}")
GIT_EXIT = Message("exit {code}")
SURVEY_HEADING = Message("=== Survey: {repo} ===", banner=False)
SURVEY_BRANCH = Message("Branch: {branch}", banner=False)
SURVEY_DETACHED = Message("Detached HEAD at {sha}")
SURVEY_NO_COMMITS = Message("No commits yet")
SURVEY_STATUS = Message("-- Status --", banner=False)
SURVEY_STATUS_ROW = Message("{xy} {path}", banner=False)
SURVEY_CLEAN = Message("Clean tree. Nothing to commit.", banner=False)
SURVEY_STAGED = Message(
    "\n-- Staged diff. Already staged: review before commit. These hunk numbers do not address `stage`. --",
    banner=False)
SURVEY_UNSTAGED = Message(
    "\n-- Unstaged diff. Hunks are numbered per file: `stage <file> <n[,n]|all>` --", banner=False)
SURVEY_FILE = Message("\n### {path}: {hunks}", banner=False)
SURVEY_NO_TEXT_HUNKS = Message(
    "No text hunks. A binary, rename or mode change: stage the whole file.", banner=False)
SURVEY_HUNK = Message("  --- Hunk {index}: {header}", banner=False)
SURVEY_NONE = Message("None.", banner=False)
SURVEY_UNTRACKED = Message("\n-- Untracked --", banner=False)
SURVEY_UNTRACKED_ROW = Message("?? {path}  New file. `stage {path} all` adds it whole.", banner=False)
SURVEY_LOG = Message("\n-- Recent log --", banner=False)
SURVEY_NO_HISTORY = Message("No history.", banner=False)
STAGED_WHOLE = Message("Staged whole file: {path}")
STAGED_HUNKS = Message("Staged {path}: hunks {hunks} of {total}")
STAGE_NO_CHANGES = Message("{path} has no pending changes.")
STAGE_UNTRACKED = Message(
    "{path} is untracked. Use `stage {path} all`. Hunk specs work only for tracked text diffs.")
STAGE_BAD_SPEC = Message("Hunks must be comma-separated numbers or all. Got {spec!r}.")
STAGE_NO_HUNKS = Message(
    "No unstaged text hunks (a binary, rename or mode change, or already staged); "
    "use `stage {path} all`. File: {path}")
STAGE_OUT_OF_RANGE = Message("Hunks {bad} out of range. {path} has {count}.")
STAGE_APPLY_FAILED = Message("{detail}\nFallback: `stage {path} all`")
GIT_APPLY_FAILED = Message("git apply failed")
MESSAGE_FILE_UNREADABLE = Message("Message file not read: {error}")
MESSAGE_FILE_EMPTY = Message("Commit message file is empty: {path}")
COMMITTED = Message("Committed.")

# --- /fset ---------------------------------------------------------------------

FSET_UNKNOWN = Message("Unknown /fset entry: {name}. /fset lists them.")
# A refusal of a value for NAME, the reason worded by its own format.
FSET_REFUSED = Message("{name}: {error}")
FSET_NO_THEME = Message("{error}; searched {searched}")
FSET_MARK_MODIFIER = Message("a mark takes no variation selector or skin-tone modifier")
FSET_THEME_NOT_PALETTE = Message("{path}: {name} is not a palette slot's #rrggbb; a theme sets PALETTE_00 to PALETTE_98")
FSET_BAD_CODE = Message("{code!r} is not a format code: a format takes %Cnn, %{{COLOR_NAME}}, %{{*COLOR_NAME}}, %C, %G, %%, $N, $N-, $* and $$")
FSET_BAD_COLOUR_CODE = Message("{code} names no colour entry: %{{NAME}} takes a COLOR_ role, HOST_COLOR or a PALETTE_nn")
FSET_BAD_SLOT = Message("{code} names no palette slot: slots are 00 to 98")
FSET_BAD_HOLE = Message("{hole} names no word this event passes: its words are $0 to ${last}")
FSET_NO_HOLES = Message("{hole} names no word: this event passes none")
FSET_VALUE = Message("{name}: {value}")
FSET_EMPTY = Message("{name}:")


COMPACTING_ROLE = Message("Compacting", banner=False)

# The idle cache keepalive (js/cache_keepalive.py): the role its refreshes
# go out under, the line each one prints and why it stops.
KEEPALIVE_ROLE = Message("Cache keepalive", banner=False)
NET_CACHE_KEEPALIVE = Message("Cache keepalive: read {read} cached tokens, {cost}; next at {next}")
KEEPALIVE_UNPRICED = Message("unpriced", banner=False)
KEEPALIVE_STOPPED = Message("Cache keepalive stopped: {reason}")
KEEPALIVE_WHY_IDLE = Message("idle {idle} after {refreshes} refreshes", banner=False)
KEEPALIVE_WHY_EXPIRED = Message("the cache ran out {seconds}s after its last read, before a refresh went out", banner=False)
KEEPALIVE_WHY_MISSED = Message("a refresh read {read} of {prompt} prompt tokens from the cache", banner=False)
KEEPALIVE_WHY_FAILED = Message("a refresh failed: {error}", banner=False)
KEEPALIVE_WHY_CACHE_OFF = Message("ANTHROPIC_PROMPT_CACHE is off", banner=False)
KEEPALIVE_WHY_NOT_CLAUDE = Message("{model} is not a Claude model", banner=False)
KEEPALIVE_WHY_BUDGET = Message("request uses a fixed thinking budget", banner=False)

CLEARING_OVERFLOW_START = Message("provider overflow; round={round_}; keeping newest {keep_recent} tool results", banner=False)

CLEARING_OVERFLOW_RESULT = Message("cleared {cleared} old tool results; reclaimed {reclaimed} chars", banner=False)

CLEARING_NO_RESULTS = Message("no eligible tool results; summary recovery may follow", banner=False)

CLEARING_BUDGET_START = Message("{value} context budget; keeping newest {keep_recent} tool results", banner=False)

CLEARING_BUDGET_RESULT = Message("cleared {total} old tool results; reclaimed {reclaimed} chars", banner=False)

CLEARING_STILL_OVER_BUDGET = Message("; still over budget", banner=False)

SUMMARY_RESPONSE_INCOMPLETE = Message("summary response incomplete: {value}", banner=False)

SUMMARY_RESPONSE_NO_TEXT = Message("summary response did not contain a completed text summary", banner=False)

COMPACTION_FLIGHT_START = Message("model={compact_model} trigger={value} messages={original_len}", banner=False)

STREAM_IDLE_NO_BYTES = "no response bytes for {seconds:g}s after the first (STREAM_IDLE_TIMEOUT)"
FIRST_BYTE_NONE = "no response byte {seconds:g}s after the request was sent (FIRST_BYTE_TIMEOUT)"
CONNECT_TIMED_OUT = "no connection after {seconds:g}s (CONNECT_TIMEOUT)"

RESPONSES_STREAM_FAILED = Message("OpenAI Responses stream failed", banner=False)

SAMPLING_SAMPLING_MUST_BE_A_NUMBER = Message("sampling.{key} must be a number", banner=False)

SAMPLING_SAMPLING_MUST_BE_A_FINITE_NUMBER = Message("sampling.{key} must be a finite number", banner=False)

SAMPLING_SAMPLING_MUST_BE_AN_INTEGER = Message("sampling.{key} must be an integer", banner=False)

SAMPLING_MUST_BE_A_LIST_OF_STRINGS = Message("sampling.{key} must be a JSON list of strings", banner=False)

EVENT_HANDLER_COMMAND_UNSUPPORTED = Message("unsupported event handler command: {value}", banner=False)

SETTING_SOURCE_LOGIN = Message("login {provider_id}", banner=False)

SETTING_SOURCE_SESSION = Message("session", banner=False)

SETTING_SOURCE_PROVIDER_DEFAULT = Message("provider default", banner=False)

SETTING_SOURCE_ENVIRONMENT_VARIABLE = Message("env {env_var}", banner=False)

SETTING_SOURCE_ENVIRONMENT = Message("env", banner=False)

SETTING_SOURCE_AGENT_SAMPLING = Message("agent sampling", banner=False)

SETTING_SOURCE_LOGIN_LAYER = Message("login {provider_id} {source}", banner=False)

SETTING_SOURCE_UNSET = Message("unset", banner=False)

LOOP_LOOP_EXPECTS_A_POSITIVE_TURN_COUNT_MINUTES = "--loop expects a positive turn count, minutes (M), or hours (H)"

LOOP_ATTEMPTS_EXHAUSTED = Message("STOP: {completed} completed turns after {attempts} attempts.", banner=False)

LOOP_UNLIMITED = "unlimited"

LOOP_ATTEMPT = Message("\n=== js loop attempt {attempts}, completed {completed}/{value} ===", banner=False)

LOOP_CHILD_STOPPED = Message("STOP: the js run exited {code}; {completed} turns completed.", banner=False)

LOOP_CHILD_RETRY = "The js run exited {code}, {failures} of {failure_limit} failures in a row; retrying in {delay}s."

EXCHANGE_CONTROL_WORD = Message("user file {number}: {word}", banner=False)

LOOP_STOPPED = Message("Stopped by ^C; the js run it started has exited.", banner=False)

DIRECTIVE_FENCED_DIRECTIVE_BODY_CARRIES_A_LINE_THE = Message("fenced directive body carries a ``` line; the closing fence is ambiguous, so the directive is not run - indent the nested fence four spaces or split the directives", banner=False)

DIRECTIVE_ = Message("!{{{name}}}: {__name__}: {exc}", banner=False)

DIRECTIVE_UNREADABLE_AS_TEXT = "unreadable as text: {path} ({exc})"

SETTING_VALUE_OFF = Message("off", banner=False)

SETTING_VALUE_ON = Message("on", banner=False)

SETTING_VALUE_UNSET = Message("<unset>", banner=False)

SETTING_VALUE_NONE = Message("<none>", banner=False)

SETTING_VALUE_SECRET = Message("<set>", banner=False)

EVENT_HANDLER_REGISTERED = Message("on {prefix}{event} = {handler}", banner=False)

TOOL_SIZE_BYTES = Message("{count} B", banner=False)

TOOL_SIZE_KILOBYTES = Message("{value:.1f} KB", banner=False)

TOOL_SIZE_MEGABYTES = Message("{value:.1f} MB", banner=False)

COUNT_ONE = Message("{number} {noun}", banner=False)

COUNT_MANY = Message("{number} {noun}s", banner=False)
COUNT_DIRECTORY = Message("{number} directory", banner=False)
COUNT_DIRECTORIES = Message("{number} directories", banner=False)

TOOL_EXIT_CODE = Message("exit {exit_code}", banner=False)

TOOL_LINES_OF_TOTAL = Message("{total} of {value}", banner=False)

TOOL_LINES_SHOWN = Message("{shown} shown", banner=False)

TOOL_BYTE_RANGE = Message("bytes {value}-{value2}", banner=False)

TOOL_LINE_RANGE = Message("lines {value}-{value2}", banner=False)

TOOL_FOLD_COUNT = Message("{value} {value2}", banner=False)

# What a fold row counts, by a tool's `Presentation.fold_noun`: singular, plural.
TOOL_FOLD_NOUNS = {
    "call": ("call", "calls"),
    "file": ("file", "files"),
    "search": ("search", "searches"),
    "page": ("page", "pages"),
    "look": ("look", "looks"),
}

TOOL_LINE_NOUN = Message("line", banner=False)

TOOL_EDIT_NOUN = Message("edit", banner=False)

TOOL_FAILURE_TRIES_LEFT = Message("failed · {left} of {allowed} tries left", banner=False)

STATUS_TOOL_EXTRA = Message(" +{tool_extra}", banner=False)

STATUS_TOOL_ELAPSED = Message("{tool}{extra} {elapsed}s", banner=False)

STATUS_FIRST_BYTE_WAIT = Message("waiting for first byte {waited}", banner=False)
DURATION_SECONDS = Message("{s}s", banner=False)
DURATION_MINUTES = Message("{m}m{s:02d}s", banner=False)
DURATION_HOURS = Message("{h}h{m:02d}m{s:02d}s", banner=False)

STATUS_RETRY = Message("retry {n}/{of} in {seconds:.0f}s", banner=False)

KEY_ACTION_SUBMIT = "Send the input line (emacs mode)."

KEY_ACTION_HISTORY_SEARCH = Message("Search every prompt in the history; pressed again, the next older match.", banner=False)

KEY_ACTION_EX_OPEN = "Open the ex line (vi normal mode)."

KEY_ACTION_EX_RUN = Message("Run the ex line.", banner=False)

KEY_ACTION_EX_CANCEL = Message("Close the ex line without running it.", banner=False)

KEY_ACTION_INTERRUPT = Message("Cancel the running turn and drop queued prompts; with none, clear the line, and pressed again, quit.", banner=False)
KEY_ACTION_CANCEL_TURN = Message("Cancel the running turn from the input line.", banner=False)

KEY_ACTION_EOF = Message("Delete the next character; on an empty line, quit; at the end of a line, pressed twice, quit.", banner=False)

KEY_ACTION_SUSPEND = Message("Suspend js to the shell.", banner=False)

KEY_ACTION_FOLD_TOGGLE = Message("Unfold or fold the marked block: reasoning, a folded tool row or a long result.",
                                 banner=False)

KEY_ACTION_FOLD_PREVIOUS = Message("Move the fold mark to the block above it on screen.", banner=False)

KEY_ACTION_FOLD_NEXT = Message("Move the fold mark to the block below it on screen.", banner=False)

KEY_ACTION_FOLD_ALL = Message("Unfold every block in the window, or fold them all when none is folded.", banner=False)

KEY_ACTION_REDRAW = Message("Redraw the screen.", banner=False)

KEY_ACTION_SCROLL_UP = Message("Scroll the output up a page.", banner=False)

KEY_ACTION_SCROLL_DOWN = Message("Scroll the output down a page.", banner=False)

KEY_ACTION_COMPLETE = Message("Complete the word at the cursor, or cycle completions.", banner=False)

KEY_ACTION_WINDOW = Message("Show window {n}.", banner=False)

KEY_ACTION_WINDOW_FOCUS_NEXT = Message("Focus the next visible pane in the split, wrapping to the top.", banner=False)

KEY_ACTION_WINDOW_NEXT = Message("Show the next window by number.", banner=False)

KEY_ACTION_WINDOW_PREVIOUS = Message("Show the previous window by number.", banner=False)

KEY_ACTION_WINDOW_BACK = Message("Go back to the window that was current before this one.", banner=False)

KEY_ACTION_WINDOW_ACTIVE = Message("Show the next window with output not yet seen.", banner=False)

KEY_ACTION_WINDOW_UP = Message("Show the window of the agent that started this one.", banner=False)

KEY_ACTION_WINDOW_GOTO = Message("Start /window on the input line, to go to a window by number or name.", banner=False)

KEY_ACTION_WINDOW_LIST = Message("List every window and its state.", banner=False)

KEY_ACTION_WINDOW_KEYS = Message("List every window key and /window op.", banner=False)

KEY_ACTION_WINDOW_HIDE = Message("Hide the current window from a split screen.", banner=False)

KEY_ACTION_WINDOW_KILL = Message("Kill the current window and stop what runs in it.", banner=False)
KEY_ACTION_AGENTS = Message("Bring up the agents view, or move between it and the input line.", banner=False)

KEY_CONTROL_PREFIX = Message("Ctrl-", banner=False)

KEY_ESCAPE = Message("Esc", banner=False)

KEY_ALT_PREFIX = Message("Alt-", banner=False)


def describe_keys(sequence: tuple[str, ...]) -> str:
    """A key sequence as the screen names it: `c-o` is Ctrl-O, and Esc then
    one key, which is what a terminal sends for Alt with that key, is Alt-Up
    for `escape up`."""
    def one(key: str) -> str:
        if key.startswith("c-") and len(key) == 3:
            return KEY_CONTROL_PREFIX.words() + key[2:].upper()
        return {"escape": KEY_ESCAPE.words()}.get(key, key)

    if len(sequence) == 2 and sequence[0] == "escape" and sequence[1] != "escape":
        key = sequence[1]
        return KEY_ALT_PREFIX.words() + (key.upper() if len(key) == 1 else key.capitalize())
    return " ".join(one(key) for key in sequence)

PASTE_MARKER_LINES = "[paste #{n} +{lines} lines]"

PASTE_MARKER_CHARACTERS = "[paste #{n} {value} chars]"

IMAGE_PLACEHOLDER = "[image #{n}]"

CONFIG_AGENT_ID_MUST_CONTAIN_ONLY_LETTERS_NUMBERS = "each slash-separated part of an agent id must contain one or more letters, numbers, '_' or '-'"

CONFIG_SESSION_PATH_MUST_BE_AN_EXISTING_JSONL = "session path must be an existing .jsonl file: {session}"

CONFIG_SESSION_IS_COMPACTION_LOG = "{session} is a compaction log, not a chat. Resume its chat with: js --session {chat}"

CONFIG_SESSION_PATH_MUST_BE_INSIDE = "session path must be inside {root}: {session}"

CONFIG_SESSION_PATH_MUST_BE_A_JSONL_FILE = "session path must be a .jsonl file: {session}"

CONFIG_SESSION_MUST_IDENTIFY_AN_EXISTING_JSONL_FILE = "no session matches {session}"

CONFIG_SESSION_PARENT_MUST_BE_A_DIRECTORY = "session parent must be a directory: {session}"

CONFIG_SESSION_PATH_MUST_BE_A_JSONL_FILE_307 = "session path must be a .jsonl file inside {sessions_dir}: {session}"

EXPECTED_SHELL_QUOTED_COMMAND = Message("expected a shell-quoted command: {exc}", banner=False)

EXPECTED_COMMAND = Message("expected a command", banner=False)

SETTING_NOT_A_HEADER_WANT_NAME_VALUE = "not a header (want 'Name: value'): {entry}"

SETTING_EMPTY_KEY = "empty key: {key!r}"

LOGIN_DEFAULT_NOT_NAME_VALUE_WITH_NAME_ONE_OF = "not NAME=value with NAME one of {value}: {entry}"

LOGIN_DEFAULT_ = "{key}: {error}"

LOGIN_STORE_HELD_BY_ANOTHER_PROCESS_FOR_S = "{store} held by another process for {timeout_s:g}s"

LOGIN_STORE_EXISTS_BUT_FAILED_TO_PARSE_AS_TOML = "{path} exists but failed to parse as TOML ({exc}); refusing to overwrite it. Fix or remove the file by hand, then retry."

LOGIN_STORE_MUST_BE_A_STRING_NOT = "{name} must be a string, not {__name__}"

LOGIN_STORE_PROVIDER_ID_MUST_BE_A_NON_EMPTY = "provider_id must be a non-empty string, not {stored_id!r}"

LOGIN_STORE_PROVIDER_HEADERS_MUST_BE_A_TABLE = "provider_headers must be a table"

LOGIN_STORE_DEFAULTS_MUST_BE_A_TABLE = "defaults must be a table"

LOGIN_STORE_MODEL_DEFAULTS_MUST_BE_A_TABLE_OF = "model_defaults must be a table of tables"

LOGIN_STORE_ = "{path}: {exc}"

LOGIN_STORE__911 = "{value}: {exc}"

LOGIN_SHAPE_CHAT_COMPLETIONS = "OpenAI-compatible chat completions"

LOGIN_SHAPE_RESPONSES = "OpenAI Responses-style endpoint"

LOGIN_SHAPE_ANTHROPIC = "Anthropic-compatible endpoint"

LOGIN_SHAPE_PROXY = "CLIProxyAPI / OpenAI-compatible proxy with optional headers"

LOGIN_SOURCE_SAVED = Message("saved", banner=False)

LOGIN_SOURCE_ENVIRONMENT = Message("env", banner=False)

LOGIN_SOURCE_REGISTRY = Message("registry", banner=False)


PROVIDER_ENDPOINT_PROVIDER_HAS_NO_BASE_URL_CONFIGURED_REFUSING = "provider {id!r} has no base URL configured; refusing to fall back to the {sdk!r} SDK default endpoint and credentials. Run `js --login {id2}` or {hint}."

PROVIDER_ENDPOINT_ENV_HINT = Message("set {value}", banner=False)

PROVIDER_ENDPOINT_CONFIGURE_HINT = Message("configure its base URL", banner=False)

ENDPOINT_EMPTY = "empty endpoint URL; expected [wire+]scheme://model[:key]@host/path"

ENDPOINT_BRACKET = "'[' in {spec!r}: the wire goes in the scheme (anthropic+https://...), effort goes in -r"

ENDPOINT_NO_SCHEME = "no scheme in {spec!r}; expected [wire+]scheme://model[:key]@host/path"

ENDPOINT_UNKNOWN_WIRE = "unknown wire {wire!r}+; wires are {wires}"

ENDPOINT_UNKNOWN_SCHEME = "scheme {scheme!r} in {spec!r}; write http:// or https://"

ENDPOINT_EMPTY_AFTER_COLON = "nothing after the last ':' before '@' in {spec!r}"

ENDPOINT_NO_MODEL_BEFORE_AT = "no model before '@' in {spec!r}"

ENDPOINT_NO_HOST = "no host in {spec!r}"

ENDPOINT_NO_MODEL = "no model in {spec!r} and no JS_MODEL; write scheme://model@host/path"

ENDPOINT_ENV_MODEL_DIFFERS = "model {url!r} in the URL, JS_MODEL is {env!r}"

ENDPOINT_ENV_KEY_DIFFERS = "the key in the URL differs from JS_API_KEY"

ENDPOINT_ENV_PROVIDER_DIFFERS = "wire {wire}+ in the URL is provider {provider!r}, JS_PROVIDER is {env!r}"

ENDPOINT_ENV_NO_MODEL = "no model in the URL and JS_MODEL is unset; write scheme://model@host/path"

AGENT_MANIFEST_DUPLICATE_FILE_FOR_EXCHANGE = "duplicate {role} file for exchange {number}: {path}"

AGENT_MANIFEST_INVALID_YAML_MANIFEST_IN = "invalid YAML manifest in {path}: {exc}"

AGENT_MANIFEST_YAML_MANIFEST_IN_MUST_BE_A_MAPPING = "YAML manifest in {path} must be a mapping"

AGENT_MANIFEST_IS_NO_LONGER_READ = "{legacy} is no longer read; {_MIGRATE_HINT}"

AGENT_MANIFEST_FRONTMATTER_IN_IS_NO_LONGER_READ = "frontmatter in {path} is no longer read; {_MIGRATE_HINT}"

AGENT_MANIFEST_FRONTMATTER_IN_IS_MISSING_A_CLOSING = "frontmatter in {path} is missing a closing ---"

AGENT_MANIFEST_INVALID_YAML_FRONTMATTER_IN = "invalid YAML frontmatter in {path}: {exc}"

AGENT_MANIFEST_FRONTMATTER_IN_MUST_BE_A_MAPPING = "frontmatter in {path} must be a mapping"

AGENT_MANIFEST_REASONING_IN_MUST_BE_A_STRING = "reasoning in {path} must be a string"

AGENT_MANIFEST_REASONING_IN = "reasoning in {path}: {error}"

AGENT_MANIFEST_MAX_TOKENS_IN_MUST_BE_AN_INTEGER = "max_tokens in {path} must be an integer"

AGENT_MANIFEST_SAMPLING_FRONTMATTER_IN_MUST_BE_A_MAPPING = "sampling frontmatter in {path} must be a mapping"

AGENT_MANIFEST_UNKNOWN_SAMPLING_KEY_IN_ALLOWED = "unknown sampling key '{key}' (allowed: {value}) in {path}"

AGENT_MANIFEST_SAMPLING_IN_MUST_BE_A_NUMBER = "sampling.{key} in {path} must be a number"

AGENT_MANIFEST_SAMPLING_IN = "sampling.{key} in {path}: {error}"

MODEL_PROFILES_NOT_A_LIST = "{where} must be a list of profiles"

MODEL_PROFILE_NOT_A_MAPPING = "{where} must be a mapping"

MODEL_PROFILE_UNKNOWN_KEYS = "unknown key(s) {keys} in {where}; allowed: {allowed}"

MODEL_PROFILE_MATCH = "match in {where} must be a non-empty string or list of non-empty strings"

MODEL_PROFILE_MODE = "mode in {where} must be one of: {modes}"

MODEL_PROFILE_CORE = "core in {where} must be true or false"

MODEL_PROFILE_PROMPT = "prompt in {where}: {error}"

AGENT_MANIFEST_UNKNOWN_KEY_S_IN_ALLOWED = "unknown key(s) {value} (allowed: {value2}) in {manifest_path}"

CATALOG_EMPTY = "the directory is empty"

CATALOG_NO_PROMPT = "no prompt: js reads prompt text from files named *prompt.md, such as 01-prompt.md"

CATALOG_NO_PROMPT_UNREAD = "no prompt: js reads prompt text from files named *prompt.md; not read: {files}"

CATALOG_PROMPT_EMPTY = "no prompt: {files} holds no text"

CATALOG_LINK_MISSING = "{name} links to {target}, which does not exist"

CATALOG_UNREADABLE = "unreadable: {error}"

CATALOG_MODEL_UNROUTED = "model {model}: {error}"

CATALOG_MODEL_NO_PROVIDER = "model {model} names no provider and none is configured"

CATALOG_MODEL_UNLISTED = "model {model} goes to {provider}, which does not list {model_id}; `js --list-models {provider}` lists what it serves"

CATALOG_MODEL_UNCHECKED = "model {model} not checked: no model list of {provider} is cached; `js --list-models {provider}` fetches it"

CATALOG_TOOL_UNMATCHED = "tool entry {entry} matches no tool"


CATALOG_KIND_WITHOUT_BENCHMARKS = "kind is benchmark, but no *benchmark.md file holds a benchmark"

CATALOG_NETWORK_MOUNT = "links into a network mount, so it is not read"

CATALOG_HEADINGS = Message("NAME KIND LAYER HEALTH DESCRIPTION", banner=False)

CATALOG_HEALTHY = Message("ok", banner=False)

CATALOG_UNHEALTHY = Message("unhealthy", banner=False)

CATALOG_NAMESPACE = Message("{namespace}/ ({count})", banner=False)

CATALOG_SUMMARY = Message(
    "{count} agents: {healthy} ok, {unhealthy} unhealthy, {undescribed} without a description.", banner=False)

CATALOG_NO_MATCH = Message("No agent matches {filter!r}.")

AGENT_MANIFEST_DESCRIPTION_MUST_BE_TEXT = "description in {path} must be text"

AGENT_MANIFEST_UNKNOWN_KIND = "kind {kind!r} in {path} is not one of: {kinds}"


AGENT_MANIFEST_MIGRATION_HINT = "move its settings to agent.yaml beside the prompt (just migrate-agents)"

SKILL_FRONTMATTER_FRONTMATTER_IS_MISSING_A_CLOSING = "frontmatter is missing a closing ---"

SKILL_FRONTMATTER_INVALID_YAML_FRONTMATTER = "invalid YAML frontmatter: {value}"

SKILL_FRONTMATTER_FRONTMATTER_MUST_BE_A_MAPPING = "frontmatter must be a mapping"

SKILL_FRONTMATTER_FRONTMATTER_MUST_BE_A_STRING = "{field} frontmatter must be a string"

SKILL_FRONTMATTER_FRONTMATTER_MUST_BE_TRUE_OR_FALSE = "{field} frontmatter must be true or false"

SKILL_FRONTMATTER_TOOLS_FRONTMATTER_MUST_BE_A_LIST_OF = "tools frontmatter must be a list of strings"

SKILL_FRONTMATTER_TOOLS_FRONTMATTER_MUST_CONTAIN_SAFE_NON_EMPTY = "tools frontmatter must contain safe non-empty strings"

SKILL_FRONTMATTER_TOOLS_FRONTMATTER_CONTAINS_DUPLICATE = "tools frontmatter contains duplicate {tool!r}"

SKILL_FRONTMATTER_PATHS_FRONTMATTER_MUST_BE_A_LIST_OF = "paths frontmatter must be a list of glob strings"

SKILL_FRONTMATTER_UNSAFE_SKILL_NAME = "unsafe skill name {name!r}"

SWARM_SWARM_NAME_MUST_BE_ONE_WORD_OF = "swarm name must be one word of [A-Za-z0-9_.-]: {name!r}"

SWARM_A_MESSAGE_KIND_IS_ONE_WORD_OF = "a message kind is one word of [A-Za-z0-9_.-]: {kind!r}"

SWARM_SENT = Message("sent #{seq}", banner=False)

SWARM_POSTED = Message("posted #{id}", banner=False)

SWARM_ROSTER_YOU = '(you)'

SWARM_ROSTER_SILENT = 'no answer at rollcall since {value}'

SWARM_ROSTER_ASLEEP = Message('asleep', banner=False)

SWARM_ROSTER_WORKING = Message('working', banner=False)

SWARM_ROSTER_EMPTY = '(nobody yet)'

SWARM_BOARD_EMPTY = '(no tasks on the board)'

SWARM_BOARD_TAKEN = 'taken by {holder}'

SWARM_BOARD_DONE = 'done by {holder}'

SWARM_BOARD_ROW = '#{id} [{state}] {title}'

SWARM_BOARD_FROM = ' (from {by})'

SWARM_ROSTER_HOLDS = Message('holds {claims}', banner=False)

SWARM_BOARD_OPEN = Message('open', banner=False)

SWARM_RUN_THE_SPEC_NEEDS_A_ROOT_THE_BUS = "the spec needs a root: the bus directory"

SWARM_RUN_THE_SPEC_NAMES_NO_AGENTS = "the spec names no agents"

SWARM_RUN_AGENT_NAMES_REPEAT = "agent names repeat: {value}"

SWARM_RUN_FAILED = "swarm run: {exc}"

EVENT_HOOK_UNKNOWN_EVENT = "unknown event {event}; the events are {known}"

EVENT_HOOK_ON_NEEDS_A_HANDLER = "on needs a handler"

AGENT_LOCK_ANOTHER_LOCK_RUN_OF_AGENT_IS_RUNNING = "another --lock run of agent {agent_id!r} is running ({path})"

JAIL_SETTING_EMPTY_BIND = "empty bind: {spec!r}"

JAIL_SETTING_BIND_PATH_MUST_BE_ABSOLUTE_OR_START = "bind path must be absolute or start with ~: {spec!r}"

JAIL_SETTING_JAIL_BIND_IS_A_JSON_LIST_OF = "JAIL_BIND is a JSON list of \"path[:rw]\" strings"

JAIL_SETTING_HIDE_PATH_MUST_BE_ABSOLUTE_OR_START = "hide path must be absolute or start with ~: {spec!r}"

JAIL_SETTING_JAIL_HIDE_IS_A_JSON_LIST_OF = "JAIL_HIDE is a JSON list of path strings"

JAIL_SETTING_C_TARGET_IS_NOT_A_DIRECTORY = "-C target is not a directory: {directory}"

JAIL_SETTING_C_IS_NOT_A_JAIL_NAME_A = "-C / is not a jail; name a directory"

JAIL_SETTING_C_RUNS_TOOLS_UNDER_BUBBLEWRAP_AND_BWRAP = "-C runs tools under bubblewrap, and bwrap is not on PATH; install bubblewrap"

JAIL_SETTING_C_IS_INSIDE_A_PATH_HIDDEN_IN = "-C {directory} is inside {inside}, a path hidden in the jail (JAIL_HIDE)"

JAIL_SETTING_C_BUBBLEWRAP_CANNOT_START_A_JAIL = "-C: bubblewrap cannot start a jail: {failure}"

JAIL_SETTING_C_PRIVATE_DIRECTORY_IS_GONE = "-C: the jail's private directory is gone: {private}"

MCP_CONFIG_DUPLICATE_OBJECT_KEY = "duplicate object key: {key!r}"

MCP_CONFIG_MUST_BE_A_JSON_OBJECT = "{setting} must be a JSON object"

MCP_CONFIG_MUST_BE_AN_OBJECT_OF_STRING_VALUES = "{field} must be an object of string values"

MCP_CONFIG_MUST_BE_A_LIST_OF_NON_EMPTY = "{field} must be a list of non-empty strings"

MCP_CONFIG_MCP_SERVERS_MUST_BE_A_JSON_OBJECT = "MCP_SERVERS must be a JSON object"

MCP_CONFIG_MCP_SERVER_NAMES_MUST_BE_NON_EMPTY = "mcp server names must be non-empty strings"

MCP_CONFIG_MCP_SERVER_NAME_HAS_NO_USABLE_CHARACTERS = "mcp server name {name!r} has no usable characters"

MCP_CONFIG_MCP_SERVER_NAMES_AND_NORMALIZE_TO_THE = "mcp server names {previous!r} and {name!r} normalize to the same name"

MCP_CONFIG_MCP_SERVER_MUST_BE_AN_OBJECT = "mcp server {name!r} must be an object"

MCP_CONFIG_MCP_SERVER_HAS_UNKNOWN_FIELD = "mcp server {name!r} has unknown field {value!r}"

MCP_CONFIG_MCP_SERVER_LOAD_MUST_BE = "mcp server {name!r}.load must be \"eager\", \"lazy\" or \"off\""

MCP_CONFIG_MCP_SERVER_ENABLED_IS_LOAD = "mcp server {name!r} has the old on/off field, which \"load\" replaced: write \"load\": \"off\" to turn it off, \"lazy\" or \"eager\" to keep it on"

MCP_CONFIG_MCP_SERVER_REQUIRES_EXACTLY_ONE_OF_COMMAND = "mcp server {name!r} requires exactly one of command or url"

MCP_CONFIG_MCP_SERVER_COMMAND_MUST_BE_A_NON = "mcp server {name!r}.command must be a non-empty string"

MCP_CONFIG_MCP_SERVER_HEADERS_IS_ONLY_VALID_WITH = "mcp server {name!r}.headers is only valid with url"

MCP_CONFIG_MCP_SERVER_URL_MUST_BE_A_NON = "mcp server {name!r}.url must be a non-empty string"

MCP_CONFIG_MCP_SERVER_URL_IS_INVALID = "mcp server {name!r}.url is invalid"

MCP_CONFIG_MCP_SERVER_URL_MUST_USE_HTTP_OR = "mcp server {name!r}.url must use http or https"

MCP_CONFIG_MCP_SERVER_URL_MUST_NOT_CONTAIN_USERINFO = "mcp server {name!r}.url must not contain userinfo"

MCP_CONFIG_MCP_SERVER_STDIO_FIELDS_REQUIRE_COMMAND = "mcp server {name!r} stdio fields require command"

MCP_CONFIG_MCP_TIMEOUT_MUST_BE_A_POSITIVE_NUMBER = "MCP_TIMEOUT must be a positive number, got {value!r}"

# Every entry by name; each knows its own, for its /fset format.
ENTRIES: dict[str, Message] = {name: value for name, value in globals().items() if isinstance(value, Message)}
for _name, _entry in ENTRIES.items():
    object.__setattr__(_entry, "name", _name)
