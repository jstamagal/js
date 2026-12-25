"""The `js-sessions` binary: js's session catalog and picker, built from
`rust/sessions` (`just install`, or `just rust-build`).

js keeps the session index (`js.session_index`); the binary reads it to list
the chats, run the picker's searches and draw the picker. Its README
(`rust/sessions/README.md`) is the contract: the modes, their arguments and
what each prints. Where the binary is not built, `js.session_plain` answers
in its place.
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
from collections.abc import Callable
from typing import Any

from . import tool_binaries

NAME = "js-sessions"


class Failed(RuntimeError):
    pass


def command() -> list[str]:
    return tool_binaries.command(NAME, "js.session_plain")


def run_text(args: list[str], *, stderr: int | None = subprocess.PIPE) -> str:
    return _printed(args, subprocess.Popen([*command(), *args], stdout=subprocess.PIPE, stderr=stderr, text=True))


def _printed(args: list[str], running: subprocess.Popen[str]) -> str:
    with running:
        try:
            out, err = running.communicate()
        except BaseException:
            running.kill()
            raise
    if running.returncode != 0:
        raise Failed((err or "").strip() or f"{NAME} {args[0]} exited {running.returncode}")
    return out


def run_json(args: list[str]) -> Any:
    return json.loads(run_text(args))


def run_tty(args: list[str], *, meanwhile: Callable[[], None] | None = None) -> Any:
    """Run the picker on the terminal (it opens /dev/tty itself) and return
    the JSON line it printed. ``meanwhile`` runs on a thread once the picker
    has started, whose stdin ends when it returns; a choice does not wait for
    it."""
    if meanwhile is None:
        return json.loads(run_text(args, stderr=None))
    caught_up, end = os.pipe()
    try:
        running = subprocess.Popen([*command(), *args], stdin=caught_up, stdout=subprocess.PIPE, text=True)
    except BaseException:
        os.close(end)
        raise
    finally:
        os.close(caught_up)
    threading.Thread(target=_run_and_close, args=(meanwhile, end)).start()
    return json.loads(_printed(args, running))


def _run_and_close(meanwhile: Callable[[], None], end: int) -> None:
    try:
        meanwhile()
    finally:
        os.close(end)
