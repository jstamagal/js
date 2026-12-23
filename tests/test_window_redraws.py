"""What output costs the REPL screen: a window on screen asks for a redraw
and many changes between two frames are drawn by one; a hidden window asks
for one only to show its activity mark, renders no live answer block, and
when it is shown holds everything it was sent, at the row it was left."""

from __future__ import annotations

import asyncio
import io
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
    span = scrollback.exchange_open(rows[1] + "\n")
    scrollback.append(rows[2] + "\n")
    assert control.create_content(80, 10).get_line(0) == to_formatted_text(ANSI(rows[1]))
    scrollback.exchange_close(span, "\x1b[3mchanged\x1b[0m\n")
    second = control.create_content(80, 10)

    assert second.get_line(0) == to_formatted_text(ANSI("\x1b[3mchanged\x1b[0m"))
    assert second.get_line(1) == to_formatted_text(ANSI(rows[2]))


class _Live:
    def __init__(self) -> None:
        self.on_screen = False
        self.updates: list[str] = []
        self.commits: list[str] = []

    def width(self) -> int:
        return 60

    def shown(self) -> bool:
        return self.on_screen

    def update(self, rendered: str) -> None:
        self.updates.append(rendered)

    def commit(self, rendered: str) -> None:
        self.commits.append(rendered)


def test_a_hidden_answer_renders_its_open_block_once_its_window_is_shown():
    async def main() -> _Live:
        live = _Live()
        sink = display.Display(lambda _text: None, live=live, refresh_s=0.01)
        for word in "first paragraph done\n\nthe second one is still open".split(" "):
            sink.chunk("text", word + " ")
            await asyncio.sleep(0.02)
        assert live.updates == []
        assert any("first paragraph" in SGR.sub("", text) for text in live.commits)
        live.on_screen = True
        await asyncio.sleep(0.05)
        return live

    live = asyncio.run(main())

    assert "still open" in SGR.sub("", live.updates[-1])


def test_a_hidden_answer_is_not_parsed_at_every_redraw_interval(monkeypatch):
    looked: list[str] = []
    monkeypatch.setattr(display.Display, "_refresh", lambda self: looked.append(self._source))

    async def main() -> tuple[int, int]:
        live = _Live()
        sink = display.Display(lambda _text: None, live=live, refresh_s=0.02)
        counts = []
        for live.on_screen in (False, True):
            looked.clear()
            for _ in range(20):
                sink.chunk("text", "word ")
                await asyncio.sleep(0.021)
            counts.append(len(looked))
        sink.finish()
        return counts[0], counts[1]

    hidden, shown = asyncio.run(main())

    assert 1 <= hidden <= 5
    assert shown > hidden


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
