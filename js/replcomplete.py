"""Path tokens beat a command's source, except agents and models, whose names have slashes."""

from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Callable, Iterable, Mapping

from prompt_toolkit.completion import Completer, Completion

from . import complete_values, events, fset, setting_choices, spelling

_TRAILING_TOKEN = re.compile(r"\S*$")


def _prefix(pool: Iterable[str], token: str) -> list[str]:
    return sorted({c for c in pool if c.startswith(token)})


def value_candidates(key: str, token: str) -> list[str]:
    choices = setting_choices.for_setting(key)
    return [] if choices is None else choices.completions(token)


def fset_value_candidates(name: str, token: str) -> list[str]:
    choices = setting_choices.for_fset(name)
    return [] if choices is None else choices.completions(token)


def command_candidates(token: str, verbs: Iterable[str], bare_words: Iterable[str] = ()) -> list[str]:
    word = token.removeprefix("/")
    found = {"/" + verb for verb in verbs if verb.startswith(word)}
    found.update(bare for bare in bare_words if bare.startswith(token))
    return sorted(found)


def looks_like_path(token: str) -> bool:
    return token.startswith("@") or "/" in token


def path_candidates(token: str) -> list[str]:
    at = token.startswith("@")
    raw = token[1:] if at else token
    base = os.path.expanduser(raw)
    cut = base.rfind("/") + 1
    folder, start = ("@" if at else "") + base[:cut], base[cut:]
    try:
        with os.scandir(base[:cut] or ".") as entries:
            hits = [entry for entry in entries if entry.name.startswith(start)
                    and (start.startswith(".") or not entry.name.startswith("."))]
        # The listing says what is a folder; only a link has to be looked at.
        folders = {entry.name for entry in hits
                   if (os.path.isdir(entry.path) if entry.is_symlink() else entry.is_dir(follow_symlinks=False))}
    except OSError:
        return []
    return [folder + name + ("/" if name in folders else "") for name in sorted(entry.name for entry in hits)]


def event_candidates(token: str) -> list[str]:
    suppress = token.startswith("^")
    raw = token[1:] if suppress else token
    prefix = "^" if suppress else ""
    return [prefix + event for event in _prefix(events.CANONICAL_EVENT_NAMES, raw)]


def hunspell_suggest(word: str, *, lang: str | None = None) -> list[str]:
    """Returns [] when hunspell or its dictionary is missing, so spellcheck is optional."""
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
    """commands is called for each completion, so aliases defined mid-session complete."""

    def __init__(
        self,
        commands: Callable[[], Mapping[str, str | None]],
        setting_keys: Iterable[str] = (),
        spell: Callable[[str], list[str]] | None = None,
        bare_words: Iterable[str] = (),
        fset_names: Iterable[str] = (),
    ) -> None:
        self._commands = commands
        self._fset_names = tuple(fset_names)
        self._bare_words = tuple(bare_words)
        self._setting_keys = tuple(setting_keys)
        self._spell = spell

    def candidates(self, text_before_cursor: str) -> tuple[list[str], int]:
        token = _TRAILING_TOKEN.search(text_before_cursor).group(0)
        before = text_before_cursor[: len(text_before_cursor) - len(token)]
        table = self._commands()
        if before.strip() == "":
            found = command_candidates(token, table, self._bare_words)
            if not found and looks_like_path(token):
                # A line may open with a path (`~/notes.md what is this`).
                found = path_candidates(token)
            return found, len(token)
        words = before.split()
        head = words[0].removeprefix("/").lower()
        if table.get(head) in ("agents", "models"):
            return complete_values.values(table[head], token) if len(words) == 1 else [], len(token)
        if looks_like_path(token):
            return path_candidates(token), len(token)
        if head not in table:
            return (self._spell(token) if self._spell is not None else []), len(token)
        source = table[head]
        if source == "set" and len(words) >= 2:
            if words[1].startswith("-"):
                return [], len(token)
            return value_candidates(words[1], token), len(token)
        unset = source in ("set", "fset") and token.startswith("-")
        key_token = token[1:] if unset else token
        prefix = "-" if unset else ""
        if source == "fset" and len(words) >= 2:
            if words[1].startswith("-") or len(words) > 2:
                return [], len(token)
            return fset_value_candidates(words[1], token), len(token)
        if source in ("set", "fset"):
            # `set` and `fset` take a name in any case and spelling. Each match
            # comes in the spelling that continues the prefix (`COLOU` gives
            # `COLOUR_ERROR`), and a lowercase prefix gets it in lowercase, so
            # the part they share can be filled in.
            pool = self._setting_keys if source == "set" else self._fset_names
            found = [spelled for name in pool if (spelled := spelling.continuing(name, key_token)) is not None]
            return sorted({prefix + (name.lower() if key_token.islower() else name) for name in found}), len(token)
        if source == "events":
            return event_candidates(token), len(token)
        if source == "path":
            return path_candidates(token), len(token)
        if source == "demo":
            from . import demo_cli

            return _prefix([*demo_cli.GROUPS, demo_cli.ALL], token), len(token)
        return [], len(token)

    def get_completions(self, document, complete_event):
        cands, token_len = self.candidates(document.text_before_cursor)
        for cand in cands:
            yield Completion(cand, start_position=-token_len)
