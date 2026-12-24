"""Named key actions for the REPL input and the keys file that remaps them.

The keys file (`KEYBINDS_FILE`, unset = ~/.js/etc/keybindings) is a script in jsrc's
grammar, one command per line; blank lines and `#` comments, whole-line or
after the last word, are skipped:

    bind c-f history_search      # c-f runs history_search too
    bind escape r redraw         # Alt-R, which a terminal sends as Esc and r
    unbind c-z                   # c-z does nothing js-specific

`bind KEY... ACTION` adds the key sequence to ACTION and takes it off every
other action that can fire in the same place. `unbind KEY...` takes it off
every action. Key names are prompt_toolkit's: `c-r`, `escape`, `enter`,
`tab`, `pageup`, `f5`, `space`, or one character. A bad line is reported as
one `path:line: error` line and skipped; the rest of the file still applies.
"""

from __future__ import annotations

import functools
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from prompt_toolkit.keys import KEY_ALIASES, Keys
from prompt_toolkit.search import SearchDirection

from . import jsrc_line, messages as msgs, paths, settings as _settings

KeySequence = tuple[str, ...]
Keymap = dict[str, tuple[KeySequence, ...]]

# Where an action can fire. "screen" actions fire anywhere on the screen, so
# they share keys with nothing; "input" and "ex" never have focus together.
SCREEN, INPUT, EX = "screen", "input", "ex"


@dataclass(frozen=True)
class Action:
    name: str
    context: str
    keys: tuple[KeySequence, ...]  # the default bindings
    doc: Callable[[], str]  # what it does, worded when it is shown


ACTIONS: tuple[Action, ...] = (
    Action("submit", INPUT, (("enter",),), msgs.KEY_ACTION_SUBMIT.format),
    Action("history_search", INPUT, (("c-r",),),
           msgs.KEY_ACTION_HISTORY_SEARCH.words),
    Action("ex_open", INPUT, ((":",),), msgs.KEY_ACTION_EX_OPEN.format),
    Action("ex_run", EX, (("enter",),), msgs.KEY_ACTION_EX_RUN.words),
    Action("ex_cancel", EX, (("escape",),), msgs.KEY_ACTION_EX_CANCEL.words),
    Action("interrupt", SCREEN, (("c-c",),), msgs.KEY_ACTION_INTERRUPT.words),
    Action("cancel_turn", INPUT, (("escape",),), msgs.KEY_ACTION_CANCEL_TURN.words),
    Action("eof", SCREEN, (("c-d",),), msgs.KEY_ACTION_EOF.words),
    Action("suspend", SCREEN, (("c-z",),), msgs.KEY_ACTION_SUSPEND.words),
    # The fold keys: one block, the mark moved up or down, every block.
    Action("fold_toggle", SCREEN, (("c-o",),), msgs.KEY_ACTION_FOLD_TOGGLE.words),
    Action("fold_previous", SCREEN, (("escape", "up"),), msgs.KEY_ACTION_FOLD_PREVIOUS.words),
    Action("fold_next", SCREEN, (("escape", "down"),), msgs.KEY_ACTION_FOLD_NEXT.words),
    Action("fold_all", SCREEN, (("escape", "o"),), msgs.KEY_ACTION_FOLD_ALL.words),
    Action("redraw", SCREEN, (("c-l",),), msgs.KEY_ACTION_REDRAW.words),
    Action("scroll_up", SCREEN, (("pageup",),), msgs.KEY_ACTION_SCROLL_UP.words),
    Action("scroll_down", SCREEN, (("pagedown",),), msgs.KEY_ACTION_SCROLL_DOWN.words),
    Action("scroll_half_up", SCREEN, (("escape", "pageup"),), msgs.KEY_ACTION_SCROLL_HALF_UP.words),
    Action("scroll_half_down", SCREEN, (("escape", "pagedown"),), msgs.KEY_ACTION_SCROLL_HALF_DOWN.words),
    Action("scroll_line_up", SCREEN, (("c-up",),), msgs.KEY_ACTION_SCROLL_LINE_UP.words),
    Action("scroll_line_down", SCREEN, (("c-down",),), msgs.KEY_ACTION_SCROLL_LINE_DOWN.words),
    Action("scroll_reply", SCREEN, (("escape", "home"),), msgs.KEY_ACTION_SCROLL_REPLY.words),
    Action("complete", SCREEN, (("tab",),), msgs.KEY_ACTION_COMPLETE.words),
    # Window chords start with Ctrl-W; on its own it still deletes a word.
    *(Action(f"window_{n}", SCREEN, (("c-w", str(n)),), functools.partial(msgs.KEY_ACTION_WINDOW.words, n=n))
      for n in range(1, 10)),
    Action("window_focus_next", SCREEN, (("c-w", "w"), ("c-w", "c-w")), msgs.KEY_ACTION_WINDOW_FOCUS_NEXT.words),
    Action("window_next", SCREEN, (("c-w", "n"),), msgs.KEY_ACTION_WINDOW_NEXT.words),
    Action("window_previous", SCREEN, (("c-w", "p"),), msgs.KEY_ACTION_WINDOW_PREVIOUS.words),
    Action("window_back", SCREEN, (("c-w", "b"),), msgs.KEY_ACTION_WINDOW_BACK.words),
    Action("window_active", SCREEN, (("c-w", "+"),), msgs.KEY_ACTION_WINDOW_ACTIVE.words),
    Action("window_up", SCREEN, (("c-w", "u"),), msgs.KEY_ACTION_WINDOW_UP.words),
    Action("window_goto", SCREEN, (("c-w", "g"),), msgs.KEY_ACTION_WINDOW_GOTO.words),
    Action("window_list", SCREEN, (("c-w", "l"),), msgs.KEY_ACTION_WINDOW_LIST.words),
    Action("window_keys", SCREEN, (("c-w", "?"),), msgs.KEY_ACTION_WINDOW_KEYS.words),
    Action("window_hide", SCREEN, (("c-w", "h"),), msgs.KEY_ACTION_WINDOW_HIDE.words),
    Action("window_kill", SCREEN, (("c-w", "k"),), msgs.KEY_ACTION_WINDOW_KILL.words),
    Action("agents", SCREEN, (("c-w", "a"),), msgs.KEY_ACTION_AGENTS.words),
)
ACTION_BY_NAME: dict[str, Action] = {action.name: action for action in ACTIONS}

