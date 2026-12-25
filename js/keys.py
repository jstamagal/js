"""Named key actions for the REPL input and the keys file that remaps them.

The keys file (`KEYBINDS_FILE`, unset = ~/.js/etc/keybindings) is jsrc:

    bind c-f history_search      # c-f runs history_search too
    bind escape r redraw         # Alt-R, which a terminal sends as Esc and r
    unbind c-z                   # c-z does nothing js-specific

`bind KEY... ACTION` takes the keys off every other action that can fire in the
same place. Key names are prompt_toolkit's. A bad line is reported and skipped.
"""

from __future__ import annotations

import itertools
from dataclasses import dataclass
from pathlib import Path

from prompt_toolkit.keys import KEY_ALIASES, Keys
from prompt_toolkit.search import SearchDirection

from . import jsrc_line, messages as msgs, paths, settings as _settings

KeySequence = tuple[str, ...]
Keymap = dict[str, tuple[KeySequence, ...]]


class FileKeymap(Keymap):
    """``named``: the sequences the lines of the file are about."""
    named: tuple[KeySequence, ...] = ()


# Where an action can fire. Screen actions work whatever has the focus; input
# and ex actions can share keys.
SCREEN, INPUT, EX = "screen", "input", "ex"


@dataclass(frozen=True)
class Action:
    name: str
    context: str
    keys: tuple[KeySequence, ...]

    def doc(self) -> str:
        """What it does, for the actions in `WINDOW_KEYS`."""
        name, _, number = self.name.rpartition("_")
        if number.isdecimal():
            return msgs.KEY_ACTION_WINDOW.words(n=number)
        return getattr(msgs, f"KEY_ACTION_{self.name.upper()}").words()


ACTIONS: tuple[Action, ...] = (
    Action("submit", INPUT, (("enter",),)),
    Action("history_search", INPUT, (("c-r",),)),
    Action("ex_open", INPUT, ((":",),)),
    Action("ex_run", EX, (("enter",),)),
    Action("ex_cancel", EX, (("escape",),)),
    Action("interrupt", SCREEN, (("c-c",),)),
    Action("cancel_turn", INPUT, (("escape",),)),
    Action("eof", SCREEN, (("c-d",),)),
    Action("suspend", SCREEN, (("c-z",),)),
    Action("fold_toggle", SCREEN, (("c-o",),)),
    Action("fold_previous", SCREEN, (("escape", "up"),)),
    Action("fold_next", SCREEN, (("escape", "down"),)),
    Action("fold_all", SCREEN, (("escape", "o"),)),
    Action("redraw", SCREEN, (("c-l",),)),
    Action("scroll_up", SCREEN, (("pageup",),)),
    Action("scroll_down", SCREEN, (("pagedown",),)),
    Action("scroll_half_up", SCREEN, (("escape", "pageup"),)),
    Action("scroll_half_down", SCREEN, (("escape", "pagedown"),)),
    Action("scroll_line_up", SCREEN, (("c-up",),)),
    Action("scroll_line_down", SCREEN, (("c-down",),)),
    Action("scroll_reply", SCREEN, (("escape", "home"),)),
    Action("complete", SCREEN, (("tab",),)),
    # Window chords start with Ctrl-W; on its own it still deletes a word.
    *(Action(f"window_{n}", SCREEN, (("c-w", str(n)),)) for n in range(1, 10)),
    Action("window_focus_next", SCREEN, (("c-w", "w"), ("c-w", "c-w"))),
    Action("window_next", SCREEN, (("c-w", "n"),)),
    Action("window_previous", SCREEN, (("c-w", "p"),)),
    Action("window_back", SCREEN, (("c-w", "b"),)),
    Action("window_active", SCREEN, (("c-w", "+"),)),
    Action("window_up", SCREEN, (("c-w", "u"),)),
    Action("window_goto", SCREEN, (("c-w", "g"),)),
    Action("window_list", SCREEN, (("c-w", "l"),)),
    Action("window_keys", SCREEN, (("c-w", "?"),)),
    Action("window_hide", SCREEN, (("c-w", "h"),)),
    Action("window_kill", SCREEN, (("c-w", "k"),)),
    Action("agents", SCREEN, (("c-w", "a"),)),
)
ACTION_BY_NAME: dict[str, Action] = {action.name: action for action in ACTIONS}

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
    value = _settings.knob(settings, "KEYBINDS_FILE")
    return Path(value).expanduser() if value else paths.keybindings_file()


