"""What output costs the REPL screen: a window on screen asks for a redraw
and many changes between two frames are drawn by one; a hidden window asks
for one only to show its activity mark, renders no live answer block, and
when it is shown holds everything it was sent, at the row it was left."""

from __future__ import annotations

import asyncio
import gc
import io
import tracemalloc
from types import SimpleNamespace

from prompt_toolkit.application import create_app_session
from prompt_toolkit.data_structures import Size
from prompt_toolkit.history import InMemoryHistory
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.layout.mouse_handlers import MouseHandlers
from prompt_toolkit.layout.screen import Screen, WritePosition
from prompt_toolkit.output.vt100 import Vt100_Output
from repl_driver import live_screen, painted_rows, pane_on

from js import display, fset, repl, screen, screen_scrollback
from js.control_sequences import SGR


def _windows() -> tuple[screen.Windows, list[int]]:
    windows = screen.Windows()
    windows.set_main(screen_scrollback.Scrollback())
    asked: list[int] = []
    windows.invalidate = lambda: asked.append(1)
    return windows, asked


def _write_everything(scrollback: screen_scrollback.Scrollback) -> None:
    """A tool round as a subagent draws it, through each of the screen's writers."""
    pane = pane_on(scrollback)
    out = screen._ScreenStdout(pane, io.StringIO())
    thinking, exchange = pane.reasoning(), pane.exchange()
    reply = scrollback.reply()
    for n in range(20):
        thinking.append(f"thought {n} ")
    thinking.finish(40)
    reply.update("an answer so far\n")
    reply.commit("an answer\n")
    reply.end()
    exchange.update("● read a.py\n")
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
            span = scrollback.exchange("● call\n" + "  │ out\n" * (n % 4))
            span.update("● call\n" + "  │ out\n" * (n % 7))
            span.close("● call done\n")
            assert scrollback.line_count <= 30
        for n in range(40, 70):
            scrollback.append(f"row {n}\n")

        assert scrollback.text == "".join(f"row {n}\n" for n in range(41, 70))
    finally:
        fset.bind_settings(None)


def _painted(window: screen_scrollback.ScrollbackWindow, columns: int, rows: int) -> list[str]:
    """The rows ``window`` paints, each run of one style as `<style>text`."""
    painted = Screen()
    window.write_to_screen(painted, MouseHandlers(), WritePosition(0, 0, columns, rows), "", False, None)
    drawn = []
    for y in range(rows):
        row, last = "", ""
        for x in range(columns):
            cell = painted.data_buffer[y][x]
            style = cell.style.replace("[transparent]", "").strip()
            row += (f"<{style}>" if style != last else "") + cell.char
            last = style
        drawn.append(row.rstrip())
    return drawn


def test_the_window_draws_each_row_as_it_reads_now():
    scrollback = screen_scrollback.Scrollback()
    window = screen_scrollback.ScrollbackWindow(scrollback)
    span = scrollback.exchange("\x1b[38;2;1;2;3mcolour\x1b[39m\n")
    scrollback.append("plain\n")
    assert _painted(window, 20, 3) == ["<#010203>colour<>", "plain", ""]
    span.close("\x1b[3mchanged\x1b[0m\n")
    assert _painted(window, 20, 3) == ["<italic>changed<>", "plain", ""]


def test_a_row_breaks_at_the_last_column_and_a_wide_character_is_never_split():
    scrollback = screen_scrollback.Scrollback()
    window = screen_scrollback.ScrollbackWindow(scrollback)
    scrollback.append("abcdefgh\nabc漢字\ne\u0301nd e\u0301\n")
    assert _painted(window, 4, 7) == ["abcd", "efgh", "abc", "漢字", "e\u0301nd", "e\u0301", ""]
    # The tail stays on screen however the rows before it broke.
    assert _painted(window, 4, 3) == ["e\u0301nd", "e\u0301", ""]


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


def test_a_tick_redraws_only_when_a_line_on_screen_reads_otherwise():
    clock = {"now": "12:00"}

    async def main() -> None:
        async with live_screen(status=lambda width: f"clock {clock['now']}") as live:
            live.paint()
            asked: list[int] = []
            live.app.invalidate = lambda: asked.append(1)
            for _ in range(5):
                live.windows.refresh()
            assert not asked
            clock["now"] = "12:01"
            live.windows.refresh()
            assert asked

    asyncio.run(main())


def test_what_changes_while_a_tick_reads_the_screen_is_in_its_frame():
    said = {"status": "old", "topbar": "old"}

    def status(width: int) -> str:
        if said["status"] == "new" and said["topbar"] == "old":
            # Another thread's work, after the tick has read the top bar.
            said["topbar"] = "new"
            live_now[0].windows.invalidate()
        return said["status"]

    live_now: list = []

    async def main() -> None:
        async with live_screen(status=status, topbar=lambda width: said["topbar"]) as live:
            live_now.append(live)
            live.paint()
            said["status"] = "new"
            live.windows.refresh()
            live.paint()
            rows = live.app.renderer.last_rendered_screen.data_buffer
            assert "".join(rows[0][x].char for x in range(3)) == "new"

    asyncio.run(main())


def test_keys_read_before_a_frame_lay_the_view_out_once_and_the_frame_draws_it(monkeypatch):
    async def main() -> None:
        async with live_screen() as live:
            live.scrollback.append("".join(f"row {n}\n" for n in range(400)))
            live.paint()
            top, _ = live.shown()
            laid: list[str] = []
            real = screen_scrollback._rows_of
            monkeypatch.setattr(screen_scrollback, "_rows_of", lambda text, *args: laid.append(text) or real(text, *args))
            page = live.windows.page()
            live.windows.scroll(-page)
            live.windows.scroll(-page)
            assert live.shown()[0] == top - 2 * page
            keyed = len(laid)
            live.paint()
            assert live.shown()[0] == top - 2 * page
            assert painted_rows(live.app)[live.windows.main.window.y].startswith(f"row {top - 2 * page}")
            assert keyed == len(laid) == len(set(laid))

    asyncio.run(main())


def test_a_line_added_under_the_view_leaves_the_rows_above_it_unwritten():
    async def main() -> None:
        async with live_screen() as live:
            live.scrollback.append("".join(f"row {n}\n" for n in range(10)))
            live.paint()
            written: list[str] = []
            live.app.output.write = written.append
            live.scrollback.append("another\n")
            live.paint()
            assert "another" in "".join(written)
            assert "row" not in "".join(written)

    asyncio.run(main())


def test_a_bar_that_fails_to_render_leaves_the_rest_of_the_screen_up():
    def broken(width: int) -> str:
        raise RuntimeError("no status")

    async def main() -> None:
        async with live_screen(status=broken, topbar=broken) as live:
            live.scrollback.append("still here\n")
            live.paint()
            assert "still here" in painted_rows(live.app)

    asyncio.run(main())


def test_frames_of_an_unchanged_screen_leave_nothing_behind():
    async def main() -> None:
        async with live_screen() as live:
            live.scrollback.append("".join(f"row {n}\n" for n in range(100)))
            live.paint()
            tracemalloc.start()
            try:
                for _ in range(20):
                    live.app._redraw()
                gc.collect()
                held = tracemalloc.get_traced_memory()[0]
                for _ in range(300):
                    live.app._redraw()
                gc.collect()
                # A UIContent kept over frames left 1.5 MB here: prompt_toolkit
                # adds what each frame measured to it.
                assert tracemalloc.get_traced_memory()[0] - held < 100_000
            finally:
                tracemalloc.stop()

    asyncio.run(main())
