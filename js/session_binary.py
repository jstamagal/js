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
import subprocess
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


def run_text(args: list[str]) -> str:
    """Run a non-interactive mode and return what it printed."""
    done = subprocess.run([str(binary()), *args], capture_output=True, text=True, check=False)
    if done.returncode != 0:
        raise Failed(done.stderr.strip() or f"{NAME} {args[0]} exited {done.returncode}")
    return done.stdout


def run_json(args: list[str]) -> Any:
    """Run a non-interactive mode and return the JSON it printed."""
    return json.loads(run_text(args))


def run_tty(args: list[str]) -> Any:
    """Run the picker on the terminal (it opens /dev/tty itself) and return
    the JSON line it printed."""
    done = subprocess.run([str(binary()), *args], stdout=subprocess.PIPE, text=True, check=False)
    if done.returncode != 0:
        raise Failed(f"{NAME} {args[0]} exited {done.returncode}")
    return json.loads(done.stdout)
