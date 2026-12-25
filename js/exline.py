"""The `:` ex line of the vi input buffer: ex commands act on the buffer,
command words go to the command table, a program's name runs it on the buffer."""

from __future__ import annotations

import os
import shlex
import shutil
import tempfile
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from . import fset, messages as msgs, output, paranoid, pastes, paths, settings

if TYPE_CHECKING:
    from .screen import InputEditor

NOTES_FILE = "notes.txt"
BUFFER_FILE = "buffer.txt"


def editor_argv() -> list[str]:
    for configured in (settings.live_value("EDITOR_PROGRAM"), os.environ.get("VISUAL"), os.environ.get("EDITOR")):
        argv = shlex.split(configured) if configured else []
        if argv:
            if not (program := shutil.which(argv[0], path=paranoid.operator_environment().get("PATH"))):
                raise ValueError(msgs.EDITOR_NOT_FOUND.said(program=repr(argv[0])))
            return [program, *argv[1:]]
    for name in ("nvim", "vim", "vi", "nano"):
        if program := shutil.which(name):
            return [program]
    raise ValueError(msgs.EDITOR_NOT_CONFIGURED.said())


def _text(editor: InputEditor) -> str:
    """The buffer as a file holds it: its pastes in full, its images' labels."""
    return pastes.shown(pastes.expand(editor.text))


async def edit_buffer(editor: InputEditor, argv: list[str], path: Path | None = None) -> None:
    """Run ``argv`` on ``path`` (default: a temp file holding the buffer) and
    take the file's text. A nonzero exit (vim's :cq) keeps the buffer; images
    come back only for the temp file, where their labels still stand."""
    temp = path is None
    if path is None:
        with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False, encoding="utf-8", dir=paths.tmp_dir()) as fh:
            fh.write(_text(editor))
        path = Path(fh.name)
    try:
        if not await editor.run([*argv, str(path)]) and path.is_file():
            text = pastes.literal(path.read_text(encoding="utf-8").removesuffix("\n"))
            held = pastes.parts(pastes.expand(editor.text)) if temp else []
            # From the end: typed text can read like the label, so an image is the one with as many before it.
            for at in reversed(range(len(held))):
                image = held[at]
                if isinstance(image, pastes.Image) and len(cut := text.split(image)) > 1:
                    before = min("".join(held[:at]).count(image) + 1, len(cut) - 1)
                    text = image.join(cut[:before]) + image.char + image.join(cut[before:])
            editor.text = text
    finally:
        if temp:
            path.unlink(missing_ok=True)


async def run_ex(line: str, editor: InputEditor, *, is_command: Callable[[str], bool],
                 dispatch: Callable[[str], None]) -> None:
    """Run one ex line. ``dispatch`` takes a `/command` line for the table."""
    verb, _, arg = line.strip().removeprefix("/").partition(" ")
    arg = arg.strip()
    if verb in ("q!", "w!", "e!", "x!", "wq!"):
        verb = verb[:-1]
    try:
        if verb in ("w", "wq"):
            file = Path(arg).expanduser() if arg else paths.notes_dir() / BUFFER_FILE
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(_text(editor) + "\n", encoding="utf-8")
            if verb == "wq":
                editor.submit()
            else:
                output.notice(msgs.BUFFER_WRITTEN, stderr=False, flush=False, path=file)
        elif verb == "x":
            editor.submit()
        elif verb == "e":
            await edit_buffer(editor, editor_argv(), Path(arg).expanduser() if arg else None)
        elif verb == "r":
            editor.insert(pastes.literal(Path(arg).expanduser().read_text(encoding="utf-8")))
        elif verb == "n":
            notes = paths.notes_dir() / NOTES_FILE
            argv = [] if arg else editor_argv()
            notes.parent.mkdir(parents=True, exist_ok=True)
            if arg:
                stamp = datetime.now().strftime(fset.setting_value("NOTE_TIMESTAMP_FORMAT"))
                with notes.open("a", encoding="utf-8") as fh:
                    fh.write(f"[{stamp}] {pastes.shown(arg)}\n")
            else:
                notes.touch()
                await editor.run([*argv, str(notes)])
        elif verb == "q":
            dispatch(f"/quit {arg}".rstrip())
        elif is_command(verb.lower()):
            dispatch(f"/{verb} {arg}".rstrip())
        elif shutil.which(verb, path=paranoid.operator_environment().get("PATH")):
            await edit_buffer(editor, [verb, *shlex.split(arg)])
        else:
            output.notice(msgs.EX_UNKNOWN, stderr=False, flush=False, verb=verb)
    except (OSError, UnicodeError, ValueError) as e:
        output.notice(msgs.EX_FAILED, stderr=False, flush=False, verb=verb, error=f"{type(e).__name__}: {e}")
