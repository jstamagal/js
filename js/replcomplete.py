"""REPL Tab completion — prefix match, rotating menu. No fuzzyfind.

Routed by where the word under the cursor sits (a port of an ircII `bind ^I`).
First word of the line is always command completion from the command table
(a bare word gets an implicit leading ``/`` — ``comp`` -> ``/compact``). For
every other word, path detection runs FIRST — a token that looks like a path
(``/a/b`` or ``@/a/b``) always wins filesystem completion regardless of which
command it's an argument to — then the command's ``complete`` source decides:

- ``set``    -> setting keys; the word after the key completes the setting's
  choices (`js.setting_choices`), e.g. ``EFFORT``.
- ``fset``   -> /fset entries; the word after the name completes the
  entry's choices, e.g. ``CODE_STYLE`` and ``THEME``.
- ``keys``   -> setting keys.
- ``names``  -> provider ids + saved login names.
- ``events`` -> event names.
- ``path``   -> filesystem.
- none       -> no completion (a command argument never reaches the
  spellchecker).

A first word that is not a command is prose -> spellcheck (backend injected
via ``spell``).

Always PREFIX match (``startswith``), never fuzzy subsequence. Tab-triggered,
rotating menu is configured on the screen, not here.
"""

from __future__ import annotations

import glob
import os
import re
import subprocess
from collections.abc import Callable, Iterable, Mapping

from prompt_toolkit.completion import Completer, Completion

from . import events, fset, setting_choices, spelling

_TRAILING_TOKEN = re.compile(r"\S*$")  # run of non-space chars before the cursor


def _prefix(pool: Iterable[str], token: str) -> list[str]:
    return sorted({c for c in pool if c.startswith(token)})


def value_candidates(key: str, token: str, enums: Mapping | None = None) -> list[str]:
    """The choices of setting `key` (`js.setting_choices`, any case and
    spelling) that `token` starts; from ``enums`` instead when it is given."""
    if enums is not None:
        values = next((found for name, found in enums.items() if spelling.fold(name) == spelling.fold(key)), None)
        return [] if values is None else _prefix(values, token.lower())
    choices = setting_choices.for_setting(key)
    return [] if choices is None else choices.completions(token)


def fset_value_candidates(name: str, token: str) -> list[str]:
    """The choices of /fset entry `name` that `token` starts."""
    choices = setting_choices.for_fset(name)
    return [] if choices is None else choices.completions(token)


def command_candidates(token: str, verbs: Iterable[str], bare_words: Iterable[str] = (), *,
                       command_prefix: str = "/") -> list[str]:
    """First-word completion over the table's verbs. Prefix match; a slashless
    word gets an implicit ``/`` so ``comp`` completes to ``/compact``.
    ``bare_words`` are commands typed without the ``/`` (``exit``); they
    complete as themselves."""
    word = token[len(command_prefix):] if token.startswith(command_prefix) else token
    found = {command_prefix + verb for verb in verbs if verb.startswith(word)}
    found.update(bare for bare in bare_words if bare.startswith(token))
    return sorted(found)


def looks_like_path(token: str) -> bool:
    """A mid-line token is a path if it starts with @ or contains a slash."""
    return token.startswith("@") or "/" in token


def path_candidates(token: str) -> list[str]:
    """Filesystem completion for a path-like token; preserves a leading @."""
    at = token.startswith("@")
    raw = token[1:] if at else token
    base = os.path.expanduser(raw)
    try:
        hits = glob.glob(glob.escape(base) + "*")
    except OSError:
        return []
    prefix = "@" if at else ""
    return [prefix + (h + "/" if os.path.isdir(h) else h) for h in sorted(hits)]


def event_candidates(token: str) -> list[str]:
    suppress = token.startswith("^")
    raw = token[1:] if suppress else token
    prefix = "^" if suppress else ""
    return [prefix + event for event in _prefix(events.CANONICAL_EVENT_NAMES, raw)]


def hunspell_suggest(word: str, *, lang: str | None = None) -> list[str]:
    """Spelling suggestions for one word via ``hunspell -a``. Returns [] for a
    correct word, an empty/non-alpha token, or if hunspell/the dict is missing
    (so the REPL never breaks when ``hunspell-<lang>`` isn't installed)."""
    if not word or not word.isalpha():
        return []
    try:
        proc = subprocess.run(
            ["hunspell", "-a", "-d", lang if lang is not None else fset.setting_value("SPELLCHECK_LANGUAGE")],
            input=word + "\n",
            capture_output=True,
            text=True,
            timeout=float(fset.setting_value("SPELLCHECK_TIMEOUT")),
        )
    except (OSError, subprocess.SubprocessError):
        return []
    # `-a` (ispell pipe) output: '&' line = misspelled with suggestions:
    #   & word N offset: sug1, sug2, ...
    for line in proc.stdout.splitlines():
        if line.startswith("&") and ":" in line:
            return [s.strip() for s in line.split(":", 1)[1].split(",") if s.strip()]
    return []


