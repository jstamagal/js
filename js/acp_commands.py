"""The commands and skills a prompt from an ACP client can name: what the
client is told of them, and what the worker does with a prompt that names one."""

from __future__ import annotations

import contextlib
import io
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import messages as msgs, prompt_commands, settings, skills
from .acp_turn import BESIDE

if TYPE_CHECKING:
    from .config import Config
    from .repl_state import ReplState

# The REPL commands that make sense with no terminal: what the client says of
# each, and what it needs. The model, the effort and the agent are session
# options of the protocol.
OFFERED = {"compact": (msgs.ACP_COMPACT, ""), "rewind": (msgs.ACP_REWIND, "N or tool"), "stats": (msgs.ACP_STATS, ""),
           "name": (msgs.ACP_NAME, "the new title")}
# A client may cut a longer description in the middle of a word.
DESCRIPTION_CHARS = 1_000
# `$NAME` anywhere in a prompt names a skill; `/skill NAME` and `/NAME` start one.
_MENTION = re.compile(r"(?<![\w$])\$([A-Za-z0-9][\w:.-]*)")


def _catalog(cwd: Path, values: dict) -> skills.SkillCatalog:
    return skills.discover_skills(cwd, disabled=settings.knob(values, "SKILLS_DISABLED") or ())


def available(cwd: Path, values: dict) -> list[dict[str, str]]:
    """The commands a session in ``cwd`` has, each with its name, description
    and hint: js's own, the user's command files, and each skill as `$NAME`."""
    from .repl_commands import COMMANDS

    found = [{"name": name, "description": words.words(), "hint": hint} for name, (words, hint) in OFFERED.items()]
    found += [{"name": name, "description": command.description, "hint": "arguments"}
              for name, command in sorted(prompt_commands.discover(cwd).items()) if name not in COMMANDS]
    found += [{"name": f"${skill.name}", "description": skill.description, "hint": "request"}
              for skill in _catalog(cwd, values).skills]
    return [{**each, "description": (each["description"] or each["name"])[:DESCRIPTION_CHARS]} for each in found]


async def run(text: str, typed: str, state: ReplState, cfg: Config, *,
              turn_running: bool = False) -> tuple[str | None, str | None]:
    """What ``text``, a prompt or a steer, asks for: the message for the
    model, or None and what the command it is came to. Only what the user
    ``typed`` of it names a skill: a file beside it may hold any `$NAME`.
    What the client put beside a command (`BESIDE`) goes to the model with
    what the command says; js's own commands do not read it."""
    text, _, beside = text.partition(BESIDE)
    message, answer = for_model(text, typed, state.settings)
    if message is answer is None:
        answer = await _ran(text.strip(), state, cfg, turn_running)
    return (message if message is None or not beside else f"{message}\n\n{beside}"), answer


def for_model(text: str, typed: str, values: dict) -> tuple[str | None, str | None]:
    """The message ``text`` is for the model, or None and why it is none; None
    for both when it is a command js runs."""
    from . import repl_commands

    line = text.strip()
    if not line.startswith("/"):
        return _with_skills(text, typed, _catalog(Path.cwd(), values)), None
    verb, _, rest = line[1:].partition(" ")
    # `/compact auto off` would hold for this worker, so for nothing.
    if verb in OFFERED and not (verb == "compact" and rest.split()[:1] == ["auto"]):
        return None, None
    catalog = _catalog(Path.cwd(), values)
    name = verb.removeprefix("$")
    if verb != "skill" and verb not in repl_commands.COMMANDS:
        if (expanded := prompt_commands.expand(text, prompt_commands.discover(Path.cwd()))) is not None:
            return expanded, None
        if catalog.get(name) is not None:
            line = f"/skill {name} {rest}"
    try:
        if (expanded := skills.expand_user_invocation(catalog, line)) is not None:
            return expanded, None
    except skills.SkillInvocationError as exc:
        return None, msgs.of_error(exc)
    if verb in repl_commands.COMMANDS:
        offered = ", ".join(f"/{each}" for each in OFFERED)
        return None, msgs.ACP_REPL_COMMAND.words(command=f"/{verb}", offered=offered)
    # `/usr/bin/python is broken`: the model reads what no command is.
    return text, None


def _with_skills(text: str, typed: str, catalog: skills.SkillCatalog) -> str:
    """``text`` after the instructions of each skill ``typed`` names."""
    named: dict[str, str] = {}
    for word in _MENTION.findall(typed):
        name = word.rstrip(".:-")
        if (skill := catalog.get(name)) is not None and skill.name not in named:
            with contextlib.suppress(skills.SkillInvocationError):
                named[skill.name] = skills.expand_user_invocation(catalog, f"/skill {skill.name}") or ""
    return "\n\n".join([*named.values(), text])


async def _ran(line: str, state: ReplState, cfg: Config, turn_running: bool) -> str:
    """What the command ``line`` printed, or why it was refused."""
    from . import repl_commands

    verb, _, arg = line[1:].partition(" ")
    if turn_running and repl_commands.waits_for_turn(repl_commands.COMMANDS[verb], arg):
        return msgs.TURN_RUNNING.words(command=f"/{verb}")
    printed = io.StringIO()
    with contextlib.redirect_stdout(printed):
        if verb == "stats":
            # The chat's: the run is this command.
            outcome = repl_commands.COMMANDS[verb].handler()(arg, None, cfg)
        else:
            _handled, outcome = repl_commands.run_command(line, state, cfg)
        refused: Any = await repl_commands.finished(outcome)
    # The banner is the REPL's, and Markdown would run the lines together.
    lines = [line.removeprefix(f"{msgs.BANNER} ") for line in printed.getvalue().strip().splitlines()]
    said = "\n".join(lines) if len(lines) < 2 else "\n".join(["```", *lines, "```"])
    return "\n\n".join(each for each in (said, msgs.words_of(refused) if refused else "") if each)
