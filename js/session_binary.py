"""The `js-sessions` binary: js's session catalog and picker, built from
`rust/sessions` in this checkout (`just install`, or `just rust-build`).

js keeps the session index (`js.session_index`); the binary reads it to list
the chats, run the picker's searches and draw the picker. Its README
(`rust/sessions/README.md`) is the contract: the modes, their arguments and
what each prints. A missing binary is an error that names the command that
builds it.
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import messages as msgs, paths

NAME = "js-sessions"


class Missing(RuntimeError):
    """The binary is not built."""


class Failed(RuntimeError):
    """The binary ran and failed; the message is what it said."""


def path() -> Path:
    """Where `cargo build --release` puts the binary in this checkout."""
    return paths.defaults_dir().parent / "rust" / "target" / "release" / NAME


def binary() -> Path:
    found = path()
    if not found.is_file():
        raise Missing(msgs.SESSIONS_BINARY_MISSING.said(path=found, repo=paths.defaults_dir().parent).words())
    return found


def run_text(args: list[str], *, stderr: int | None = subprocess.PIPE) -> str:
    """Run a mode and return what it printed."""
    return _printed(args, subprocess.Popen([str(binary()), *args], stdout=subprocess.PIPE, stderr=stderr, text=True))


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
    """Run a non-interactive mode and return the JSON it printed."""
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
        running = subprocess.Popen([str(binary()), *args], stdin=caught_up, stdout=subprocess.PIPE, text=True)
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