# The keys `/window keys` lists: every window_* action, the agents pane's
# key, then the keys that act on the window on screen.
WINDOW_KEYS: tuple[str, ...] = (
    *(action.name for action in ACTIONS if action.name.startswith("window_")),
    "agents", "interrupt", "scroll_up", "scroll_down", "scroll_half_up", "scroll_half_down",
    "scroll_line_up", "scroll_line_down", "scroll_reply",
    "fold_toggle", "fold_previous", "fold_next", "fold_all",
)

# prompt_toolkit's pseudo-keys (`<any>`, `<sigint>`, `<bracketed-paste>`, ...) are
# not keys a person presses; `bind <any> redraw` would fire on every keypress.
_KEY_NAMES = frozenset(key.value for key in Keys if not key.value.startswith("<"))


def keys_file(settings: dict | None) -> Path:
    """The keys file `KEYBINDS_FILE` names, or ~/.js/etc/keybindings when it is unset."""

    value = _settings.knob(settings, "KEYBINDS_FILE")
    return Path(value).expanduser() if value else paths.keybindings_file()


def default_keymap() -> Keymap:
    return {action.name: action.keys for action in ACTIONS}



def action_for(keymap: Keymap, key: str | KeySequence) -> str | None:
    """The action bound to a picker key or sequence; None for search text."""
    sequence = (key,) if isinstance(key, str) else key
    return next((action for action, sequences in keymap.items()
                 if any(_same(sequence, bound) for bound in sequences)), None)

def _canonical(key: str) -> str:
    key = KEY_ALIASES.get(key, key)
    return " " if key == "space" else key


