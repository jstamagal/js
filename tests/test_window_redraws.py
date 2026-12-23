"""What output costs the REPL screen: a window on screen asks for a redraw
and many changes between two frames are drawn by one; a hidden window asks
for one only to show its activity mark, renders no live answer block, and
when it is shown holds everything it was sent, at the row it was left."""

from __future__ import annotations

import asyncio
import io
import weakref
from types import SimpleNamespace

from prompt_toolkit.application import create_app_session
from prompt_toolkit.data_structures import Size
from prompt_toolkit.formatted_text import ANSI, to_formatted_text
from prompt_toolkit.history import InMemoryHistory
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output.vt100 import Vt100_Output

from js import display, fset, repl, screen, screen_scrollback
from js.control_sequences import SGR


class _Loop:
    """A writer's loop: every scheduled call runs at once, in order."""

    def call_soon_threadsafe(self, fn, *args) -> None:
        fn(*args)


def _windows() -> tuple[screen.Windows, list[int]]:
    windows = screen.Windows()
    windows.set_main(screen_scrollback.Scrollback())
    asked: list[int] = []
    windows.invalidate = lambda: asked.append(1)
    return windows, asked


def _write_everything(scrollback: screen_scrollback.Scrollback) -> None:
    """A tool round as a subagent draws it, through each of the screen's writers."""
    loop = _Loop()
    out = screen._ScreenStdout(loop, scrollback, io.StringIO())
    thinking = screen.ScreenReasoningDisplay(loop, scrollback, 2)
    exchange = screen.ScreenExchange(loop, scrollback)
    live = screen.ScreenLive(loop, scrollback, SimpleNamespace())
    for n in range(20):
        thinking.append(f"thought {n} ")
    thinking.finish(40)
    live.update("an answer so far\n")
    live.commit("an answer\n")
    exchange.open("● read a.py\n")
    exchange.update("● read a.py\n  │ line\n")
    exchange.close("● read a.py (1 line)\n", "● read a.py\n  │ line\n")
    for n in range(20):
        out.write(f"row {n}\n")
    out.flush()


def test_output_to_a_hidden_window_asks_for_one_redraw_to_mark_it_active():
    windows, asked = _windows()
    hidden = windows.open()
    asked.clear()

    _write_everything(hidden.scrollback)
    _write_everything(hidden.scrollback)

    assert windows.activity() == [hidden.number]
    assert len(asked) == 1


def test_output_to_the_window_on_screen_asks_for_a_redraw():
    windows, asked = _windows()
    shown = windows.open()
    windows.switch(shown.number)
    asked.clear()

    shown.scrollback.append("one row\n")

    assert asked
    assert windows.activity() == []


def test_a_window_shown_after_output_holds_all_of_it_and_follows_its_tail():
    windows, _asked = _windows()
    hidden = windows.open()

    _write_everything(hidden.scrollback)
    windows.switch(hidden.number)

    shown = SGR.sub("", hidden.scrollback.text)
    assert "row 19\n" in shown and "an answer\n" in shown and "read a.py (1 line)" in shown
    assert hidden.scrollback.following()


def test_a_window_scrolled_back_stays_on_its_row_while_output_arrives():
    for hidden in (False, True):
        windows, _asked = _windows()
        view = windows.open()
        windows.switch(view.number)
        for n in range(50):
            view.scrollback.append(f"row {n}\n")
        view.scrollback.scroll(-10)
        row = view.scrollback.line(view.scrollback.cursor_row())
        if hidden:
            windows.switch(1)

        for n in range(50, 60):
            view.scrollback.append(f"row {n}\n")
        windows.switch(view.number)

        assert view.scrollback.line(view.scrollback.cursor_row()) == row, hidden
        assert "row 59" in view.scrollback.text


def test_the_scrollback_keeps_its_line_cap_as_blocks_change_size():
    fset.bind_settings({"SCROLLBACK_LINES_MAX": 30})
    try:
        scrollback = screen_scrollback.Scrollback()
        scrollback.toggle_key = ""
        for n in range(40):
            scrollback.append(f"row {n}\n")
            span = scrollback.exchange_open("● call\n" + "  │ out\n" * (n % 4))
            scrollback.exchange_update(span, "● call\n" + "  │ out\n" * (n % 7))
            scrollback.exchange_close(span, "● call done\n")
            assert scrollback.line_count <= 30
        for n in range(40, 70):
            scrollback.append(f"row {n}\n")

        assert scrollback.text == "".join(f"row {n}\n" for n in range(41, 70))
    finally:
        fset.bind_settings(None)


def test_the_control_draws_each_row_as_it_reads_now():
    scrollback = screen_scrollback.Scrollback()
    control = screen_scrollback.ScrollbackControl(scrollback)
    rows = ["\x1b[1mbold\x1b[0m plain", "\x1b[38;2;1;2;3mcolour\x1b[39m", "plain"]

    def characters(fragments):
        return [(style, character) for style, text in fragments for character in text]

    span = scrollback.exchange_open(rows[1] + "\n")
    scrollback.append(rows[2] + "\n")
    assert characters(control.create_content(80, 10).get_line(0)) == to_formatted_text(ANSI(rows[1]))
    scrollback.exchange_close(span, "\x1b[3mchanged\x1b[0m\n")
    second = control.create_content(80, 10)

    assert characters(second.get_line(0)) == to_formatted_text(ANSI("\x1b[3mchanged\x1b[0m"))
    assert characters(second.get_line(1)) == to_formatted_text(ANSI(rows[2]))


