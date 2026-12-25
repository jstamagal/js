"""Clipboard images in the input line: the `PASTE_IMAGE_KEY` key inserts the
image on the clipboard at the cursor (`js.pastes`), drawn `[image #N]`."""

from __future__ import annotations

import asyncio
import functools
import os
import shlex
import shutil
import subprocess
from collections.abc import Callable, Mapping
from pathlib import Path

from prompt_toolkit.application import run_in_terminal
from prompt_toolkit.filters import emacs_insert_mode, vi_insert_mode
from prompt_toolkit.key_binding import DynamicKeyBindings, KeyBindings, KeyBindingsBase

from . import (
    keys,
    messages as msgs,
    output,
    paranoid,
    pastes,
    setting_values,
    settings as _settings,
)
from .toolkit.fs import detect_visual_mime

# kitten reads the clipboard through the tty, so it works over ssh without a display.
_KITTY = ["kitten", "clipboard", "-g", "-m", "image/png", "/dev/stdout"]
_BACKENDS = {
    "wayland": (lambda: os.environ.get("WAYLAND_DISPLAY"), ["wl-paste", "--type", "image/png"]),
    "x11": (lambda: os.environ.get("DISPLAY"), ["xclip", "-selection", "clipboard", "-t", "image/png", "-o"]),
    "kitty": (lambda: os.environ.get("TERM") == "xterm-kitty", _KITTY),
}


def clipboard_command(settings: Mapping | None) -> list[str] | None:
    """The command that writes the clipboard image to stdout; None when there is no clipboard."""
    if configured := _settings.knob(settings, "PASTE_IMAGE_COMMAND"):
        return shlex.split(str(configured))
    return next((_BACKENDS[name][1] for name in _settings.knob(settings, "PASTE_IMAGE_BACKENDS")
                 if name in _BACKENDS and _BACKENDS[name][0]()), None)


def read_image(command: list[str] | None, timeout: float) -> bytes:
    """The image ``command`` prints. Raises ValueError with what to tell the user."""
    if command is None:
        raise ValueError(msgs.CLIPBOARD_NONE.said())
    # The operator names PASTE_IMAGE_COMMAND only: another one that lies in DIR a jailed command can have put there.
    given = dict(os.environ) if command in [read for _, read in _BACKENDS.values()] else paranoid.operator_environment()
    if shutil.which(command[0], path=given.get("PATH")) is None:
        raise ValueError(msgs.CLIPBOARD_TOOL_MISSING.said(tool=command[0]))
    try:
        done = subprocess.run(command, capture_output=True, timeout=timeout, env=given)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError(msgs.CLIPBOARD_READ_FAILED.said(tool=command[0], error=exc)) from exc
    # A name without a suffix: the type comes from the bytes.
    if done.returncode or not (detect_visual_mime(Path("clipboard"), done.stdout[:16]) or "").startswith("image/"):
        raise ValueError(msgs.CLIPBOARD_NO_IMAGE.said())
    return done.stdout


def key_bindings(get_settings: Callable[[], Mapping | None], keymap: keys.Keymap | None = None) -> KeyBindingsBase:
    """Bindings for the paste key, read from `PASTE_IMAGE_KEY` on every key
    press so a `/set` takes effect at once. Unset binds nothing, nor does a key that
    a line of the keys file is about."""
    async def paste(event) -> None:
        buffer, settings = event.current_buffer, get_settings()
        command = clipboard_command(settings)
        read = functools.partial(read_image, command, float(_settings.knob(settings, "PASTE_IMAGE_TIMEOUT")))
        try:
            data = await (run_in_terminal(read, in_executor=True) if command == _KITTY else asyncio.to_thread(read))
        except ValueError as exc:
            said = exc.args[0]
            output.notice(said.message, stderr=False, flush=False, **said.fields)
        else:
            buffer.insert_text(pastes.keep_image(data))

    @functools.lru_cache(maxsize=1)
    def bindings(key: object) -> KeyBindings | None:
        if not setting_values.is_key_name(key) or keys._has(getattr(keymap, "named", ()), tuple(key.split())):
            return None
        kb = KeyBindings()
        kb.add(*key.split(), filter=emacs_insert_mode | vi_insert_mode)(paste)
        return kb

    return DynamicKeyBindings(lambda: bindings(_settings.knob(get_settings(), "PASTE_IMAGE_KEY")))