class JsCompleter(Completer):
    """Routes the cursor word to command / arg / path / spell candidates.

    ``commands`` returns the command table as verb -> argument completion
    source (read per keystroke, so aliases defined mid-session complete);
    ``setting_keys`` is the static setting list; ``fset_names`` the /fset entries; ``names`` returns provider ids
    + saved login names; ``spell`` is an injected ``str -> list[str]``
    suggester; ``bare_words`` are the slashless commands. Keeps this module dependency-free and unit-testable.
    """

    def __init__(
        self,
        commands: Callable[[], Mapping[str, str | None]],
        setting_keys: Iterable[str] = (),
        names: Callable[[], Iterable[str]] | None = None,
        spell: Callable[[str], list[str]] | None = None,
        bare_words: Iterable[str] = (),
        fset_names: Iterable[str] = (),
        path_completion: Callable[[str], list[str] | None] | None = None,
        unknown_arguments: Callable[[str, str], list[str]] | None = None,
        value_enums: Mapping | None = None,
        command_prefix: str = "/",
    ) -> None:
        self._command_prefix = command_prefix
        self._commands = commands
        self._fset_names = tuple(fset_names)
        self._bare_words = tuple(bare_words)
        self._setting_keys = tuple(setting_keys)
        self._names = names
        self._spell = spell
        self._path_completion = path_completion
        self._unknown_arguments = unknown_arguments
        self._value_enums = value_enums

    def candidates(self, text_before_cursor: str) -> tuple[list[str], int]:
        """Pure-ish: (candidate list, token length) for the text left of cursor."""
        token = _TRAILING_TOKEN.search(text_before_cursor).group(0)
        before = text_before_cursor[: len(text_before_cursor) - len(token)]
        table = self._commands()
        if before.strip() == "":  # nothing but whitespace before -> first word
            found = command_candidates(token, table, self._bare_words, command_prefix=self._command_prefix)
            if not found and looks_like_path(token):
                # A line may open with a path (`~/notes.md what is this`).
                found = path_candidates(token)
            return found, len(token)
        words = before.split()
        head = words[0].removeprefix(self._command_prefix).lower()
        paths = (self._path_completion(token) if self._path_completion is not None
                 else path_candidates(token) if looks_like_path(token) else None)
        if paths is not None:
            return paths, len(token)
        if head not in table:
            if self._unknown_arguments is not None:
                return self._unknown_arguments(head, token), len(token)
            return (self._spell(token) if self._spell is not None else []), len(token)
        source = table[head]
        if source == "set" and len(words) >= 2:
            if words[1].startswith("-"):
                return [], len(token)
            return value_candidates(words[1], token, self._value_enums), len(token)
        unset = source in ("set", "fset") and token.startswith("-")
        key_token = token[1:] if unset else token
        prefix = "-" if unset else ""
        if source == "fset" and len(words) >= 2:
            if words[1].startswith("-") or len(words) > 2:
                return [], len(token)
            return fset_value_candidates(words[1], token), len(token)
        if source in ("set", "keys") or source == "fset" and len(words) == 1:
            # `set` and `fset` take a name in any case and spelling. Each match
            # comes in the spelling that continues the prefix (`COLOU` gives
            # `COLOUR_ERROR`), and a lowercase prefix gets it in lowercase, so
            # the part they share can be filled in.
            pool = self._setting_keys if source in ("set", "keys") else self._fset_names
            found = [spelled for name in pool if (spelled := spelling.continuing(name, key_token)) is not None]
            return sorted({prefix + (name.lower() if key_token.islower() else name) for name in found}), len(token)
        if source == "names":
            return _prefix(list(self._names()) if self._names else [], token), len(token)
        if source == "events":
            return event_candidates(token), len(token)
        if source == "path":
            return path_candidates(token), len(token)
        if source == "demo":
            from . import demo

            return _prefix([*demo.GROUPS, demo.ALL], token), len(token)
        return [], len(token)

    def get_completions(self, document, complete_event):
        cands, token_len = self.candidates(document.text_before_cursor)
        for cand in cands:
            yield Completion(cand, start_position=-token_len)