def test_a_frame_of_an_unchanged_scrollback_leaves_nothing_behind():
    scrollback = screen_scrollback.Scrollback()
    control = screen_scrollback.ScrollbackControl(scrollback)
    scrollback.append("one\ntwo\n")
    scrollback.flush()

    # prompt_toolkit adds what each frame measured to the content it drew.
    drawn = weakref.ref(control.create_content(80, 10))
    control.create_content(80, 10)

    assert drawn() is None


class _Live:
    def __init__(self) -> None:
        self.on_screen = False
        self.updates: list[str] = []
        self.commits: list[str] = []
        self.live = ""

    def width(self) -> int:
        return 60

    def shown(self) -> bool:
        return self.on_screen

    def update(self, rendered: str) -> None:
        self.updates.append(rendered)
        self.live = rendered

    def commit(self, rendered: str) -> None:
        self.commits.append(rendered)
        self.live = ""


def _words(live: _Live) -> list[str]:
    """What the surface shows, word by word: the finished text, then the live part."""
    return SGR.sub("", "".join(live.commits) + live.live).split()


def _stream_to(live: _Live, *steps: tuple[bool, str], finish: bool = False) -> None:
    """Stream each step's text, a word a time, with the window on screen or not."""
    async def main() -> None:
        sink = display.Display(lambda _text: None, live=live, refresh_s=0.005)
        for live.on_screen, text in steps:
            for word in text.split(" "):
                sink.chunk(word + " ")
                await asyncio.sleep(0.006)
            await asyncio.sleep(0.02)
        if finish:
            sink.end()

    asyncio.run(main())


ONE, TWO, THREE = "one a b\n\none c d\n\n", "two a b\n\ntwo c d\n\n", "three a b\n\nthree c d\n\n"


def test_an_answer_in_a_hidden_window_is_drawn_once_until_the_window_is_shown():
    live = _Live()
    _stream_to(live, (False, ONE + TWO))
    # The one redraw marks the window as having something new.
    assert len(live.updates) == 1 and live.commits == []

    _stream_to(live := _Live(), (True, ONE), (False, TWO), (False, THREE))
    assert "three" not in _words(live)


def test_a_window_shown_in_the_middle_of_an_answer_shows_all_of_it_in_order():
    live = _Live()
    _stream_to(live, (False, ONE + TWO), (True, ""))
    assert _words(live) == (ONE + TWO).split()

    _stream_to(live := _Live(), (True, ONE), (False, TWO), (True, THREE))
    assert _words(live) == (ONE + TWO + THREE).split()


def test_an_answer_that_ends_in_a_hidden_window_leaves_what_a_shown_one_does():
    text = "# Title\n\n" + ONE + "- item\n- item two\n\n```\ncode\n```\n\n" + TWO
    hidden, shown = _Live(), _Live()
    _stream_to(hidden, (False, text), finish=True)
    _stream_to(shown, (True, text), finish=True)
    assert "".join(hidden.commits) == "".join(shown.commits)
    assert _words(hidden) and hidden.live == ""


def test_a_long_answer_in_a_hidden_window_is_not_all_held(monkeypatch):
    monkeypatch.setattr(display, "HIDDEN_TEXT_MAX", 40)
    live, words = _Live(), ((ONE + TWO + THREE) * 3).split()
    _stream_to(live, (False, (ONE + TWO + THREE) * 3))
    drawn = SGR.sub("", "".join(live.commits)).split()
    assert drawn == words[:len(drawn)]
    assert len(" ".join(words[len(drawn):])) < 60


def test_writes_to_the_window_on_screen_between_two_frames_are_drawn_by_one():
    async def main() -> tuple[int, int]:
        written = io.StringIO()
        output = Vt100_Output(written, lambda: Size(rows=30, columns=100), term="xterm-256color")
        with create_pipe_input() as pipe, create_app_session(input=pipe, output=output):
            app, scrollback = screen.build_app(prompt="> ", history=InMemoryHistory(), completer=None,
                                               on_line=None, on_interrupt=lambda: None, on_eof=lambda: None)
            ready = asyncio.Event()
            task = asyncio.create_task(app.run_async(pre_run=ready.set))
            await ready.wait()
            await asyncio.sleep(0.1)
            before = app.render_counter
            for n in range(500):
                scrollback.append(f"row {n}\n")
            await asyncio.sleep(0.2)
            drawn = app.render_counter - before
            shown = written.getvalue().count("row 499")
            app.exit()
            await task
        return drawn, shown

    drawn, shown = asyncio.run(main())

    assert 1 <= drawn <= 2
    assert shown


def test_the_bar_turns_while_the_window_on_screen_runs_a_turn():
    sup = SimpleNamespace(turn_active=lambda: False)
    window = SimpleNamespace(busy=lambda: True)

    assert repl._bar_turning(sup, SimpleNamespace(on_screen=lambda: None)) is False
    assert repl._bar_turning(SimpleNamespace(turn_active=lambda: True), SimpleNamespace(on_screen=lambda: None))
    assert repl._bar_turning(sup, SimpleNamespace(on_screen=lambda: window))
