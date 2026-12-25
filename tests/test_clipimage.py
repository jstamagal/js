"""Clipboard image paste (js.clipimage): the paste key puts `[image #N]` in the
input line, and the submitted line sends that image the way an @path image is
sent. The clipboard command is a fake script; no test reads a real clipboard."""

from __future__ import annotations

import asyncio
import base64
from pathlib import Path

import ai
import pytest
from prompt_toolkit.application import create_app_session
from prompt_toolkit.history import InMemoryHistory
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from turn_driver import config

from js import (
    attach,
    clipboard,
    clipimage,
    history_record,
    keys,
    messages as msgs,
    pastes,
    screen,
    setting_values,
    settings,
)
from js.config import Config

_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/p9sAAAAASUVORK5CYII="
)
CTRL_V = "\x16"


@pytest.fixture(autouse=True)
def _fresh_store(monkeypatch):
    monkeypatch.setattr(pastes, "_kept", [])


@pytest.fixture
def no_display(monkeypatch):
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.delenv("DISPLAY", raising=False)


def _cfg(tmp_path: Path, *, vision: bool) -> Config:
    return config(tmp_path, vision_enabled=vision)


def _drive(chunks: list[str], live_settings: dict, keymap: keys.Keymap | None = None) -> tuple[list[str], str]:
    """Type ``chunks`` into a real screen app with the paste key bound; return
    the submitted lines and the input buffer left at the end."""
    lines: list[str] = []

    def on_line(line: str) -> None:
        lines.append(line)

    async def main() -> str:
        with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
            app, _scrollback = screen.build_app(
                prompt="> ", history=InMemoryHistory(), completer=None,
                on_line=on_line, on_interrupt=lambda: None, on_eof=lambda: None,
                key_bindings=clipimage.key_bindings(lambda: live_settings, keymap), keymap=keymap,
            )
            task = asyncio.ensure_future(app.run_async())
            for chunk in chunks:
                await asyncio.sleep(0.1)
                pipe.send_text(chunk)
            await asyncio.sleep(0.3)
            left = app.layout.current_buffer.text
            app.exit()
            await task
            return left

    left = asyncio.run(main())
    return lines, left


# --- the command -------------------------------------------------------------

def _on(monkeypatch, **env: str) -> None:
    for name in ("WAYLAND_DISPLAY", "DISPLAY", "TERM"):
        monkeypatch.setenv(name, env.get(name, ""))


def test_wayland_reads_with_wl_paste_and_x11_with_xclip(monkeypatch):
    _on(monkeypatch, WAYLAND_DISPLAY="wayland-1", DISPLAY=":0")
    assert clipimage.clipboard_command({})[0] == "wl-paste"
    assert clipimage.clipboard_command({"PASTE_IMAGE_BACKENDS": ["x11", "wayland"]})[0] == "xclip"
    _on(monkeypatch, DISPLAY=":0")
    assert clipimage.clipboard_command({})[0] == "xclip"


def test_kitty_over_ssh_reads_through_the_terminal(monkeypatch):
    _on(monkeypatch, TERM="xterm-kitty")
    assert clipimage.clipboard_command({}) == clipimage._KITTY
    _on(monkeypatch, TERM="xterm-256color")
    assert clipimage.clipboard_command({}) is None


def test_a_selection_reaches_the_middle_button_with_a_copy_command_too(tmp_path, monkeypatch):
    _on(monkeypatch, WAYLAND_DISPLAY="wayland-1")
    for name in ("mycopy", "wl-copy"):
        (tmp_path / name).write_text(f'#!/bin/sh\ncat > {tmp_path}/{name}.got; echo "$@" >> {tmp_path}/{name}.got\n')
        (tmp_path / name).chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
    monkeypatch.setattr(settings, "live_value", {"COPY_COMMAND": "mycopy"}.get)

    asyncio.run(clipboard.copy("x", selected=True))

    assert (tmp_path / "mycopy.got").read_text() == "x\n"
    assert (tmp_path / "wl-copy.got").read_text() == "x--primary\n"


# --- the key -----------------------------------------------------------------


def test_no_clipboard_is_reported_and_leaves_the_line_alone(no_display, capsys):
    capsys.readouterr()
    lines, left = _drive(["hello", CTRL_V], {})

    assert left == "hello"
    assert lines == []
    assert pastes._kept == []
    assert msgs.CLIPBOARD_NONE.words() in capsys.readouterr().out


def test_a_line_of_the_keybindings_file_about_the_paste_key_wins(no_display, capsys):
    capsys.readouterr()
    assert _drive(["hello", CTRL_V], {}, keys.parse("unbind c-v", "keybindings")[0]) == ([], "hello")
    assert msgs.CLIPBOARD_NONE.words() not in capsys.readouterr().out


# --- submit ------------------------------------------------------------------

def test_images_become_attachments_and_their_labels_stay_in_the_text(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "a.png").write_bytes(_PNG)
    image = pastes.keep_image(_PNG)
    label = msgs.IMAGE_PLACEHOLDER.format(n=1)

    prompt, attachments = attach.split_repl_attachments(f"compare {image} with @a.png and {image}")

    assert attachments == ["a.png", label]
    assert prompt == f"compare {label} with  and {label}"
    assert attach.split_repl_attachments(f"text {label}") == (f"text {label}", [])


@pytest.mark.parametrize("vision", [True, False])
def test_pasted_image_reaches_the_model_as_an_at_path_image_does(tmp_path, monkeypatch, vision):
    monkeypatch.chdir(tmp_path)
    cfg = _cfg(tmp_path, vision=vision)
    (tmp_path / "shot.png").write_bytes(_PNG)
    token = pastes.keep_image(_PNG)

    def parts(line: str) -> list:
        prompt, attachments = attach.split_repl_attachments(line)
        message = attach.build_user_message(prompt, attachments, cfg, cwd=tmp_path)
        [user] = history_record.history_to_ai_messages("", [message], vision=vision)
        return [(p.data, p.media_type) for p in user.parts if isinstance(p, ai.types.messages.FilePart)]

    pasted = parts(f"describe {token}")
    from_path = parts("describe @shot.png")

    assert pasted == from_path
    assert bool(pasted) is vision
    if vision:
        assert pasted == [(_PNG, "image/png")]


# --- the settings --------------------------------------------------------------


@pytest.mark.parametrize("command", ["wl-paste '", "   "])
def test_paste_command_setting_refuses_unsplittable_or_empty(command):
    spec = settings.SPEC_BY_KEY["PASTE_IMAGE_COMMAND"]

    value, error = setting_values.coerce_value(spec, command)
    assert value is None and error
    assert setting_values.coerce_value(spec, "wl-paste --type image/png") == ("wl-paste --type image/png", None)