def default_keymap() -> Keymap:
    return {action.name: action.keys for action in ACTIONS}


def _canonical(key: str) -> str:
    return " " if key == "space" else KEY_ALIASES.get(key, key)


def _has(sequences: tuple[KeySequence, ...], sequence: KeySequence) -> bool:
    return [*map(_canonical, sequence)] in [[*map(_canonical, bound)] for bound in sequences]


def action_for(keymap: Keymap, key: str | KeySequence) -> str | None:
    """The action bound to a picker key or sequence; None for search text."""
    sequence = (key,) if isinstance(key, str) else key
    return next((action for action, sequences in keymap.items() if _has(sequences, sequence)), None)


def bind(keymap: Keymap, sequence: KeySequence, action: str | None) -> Keymap:
    """``keymap`` with ``sequence`` added to ``action`` and taken off every
    other one that can fire in the same place; with None, off every action."""
    place = ACTION_BY_NAME[action].context if action else SCREEN
    result: Keymap = {}
    for name, sequences in keymap.items():
        if name != action and (place in (SCREEN, ACTION_BY_NAME[name].context) or ACTION_BY_NAME[name].context == SCREEN):
            sequences = tuple(bound for bound in sequences if not _has((bound,), sequence))
        result[name] = sequences
    if action and not _has(result[action], sequence):
        result[action] += (sequence,)
    return result


def parse(text: str, path: Path | str) -> tuple[Keymap, list[str]]:
    """The defaults changed by a keys file's ``text``, and one error for each
    line that did not apply."""
    keymap, named = default_keymap(), []
    errors: list[str] = []
    for lineno, line in enumerate(text.splitlines(), 1):
        if (parsed := jsrc_line.split_command(line)) is None:
            continue
        verb, arg = parsed
        # A first word `#` is the # key; after another word it starts a comment.
        words = arg.split()
        words = words[:1] + list(itertools.takewhile(lambda word: not word.startswith("#"), words[1:]))
        action = words.pop() if verb == "bind" and len(words) > 1 else None
        if verb not in ("bind", "unbind"):
            error = msgs.KEYS_UNKNOWN_VERB.said(verb=verb)
        elif verb == "bind" and action is None:
            error = msgs.KEYS_BIND_USAGE.said()
        elif not words:
            error = msgs.KEYS_UNBIND_USAGE.said()
        elif action and action not in ACTION_BY_NAME:
            error = msgs.KEYS_UNKNOWN_ACTION.said(action=action)
        elif bad := [key for key in words if _canonical(key) not in _KEY_NAMES and len(_canonical(key)) != 1]:
            error = msgs.KEYS_BAD_KEY.said(key=bad[0])
        else:
            keymap = bind(keymap, tuple(words), action)
            named.append(tuple(words))
            continue
        errors.append(msgs.SCRIPT_LINE_FAILED.said(path=path, lineno=lineno, error=error))
    keymap = FileKeymap(keymap)
    keymap.named = tuple(named)
    return keymap, errors


def load(path: Path) -> tuple[Keymap, list[str]]:
    try:
        return parse(path.read_text(encoding="utf-8"), path)
    except FileNotFoundError:
        return default_keymap(), []
    except (OSError, UnicodeError) as exc:
        return default_keymap(), [msgs.KEYS_UNREADABLE.said(path=path, error=exc)]


def history_search(event) -> None:
    from prompt_toolkit import search

    if event.app.layout.is_searching:
        search.do_incremental_search(SearchDirection.BACKWARD, count=event.arg)
    else:
        search.start_search(direction=SearchDirection.BACKWARD)
