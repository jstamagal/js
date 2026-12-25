"""Where the `js` command starts. A bare `js --help` prints the usage from
`js.command_line` alone; every other command line goes to `js.cli`."""

from __future__ import annotations

import os
import sys


def _open_closed_stdio() -> None:
    """Put /dev/null in the place of a stdin, stdout or stderr js was started
    without (`<&-`): Python has None there, and the next file js opens would
    take its number."""
    for fd, name in enumerate(("stdin", "stdout", "stderr")):
        if getattr(sys, name) is None:
            os.set_inheritable(os.open(os.devnull, os.O_RDWR), True)  # the lowest free number: ``fd``
            setattr(sys, name, open(fd, "w" if fd else "r", encoding="utf-8"))


def main(argv: list[str] | None = None) -> int:
    _open_closed_stdio()
    given = sys.argv[1:] if argv is None else argv
    if given in (["-h"], ["--help"]):
        from . import command_line

        command_line.parser().parse_args(given)
    from . import loading

    loading.start()
    from . import cli

    return cli.main(argv)
