"""The clipboard: `/copy` and a selection made with the mouse go to it, and the
middle button pastes what was selected last."""

from __future__ import annotations

import asyncio
import base64
import os
import shlex
import shutil
import subprocess

from prompt_toolkit.application import get_app

from . import paranoid, settings

# Seconds a clipboard program may take.
TIMEOUT = 5

_COPY = {"wl-copy": (["wl-copy"], ["wl-copy", "--primary"]),
         "xclip": (["xclip", "-selection", "clipboard"], ["xclip", "-selection", "primary"])}
_PASTE = {"wl-paste": ["wl-paste", "--primary", "--no-newline"], "xclip": ["xclip", "-selection", "primary", "-o"]}


def _program(wayland: str) -> str | None:
    """The clipboard program of the display js runs under: ``wayland``, or
    xclip under X11; None with no display or without the program."""
    for display, program in (("WAYLAND_DISPLAY", wayland), ("DISPLAY", "xclip")):
        if os.environ.get(display) and shutil.which(program):
            return program
    return None


def _run(command: list[str], text: str) -> None:
    # wl-copy stays behind to serve the clipboard: no pipes it could hold open.
    subprocess.run(command, input=text.encode(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                   timeout=TIMEOUT, check=True, env=paranoid.operator_environment())


async def copy(text: str, *, selected: bool = False) -> None:
    """Put ``text`` on the clipboard: through COPY_COMMAND, else wl-copy or
    xclip, else the terminal is asked to (OSC 52), which works over ssh.
    ``selected``: it is also what the middle button pastes. Raises OSError,
    ValueError or subprocess.SubprocessError. Called on the screen's loop."""
    if configured := settings.live_value("COPY_COMMAND"):
        commands = (shlex.split(str(configured)),)
    elif program := _program("wl-copy"):
        commands = _COPY[program] if selected else _COPY[program][:1]
    else:
        output = get_app().output
        output.write_raw(f"\x1b]52;c;{base64.b64encode(text.encode()).decode()}\x07")
        output.flush()
        return
    for command in commands:
        await asyncio.to_thread(_run, command, text)


async def selection() -> str | None:
    """What was selected last in any program; None when js cannot ask."""
    if (program := _program("wl-paste")) is None:
        return None
    try:
        found = await asyncio.to_thread(subprocess.run, _PASTE[program], capture_output=True, timeout=TIMEOUT)
    except (OSError, subprocess.SubprocessError):
        return None
    return found.stdout.decode(errors="replace") if not found.returncode else None
