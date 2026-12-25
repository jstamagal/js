"""Clipboard images in the input line.

The `PASTE_IMAGE_KEY` key reads the image on the clipboard and inserts it at
the cursor as a part of the line (`js.pastes`), drawn `[image #N]`. When the
line is submitted, `attach.split_repl_attachments` makes each image an
attachment, and `attach.build_user_message` sends its bytes the way it sends
an `@path` image.
"""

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

from . import messages as msgs, output, paranoid, pastes, setting_values, settings as _settings
from .toolkit.fs import detect_visual_mime

WAYLAND_COMMAND = ("wl-paste", "--type", "image/png")
X11_COMMAND = ("xclip", "-selection", "clipboard", "-t", "image/png", "-o")
# Over ssh there is no display; kitty forwards its clipboard through the tty.
KITTY_COMMAND = ("kitten", "clipboard", "-g", "-m", "image/png", "/dev/stdout")
# A name without a suffix, so the paste check takes the mime type from the bytes.
_DETECT_NAME = Path("clipboard")


class ClipboardError(Exception):
    """The clipboard gave no image. ``message`` and ``fields`` are the one line
    the operator sees."""

    def __init__(self, message: msgs.Message, **fields: object) -> None:
        super().__init__(message.said(**fields))
        self.message = message
        self.fields = fields


def clipboard_command(settings: Mapping | None, env: Mapping[str, str] | None = None) -> list[str] | None:
    """The command that writes the clipboard image to stdout:
    `PASTE_IMAGE_COMMAND` when set, else wl-paste under Wayland, else xclip
    under X11, else kitten inside a kitty terminal (ssh). None when there is
    no clipboard."""
    configured = _settings.knob(settings, "PASTE_IMAGE_COMMAND")
    if configured:
        # Raises ValueError on an unbalanced quote; read_image reports it.
        return shlex.split(str(configured))
    env = os.environ if env is None else env
    backends = {
        "wayland": (bool(env.get("WAYLAND_DISPLAY")), WAYLAND_COMMAND),
        "x11": (bool(env.get("DISPLAY")), X11_COMMAND),
        "kitty": (env.get("TERM") == "xterm-kitty", KITTY_COMMAND),
    }
    for name in _settings.knob(settings, "PASTE_IMAGE_BACKENDS"):
        available, command = backends.get(name, (False, ()))
        if available:
            return list(command)
    return None


def uses_terminal(settings: Mapping | None, env: Mapping[str, str] | None = None) -> bool:
    """True when the clipboard command talks through the tty, so the input
    app must release it first."""
    try:
        return clipboard_command(settings, env) == list(KITTY_COMMAND)
    except ValueError:
        return False


def read_image(settings: Mapping | None, *, env: Mapping[str, str] | None = None) -> bytes:
    """The image bytes on the clipboard. Raises ClipboardError when there is no
    clipboard, no tool to read it, or no image on it. A large image is fitted
    when it is attached (`js.imagefit`)."""
    try:
        argv = clipboard_command(settings, env)
    except ValueError as exc:
        raise ClipboardError(msgs.CLIPBOARD_READ_FAILED, tool="PASTE_IMAGE_COMMAND", error=exc) from exc
    if argv is None:
        raise ClipboardError(msgs.CLIPBOARD_NONE)
    if not argv:
        raise ClipboardError(msgs.CLIPBOARD_READ_FAILED, tool="PASTE_IMAGE_COMMAND", error="empty command")
    # The operator names PASTE_IMAGE_COMMAND only: another one that lies in DIR a jailed command can have put there.
    named = _settings.knob(settings, "PASTE_IMAGE_COMMAND")
    given = paranoid.operator_environment() if named else dict(os.environ)
    if shutil.which(argv[0], path=given.get("PATH")) is None:
        raise ClipboardError(msgs.CLIPBOARD_TOOL_MISSING, tool=argv[0])
    try:
        done = subprocess.run(argv, capture_output=True, env=given, check=False,
                              timeout=float(_settings.knob(settings, "PASTE_IMAGE_TIMEOUT")))
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ClipboardError(msgs.CLIPBOARD_READ_FAILED, tool=argv[0], error=exc) from exc
    data = done.stdout or b""
    mime = detect_visual_mime(_DETECT_NAME, data[:16])
    if done.returncode != 0 or not mime or not mime.startswith("image/"):
        raise ClipboardError(msgs.CLIPBOARD_NO_IMAGE)
    return data


def key_bindings(get_settings: Callable[[], Mapping | None]) -> KeyBindingsBase:
    """Bindings for the paste key, read from `PASTE_IMAGE_KEY` on every key
    press so a `/set` takes effect at once. Unset binds nothing."""
    @functools.lru_cache(maxsize=1)
    def bindings(key: object) -> KeyBindings | None:
        return _bindings_for(key, get_settings) if setting_values.is_key_name(key) else None

    return DynamicKeyBindings(lambda: bindings(_settings.knob(get_settings(), "PASTE_IMAGE_KEY")))


def _bindings_for(key: str, get_settings: Callable[[], Mapping | None]) -> KeyBindings:
    kb = KeyBindings()

    @kb.add(*key.split(), filter=emacs_insert_mode | vi_insert_mode)
    async def _paste(event) -> None:
        buffer = event.current_buffer
        settings = get_settings()
        try:
            if uses_terminal(settings):
                data = await run_in_terminal(lambda: read_image(settings), in_executor=True)
            else:
                data = await asyncio.get_running_loop().run_in_executor(None, read_image, settings)
        except ClipboardError as exc:
            await _say(event.app, exc)
            return
        buffer.insert_text(pastes.keep_image(data))

    return kb


async def _say(app, error: ClipboardError) -> None:
    """One line to the operator. The full-screen app routes stdout into its
    scrollback; a prompt session prints above its input line."""
    def show() -> None:
        output.notice(error.message, stderr=False, flush=False, **error.fields)

    if app.full_screen:
        show()
    else:
        await run_in_terminal(show)
