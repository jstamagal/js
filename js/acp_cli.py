"""`js acp`: serve the Agent Client Protocol on stdin and stdout
(`js.acp_agent`), each turn run with the options given here."""
from __future__ import annotations

import argparse

from . import command_line, messages as msgs

# An editor's prompts pick the chat, the directory and the output.
_OPTIONS = command_line.RUN_OPTION_DESTS - {"debug", "debug_file", "quiet"} | {
    "agent", "bare", "home", "isolate", "no_isolate"}


def parser() -> argparse.ArgumentParser:
    return command_line.run_parser("acp", msgs.ACP_DESCRIPTION.words(), _OPTIONS)


def main(argv: list[str]) -> int:
    p = parser()
    args = command_line.parse_run(p, argv)
    if args.bare and args.agent is not None:
        p.error(msgs.BARE_WITH_AGENT.text())
    from . import acp_agent

    try:
        return acp_agent.run(argv)
    except (ValueError, OSError) as exc:
        msgs.warn(msgs.FAILED, error=exc)
        return 2
