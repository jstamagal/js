"""Per-model rules: the MODEL_POLICY setting.

MODEL_POLICY is a JSON object, stock empty: no model has rules unless the
operator sets some. Each key is matched, ignoring case, as a substring of the
model id; its value holds the rules for every model whose id contains it,
for example:

    {"qwen": {"ban": ["generate"], "jail_root": "system"}}

- ``ban``: tools the model never gets. The turn leaves them off the model's
  surface and out of tool_discovery, and a call to one is refused
  (`ToolRegistry.runnable`). A banned tool that is also a `js <command>`
  (generate) is refused as a shell command too (`command_refusal`).
- ``jail_root``: the jail's root view (`JAIL_ROOT`) for the model while
  JAIL_ROOT is `auto`: `full` or `system` (js/jail.py).

Every matching key applies: their bans add up, and the first one, in the
object's order, that names a jail_root gives it.
"""

from __future__ import annotations

import itertools
import os
import shlex
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .commands import COMMANDS

KEYS = ("ban", "jail_root")
JAIL_ROOTS = ("full", "system")
_SHELL_TOOLS = ("shell", "pi_bash")


@dataclass(frozen=True)
class Rules:
    bans: frozenset[str] = frozenset()
    jail_root: str | None = None


def parse(value: Any) -> dict[str, dict]:
    if not isinstance(value, Mapping):
        raise ValueError('MODEL_POLICY is a JSON object: {"model id part": {"ban": [...], "jail_root": "system"}}')
    for key, rules in value.items():
        if not str(key).strip():
            raise ValueError("MODEL_POLICY: a key is an empty model id part")
        if not isinstance(rules, Mapping):
            raise ValueError(f"MODEL_POLICY {key!r}: expected an object with ban and jail_root")
        unknown = sorted(set(rules) - set(KEYS))
        if unknown:
            raise ValueError(f"MODEL_POLICY {key!r}: unknown keys {', '.join(unknown)}. Allowed: {', '.join(KEYS)}.")
        ban = rules.get("ban", [])
        if not isinstance(ban, list) or any(not isinstance(name, str) or not name.strip() for name in ban):
            raise ValueError(f"MODEL_POLICY {key!r}: ban is a list of tool names")
        if "jail_root" in rules and rules["jail_root"] not in JAIL_ROOTS:
            raise ValueError(f"MODEL_POLICY {key!r}: jail_root is {' or '.join(JAIL_ROOTS)}")
    return dict(value)


def rules(model: str, policy: Mapping[str, dict] | None) -> Rules:
    folded = str(model or "").casefold()
    found = [entry for key, entry in (policy or {}).items() if folded and str(key).strip().casefold() in folded]
    return Rules(frozenset(name.strip().lower() for entry in found for name in entry.get("ban", ())),
                 next((entry["jail_root"] for entry in found if "jail_root" in entry), None))


def jail_root(setting: str, model: str, policy: Mapping[str, dict] | None) -> str:
    return setting if setting in JAIL_ROOTS else rules(model, policy).jail_root or "full"


def _commands(line: str) -> list[list[str]]:
    lexer = shlex.shlex(line, posix=True, punctuation_chars=True)
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    out: list[list[str]] = [[]]
    try:
        for token in lexer:
            if set(token) <= set(";&|()\n"):
                out.append([])
            else:
                out[-1].append(token)
    except ValueError:
        pass
    return [words for words in out if words]


def _js_command(words: list[str]) -> str | None:
    words = list(itertools.dropwhile(lambda word: word.find("=") > 0, words))
    if not words or os.path.basename(words[0]) != "js":
        return None
    rest = words[1:]
    if rest[:1] == ["--home"]:
        rest = rest[2:]
    elif rest and rest[0].startswith("--home="):
        rest = rest[1:]
    return rest[0] if rest else None


def command_refusal(tool_name: str, args: Any, bans: frozenset[str], model: str) -> str | None:
    if tool_name.lower() not in _SHELL_TOOLS or not bans or not isinstance(args, Mapping):
        return None
    line = args.get("command")
    if not isinstance(line, str):
        return None
    for words in _commands(line):
        command = _js_command(words)
        if command is not None and command.lower() in bans and command.lower() in COMMANDS:
            return (f"ERROR: {tool_name} call refused before running: `js {command}` is banned for "
                    f"model {model} by MODEL_POLICY.")
    return None