def key_error(key: str) -> str | None:
    """Why ``key`` is not a prompt_toolkit key name, or None when it is one."""
    canonical = _canonical(key)
    if canonical in _KEY_NAMES or len(canonical) == 1:
        return None
    return msgs.KEYS_BAD_KEY.said(key=key)


def _same(a: KeySequence, b: KeySequence) -> bool:
    return tuple(map(_canonical, a)) == tuple(map(_canonical, b))


def _overlaps(a: str, b: str) -> bool:
    return a == b or SCREEN in (a, b)


def bind(keymap: Keymap, sequence: KeySequence, action: str) -> Keymap:
    """``keymap`` with ``sequence`` added to ``action`` and taken off every
    other action that can fire in the same place."""
    context = ACTION_BY_NAME[action].context
    result: Keymap = {}
    for name, sequences in keymap.items():
        if name != action and _overlaps(ACTION_BY_NAME[name].context, context):
            sequences = tuple(seq for seq in sequences if not _same(seq, sequence))
        result[name] = sequences
    if not any(_same(seq, sequence) for seq in result[action]):
        result[action] = (*result[action], sequence)
    return result


def unbind(keymap: Keymap, sequence: KeySequence) -> Keymap:
    """``keymap`` with ``sequence`` taken off every action."""
    return {name: tuple(seq for seq in sequences if not _same(seq, sequence))
            for name, sequences in keymap.items()}


def apply_line(keymap: Keymap, line: str) -> tuple[Keymap, str | None]:
    """One keys-file line applied to ``keymap``: ``(keymap, error)``. A line
    with an error leaves the keymap as it was."""
    parsed = jsrc_line.split_command(line)
    if parsed is None:
        return keymap, None
    verb, arg = parsed
    # Words are split on whitespace and never quoted, so a `#` word after at
    # least one other word starts the trailing comment; a key that is a lone
    # quote stays a key, and a first word `#` is the # key.
    words = arg.split()
    for index, word in enumerate(words[1:], start=1):
        if word.startswith("#"):
            words = words[:index]
            break
    if verb == "bind":
        if len(words) < 2:
            return keymap, msgs.KEYS_BIND_USAGE.said()
        *sequence, action = words
        if action not in ACTION_BY_NAME:
            return keymap, msgs.KEYS_UNKNOWN_ACTION.said(action=action)
    elif verb == "unbind":
        if not words:
            return keymap, msgs.KEYS_UNBIND_USAGE.said()
        sequence, action = words, None
    else:
        return keymap, msgs.KEYS_UNKNOWN_VERB.said(verb=verb)
    for key in sequence:
        if (error := key_error(key)) is not None:
            return keymap, error
    if action is None:
        return unbind(keymap, tuple(sequence)), None
    return bind(keymap, tuple(sequence), action), None


def parse(text: str, path: Path | str) -> tuple[Keymap, list[str]]:
    """The keymap a keys file's ``text`` gives, starting from the defaults, and
    one `path:line: error` line per line that did not apply."""
    keymap = default_keymap()
    errors: list[str] = []
    for lineno, line in enumerate(text.splitlines(), 1):
        keymap, error = apply_line(keymap, line)
        if error is not None:
            errors.append(msgs.SCRIPT_LINE_FAILED.said(path=path, lineno=lineno, error=error))
    return keymap, errors


def load(path: Path) -> tuple[Keymap, list[str]]:
    """The keymap in the keys file at ``path``; the defaults when there is none."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return default_keymap(), []
    except (OSError, UnicodeError) as exc:
        return default_keymap(), [msgs.KEYS_UNREADABLE.said(path=path, error=exc)]
    return parse(text, path)


def history_search(event) -> None:
    """Open the reverse incremental search over the input's history; while it
    is open, move to the next older match."""
    from prompt_toolkit import search

    if event.app.layout.is_searching:
        search.do_incremental_search(SearchDirection.BACKWARD, count=event.arg)
    else:
        search.start_search(direction=SearchDirection.BACKWARD)


