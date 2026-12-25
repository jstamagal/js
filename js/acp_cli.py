"""`js --acp`: serve the Agent Client Protocol on stdin and stdout
(`js.acp_agent`), each turn run with the options given here."""
from __future__ import annotations

import contextlib
import sys

from . import command_line, messages as msgs

# An editor's prompts pick the chat, the directory and the output.
_OPTIONS = command_line.RUN_OPTION_DESTS - {"debug", "debug_file", "quiet", "lock"} | {
    "agent", "bare", "home", "isolate", "no_isolate", "ignored", "acp"}


def main(argv: list[str]) -> int:
    parser = command_line.parser()
    given = [arg for arg in command_line.read(argv) if arg.words != ("--",)]
    try:
        with contextlib.redirect_stdout(sys.stderr):
            args = command_line.parse(argv)
    except SystemExit as exc:
        if exc.code == 0:
            parser.error(msgs.ACP_HELP_UNSUPPORTED.text())
        raise
    for dest, value in vars(args).items():
        if dest not in _OPTIONS and value not in (None, False, []):
            parser.error(msgs.ACP_UNSUPPORTED.text(option=value if dest == "target" else command_line.flag(dest)))
    if args.bare and args.agent is not None:
        parser.error(msgs.BARE_WITH_AGENT.text())
    from . import acp_agent

    try:
        return acp_agent.run(command_line.words([arg for arg in given if arg.dest != "acp"]))
    except (ValueError, OSError) as exc:
        msgs.warn(msgs.FAILED, error=exc)
        return 2
