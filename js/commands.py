"""The js commands: a first argument that names one runs that command, the
rest of the command line going to its module's `main(argv)`, which has its
own parser and its own `--help`. Any other first argument is the js command
line of `js.command_line`.

Each module is imported only when its command runs, so `js --help` lists
the commands without loading them."""
from __future__ import annotations

import importlib
from collections.abc import Callable

from . import messages as msgs

# name: (module under js, its line in `js --help`)
COMMANDS: dict[str, tuple[str, msgs.Message]] = {
    "auth": ("auth_cli", msgs.COMMAND_AUTH),
    "generate": ("generate_cli", msgs.COMMAND_GENERATE),
    "init": ("init_cli", msgs.COMMAND_INIT),
    "rotate": ("rotate_cli", msgs.COMMAND_ROTATE),
    "cleanup": ("cleanup_cli", msgs.COMMAND_CLEANUP),
    "schedule": ("schedule_cli", msgs.COMMAND_SCHEDULE),
    "bump-deps": ("bump_deps", msgs.COMMAND_BUMP_DEPS),
    "expand": ("expand_cli", msgs.COMMAND_EXPAND),
    "demo": ("demo_cli", msgs.COMMAND_DEMO),
    "board": ("board_cli", msgs.COMMAND_BOARD),
    "say": ("say_cli", msgs.COMMAND_SAY),
    "agents": ("agents_cli", msgs.COMMAND_AGENTS),
    "session": ("session_cli", msgs.COMMAND_SESSION),
    "web": ("web_cli", msgs.COMMAND_WEB),
    "completions": ("shell_completion", msgs.COMMAND_COMPLETIONS),
}

# These start a run as js itself does: their `main` reads the .env files and
# enters the jail (`cli.enter_run_directory`).
START_A_RUN = frozenset({"expand"})


def named(argv: list[str]) -> str | None:
    """The command `argv` runs: its first word when that names one."""
    return argv[0] if argv and argv[0] in COMMANDS else None


def entry(name: str) -> Callable[[list[str]], int]:
    """The `main(argv)` of command `name`."""
    return importlib.import_module(f"{__package__}.{COMMANDS[name][0]}").main


def listing() -> str:
    """The commands, one line each, as `js --help` and `--help-full` show them."""
    lines = [(name, summary.words()) for name, (_module, summary) in COMMANDS.items()]
    lines.append(("COMMAND --help", msgs.COMMANDS_HELP.words()))
    width = max(len(name) for name, _summary in lines)
    rows = [msgs.COMMANDS_ROW.words(name=name.ljust(width), summary=summary) for name, summary in lines]
    return "\n".join([msgs.COMMANDS_HEADING.words(), *rows])
