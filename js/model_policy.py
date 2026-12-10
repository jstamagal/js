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

import os
import shlex
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .commands import COMMANDS

KEYS = ("ban", "jail_root")
JAIL_ROOTS = ("full", "system")
# The shell tools whose `command` argument runs a shell command line.
_SHELL_TOOLS = ("shell", "pi_bash")
_COMMAND_SEPARATORS = frozenset({";", "&", "&&", "|", "||", "(", ")", "\n"})


@dataclass(frozen=True)
class Rules:
    bans: frozenset[str] = frozenset()
    jail_root: str | None = None


def parse(value: Any) -> dict[str, dict]:
    """MODEL_POLICY's value checked. Raises ValueError with one line."""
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


def rules(model: str, policy: Any) -> Rules:
    """The rules MODEL_POLICY ``policy`` gives model id ``model``. An invalid
    policy gives none; `set` refuses one."""
    try:
        entries = parse(policy)
    except ValueError:
        return Rules()
    folded = str(model or "").casefold()
    bans: set[str] = set()
    jail_root = None
    for key, entry in entries.items():
        if folded and str(key).strip().casefold() in folded:
            bans.update(name.strip().lower() for name in entry.get("ban", ()))
            jail_root = jail_root or entry.get("jail_root")
    return Rules(frozenset(bans), jail_root)


def jail_root(setting: str, model: str, policy: Any) -> str:
    """The jail's root view: JAIL_ROOT ``setting`` when it names one, else
    (`auto`) the model's MODEL_POLICY jail_root, else `full`."""
    if setting in JAIL_ROOTS:
        return setting
    return rules(model, policy).jail_root or "full"


def _commands(line: str) -> list[list[str]]:
    """The simple commands of shell command line ``line``, as words, split
    at `;`, `&`, `&&`, `|`, `||`, parentheses and newlines."""
    lexer = shlex.shlex(line, posix=True, punctuation_chars=True)
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    out: list[list[str]] = [[]]
    try:
        for token in lexer:
            if token in _COMMAND_SEPARATORS or set(token) <= set(";&|()\n"):
                out.append([])
            else:
                out[-1].append(token)
    except ValueError:
        pass
    return [words for words in out if words]


def _js_command(words: list[str]) -> str | None:
    """The `js <command>` word that ``words`` runs, if any: `js` or a path to
    it, after any VAR=value words, with only `--home DIR` before the command."""
    while words and "=" in words[0] and not words[0].startswith("="):
        words = words[1:]
    if not words or os.path.basename(words[0]) != "js":
        return None
    rest = words[1:]
    if rest[:1] == ["--home"]:
        rest = rest[2:]
    elif rest and rest[0].startswith("--home="):
        rest = rest[1:]
    return rest[0] if rest else None


def command_refusal(tool_name: str, args: Any, bans: frozenset[str], model: str) -> str | None:
    """The one-line ERROR for a shell call that runs `js <command>` where
    the model's MODEL_POLICY bans the tool of that name, else None."""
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
