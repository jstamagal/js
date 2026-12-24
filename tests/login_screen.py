"""Drive `js auth login`'s screen (`js.login_tui`) headless.

`drive` hands each run of the screen the next string of keys through a pipe;
the screen draws on a terminal that is not there, and the text of every
frame it drew is kept. Keys sent together are handled before the screen
draws again; `DRAW` between them lets it draw. The pipe is closed once its
keys are in, so a run whose keys do not leave the screen ends in EOFError
instead of hanging. Keys still waiting when the screen has left are not
sent: the pipe's descriptor may already be the next run's.
"""

from __future__ import annotations

import contextlib
import threading
import time
import weakref

from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from js import login_tui

UP = "\x1b[A"
DOWN = "\x1b[B"
END = "\x1b[F"
HOME = "\x1b[H"
ENTER = "\r"
# Escape alone: a pause after it, so it is not read as Alt and the next key.
ESC = "\x1b\x00"
SPACE = " "
CLEAR_LINE = "\x15"
# Not a key: a pause for the screen to draw what the keys before it did.
DRAW = "\x00"


class Frames(list):
    """The text of each frame drawn; the pipes close when it goes."""


def drive(monkeypatch, *runs: str) -> Frames:
    """Each run of the screen reads the next of ``runs`` as its keys. Returns
    the list the text of each frame drawn is added to, as the runs go."""
    pending = iter(runs)
    frames = Frames()
    stack = contextlib.ExitStack()

    ended: list[threading.Event] = []

    def terminal():
        keys = next(pending, None)
        assert keys is not None, "js auth login's screen opened more often than the test said"
        done = threading.Event()
        ended.append(done)
        if DRAW not in keys:
            pipe = stack.enter_context(create_pipe_input())
            pipe.send_text(keys)
            pipe.close()
            return pipe, DummyOutput()
        pipe = stack.enter_context(create_pipe_input())

        def feed() -> None:
            for index, chunk in enumerate(keys.split(DRAW)):
                if index:
                    time.sleep(0.2)
                if done.is_set():
                    break
                pipe.send_text(chunk)
            pipe.close()

        threading.Thread(target=feed, daemon=True).start()
        return pipe, DummyOutput()

    run = login_tui.run

    def run_and_end(**where):
        try:
            return run(**where)
        finally:
            ended[-1].set()

    lines = login_tui.LoginScreen.lines

    def recorded(screen, width, height):
        drawn = lines(screen, width, height)
        frames.append("\n".join("".join(text for _part, text in line) for line in drawn))
        return drawn

    weakref.finalize(frames, stack.close)
    monkeypatch.setattr(login_tui, "_terminal", terminal)
    monkeypatch.setattr(login_tui, "run", run_and_end)
    monkeypatch.setattr(login_tui.LoginScreen, "lines", recorded)
    return frames
