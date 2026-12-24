"""`js help`: the commands as `js --help` lists them, a command's own --help,
or what /help says of its other topics."""
from __future__ import annotations

import argparse
import sys

from . import commands, messages as msgs


def parser() -> argparse.ArgumentParser:
    command = commands.COMMANDS["help"]
    p = msgs.ArgumentParser(prog="js help", usage=f"js {command.usage}", description=command.doc.words())
    p.add_argument("topic", nargs="*", metavar="TOPIC", help=msgs.HELP_OPT_TOPIC.words())
    return p


def main(argv: list[str]) -> int:
    topic = parser().parse_args(argv).topic
    if not topic:
        print(msgs.SHORT_HELP.words(commands=commands.listing()), end="")
        return 0
    from . import repl_commands
    from .repl_state import ReplState

    known, refused = repl_commands.help_topic(" ".join(topic), ReplState())
    if known and refused is None:
        return 0
    if not known and topic[0] in commands.COMMANDS:
        return commands.run(topic[0], ["--help"])
    msgs.say_said(refused or msgs.UNKNOWN_COMMAND.said(verb=topic[0]), file=sys.stderr)
    return 2
