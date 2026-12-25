"""The clipboard: `/copy` and a selection made with the mouse go to it, and the
middle button pastes what was selected last."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import os
import shlex
import shutil
import subprocess

from prompt_toolkit.application import get_app

from . import paranoid, settings

TIMEOUT = 5

# By display: what copies, what sets the selection, what prints the selection.
_PROGRAMS = {
    "WAYLAND_DISPLAY": (["wl-copy"], ["wl-copy", "--primary"], ["wl-paste", "--primary", "--no-newline"]),
    "DISPLAY": (["xclip", "-selection", "clipboard"], ["xclip", "-selection", "primary"],
                ["xclip", "-selection", "primary", "-o"]),
}


def _programs() -> tuple[list[str], ...] | None:
    return next((commands for display, commands in _PROGRAMS.items()
                 if os.environ.get(display) and shutil.which(commands[0][0])), None)


def _run(command: list[str], text: str) -> None:
    # wl-copy stays behind to serve the clipboard: no pipes it could hold open.
    subprocess.run(command, input=text.encode(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                   timeout=TIMEOUT, check=True, env=paranoid.operator_environment())


async def copy(text: str, *, selected: bool = False) -> None:
    """Put ``text`` on the clipboard; ``selected``: it is also what the middle
    button pastes. The OSC 52 fallback works only where the terminal supports
    it; call on the screen's loop. Raises OSError, ValueError or
    subprocess.SubprocessError."""
    configured, programs = settings.live_value("COPY_COMMAND"), _programs()
    if not configured and programs is None:
        output = get_app().output
        output.write_raw(f"\x1b]52;c;{base64.b64encode(text.encode()).decode()}\x07")
        output.flush()
        return
    await asyncio.to_thread(_run, shlex.split(str(configured)) if configured else programs[0], text)
    if selected and programs:
        # With COPY_COMMAND the display may be one that js cannot reach.
        with contextlib.suppress(*((OSError, subprocess.SubprocessError) if configured else ())):
            await asyncio.to_thread(_run, programs[1], text)


async def selection() -> str | None:
    """What was selected last in any program; None when js cannot ask."""
    if (programs := _programs()) is None:
        return None
    try:
        found = await asyncio.to_thread(subprocess.run, programs[2], capture_output=True, timeout=TIMEOUT)
    except (OSError, subprocess.SubprocessError):
        return None
    return found.stdout.decode(errors="replace") if not found.returncode else None
