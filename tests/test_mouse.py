"""The mouse in the REPL: the wheel scrolls the window or the pane it is over
and reaches neither the input line nor its history, a drag copies the text js
drew without what js drew around it, and the terminal gets its mouse back.

What a terminal sends is typed into the real screen as its bytes."""

from __future__ import annotations

import asyncio
import base64
import subprocess
import sys
import types

import pytest
from prompt_toolkit.input.vt100_parser import Vt100Parser
from repl_driver import live_screen, painted_rows, until

from js import (
    clipboard,
    copy_rows,
    display,
    fset,
    keys,
    mouse,
    rich_text,
    screen,
    screen_scrollback,
    terminal_background,
    tool_display,
)

UP, DOWN = 64, 65


def _sent(code: int, x: int, y: int, end: str = "M") -> str:
    """The bytes for mouse event ``code`` on cell ``x``, ``y`` counted from 0."""
    return f"\x1b[<{code};{x + 1};{y + 1}{end}"


def _drag(start: tuple[int, int], end: tuple[int, int], modifier: int = 0) -> str:
    return _sent(modifier, *start) + _sent(32 + modifier, *end) + _sent(modifier, *end, "m")


def _type(live, text: str) -> None:
    Vt100Parser(lambda key: live.app.key_processor.feed_multiple([key])).feed_and_flush(text)
    live.app.key_processor.process_keys()
    live.paint()


@pytest.fixture
def copies(monkeypatch):
    """What was copied, in order."""
    taken: list[str] = []

    async def copy(text, *, selected=False):
        assert selected
        taken.append(text)

    monkeypatch.setattr(clipboard, "copy", copy)
    return taken


async def _copied(copies, count: int = 1) -> str:
    await until(lambda: len(copies) == count, "the copy")
    return copies[-1]


def _lines(live, count: int = 200) -> None:
    live.scrollback.append("".join(f"line {n}\n" for n in range(count)))
    live.paint()


def test_the_wheel_moves_the_view_and_leaves_the_input_line_alone():
    async def test():
        async with live_screen() as live:
            _lines(live)
            _type(live, "a draft")
            buffer = live.app.current_buffer
            top, bottom = live.shown()
            for row in (3, live.app.output.get_size().rows - 1):  # over the window, over the input line
                _type(live, _sent(UP, 5, row))
                top, bottom = top - mouse.WHEEL_ROWS, bottom - mouse.WHEEL_ROWS
                assert live.shown() == (top, bottom)
            assert (buffer.text, buffer.cursor_position) == ("a draft", 7)
            live.scrollback.append("more\n")
            live.paint()
            assert live.shown() == (top, bottom)
            _type(live, _sent(DOWN, 5, 3) * 3)
            assert live.scrollback.following()

    asyncio.run(test())


def test_a_wheel_event_inside_a_key_sequence_does_not_end_it():
    async def test():
        async with live_screen() as live:
            _lines(live)
            live.windows.open()
            _type(live, "two words")
            _type(live, "\x17" + _sent(UP, 5, 3) + "2")
            assert live.windows.current == 2
            assert live.app.current_buffer.text == "two words"

    asyncio.run(test())


def test_what_comes_in_two_pieces_is_not_read_as_escape_and_text(monkeypatch):
    monkeypatch.setattr(terminal_background, "_colour", None)
    keymap, _ = keys.parse("bind escape ] redraw\nbind c-w escape [ redraw", "/keys")
    redrawn: list = []

    async def test():
        async with live_screen(keymap=keymap, handler_factory=lambda handlers: {
                **handlers, "redraw": screen.Handler(redrawn.append)}) as live:
            _lines(live)
            bottom, wheel, paste = live.shown()[1], _sent(UP, 20, 3), "\x1b[200~a\x03\x1b[201~"

            async def in_two(sent: str, cuts: range) -> None:
                for cut in cuts:
                    for piece in (sent[:cut], sent[cut:]):
                        live.app.input.send_text(piece)
                        await asyncio.sleep(live.app.ttimeoutlen * 2)
                live.paint()

            await in_two(wheel, range(3, len(wheel)))
            assert live.shown()[1] == bottom - mouse.WHEEL_ROWS * (len(wheel) - 3)
            # The terminal says its background, late and in pieces too: no text, but in a paste.
            answer = "\x1b]11;rgb:fafa/1212/0d0d\x1b\\"
            await in_two(answer, range(1, len(answer)))
            # A key that starts like one, and is bound, acts with nothing behind it.
            assert len(redrawn) == 1
            await in_two("\x1b]\x17\x1b[", range(2, 3))
            assert len(redrawn) == 3
            assert (live.app.current_buffer.text, terminal_background.colour()) == ("", "#fa120d")
            live.app.input.send_text(f"ls\x1b]11;rgb:f/8/0\x07 -l\x1b[200~{answer}\x1b[201~")
            await in_two(paste, range(1, len(paste)))
            assert live.app.current_buffer.text == f"ls -l{answer}" + "a\x03" * (len(paste) - 1)
            assert terminal_background.colour() == "#ff8800"
            # What follows a paste goes before a key of which only the start came with it.
            live.app.current_buffer.reset()
            await in_two(paste + "b\x1b[Dc", range(len(paste) + 3, len(paste) + 4))
            assert live.app.current_buffer.text == "a\x03cb"

    asyncio.run(test())


def test_the_wheel_scrolls_the_window_it_is_over_on_a_split_screen():
    async def test():
        async with live_screen() as live:
            _lines(live)
            other = live.windows.open()
            other.scrollback.append("".join(f"other {n}\n" for n in range(200)))
            live.windows.show(2)
            live.paint()
            first = live.windows.view(1)
            assert live.windows.current == 2
            _type(live, _sent(UP, 5, first.window.y + 1))
            assert not first.scrollback.following() and other.scrollback.following()
            _type(live, _sent(UP, 5, other.window.y + 1))
            assert not other.scrollback.following()

    asyncio.run(test())


def test_the_wheel_over_the_agents_pane_moves_its_row_and_not_the_window():
    async def test():
        moved: list[int] = []
        agents = types.SimpleNamespace(
            shown=True, move=moved.append, fragments=lambda *_: [("", "agents\none\ntwo")], disarm=lambda: None,
            **dict.fromkeys(("toggle", "window", "message_line", "pause", "stop", "toggle_help"), lambda: None))
        async with live_screen(agents=agents) as live:
            _lines(live)
            _type(live, "x")
            row = next(n for n, text in enumerate(painted_rows(live.app)) if text == "two")
            _type(live, _sent(DOWN, 2, row) + _sent(DOWN, 2, row) + _sent(UP, 2, row))
            assert moved == [1, 1, -1]
            assert live.scrollback.following() and live.app.current_buffer.text == "x"

    asyncio.run(test())


def test_the_wheel_goes_through_a_line_taller_than_the_window():
    async def test():
        async with live_screen() as live:
            columns = live.app.output.get_size().columns
            live.scrollback.append("before\n" + "".join(f"{n:<{columns}}" for n in range(100)))
            live.scrollback.flush()
            live.paint()

            def seen():
                return [int(row) for row in painted_rows(live.app) if row.strip().isdigit()]

            assert seen()[-1] == 99
            last = seen()
            while (_type(live, _sent(UP, 5, 3)), now := seen())[1] != last:
                assert last[0] - now[0] <= mouse.WHEEL_ROWS
                last = now
            assert last[0] == 0 and live.shown()[0] == 0
            _type(live, _sent(DOWN, 5, 3) * 101)
            assert seen()[-1] == 99 and live.scrollback.following()

    asyncio.run(test())


def test_a_drag_marks_text_and_letting_go_copies_it_until_a_key_is_pressed(copies):
    async def test():
        async with live_screen() as live:
            _lines(live)
            _type(live, "draft")
            window = live.windows.view(1).window
            rows = painted_rows(live.app)
            _type(live, _sent(0, 5, 10) + _sent(32, 3, 12))
            marked = [n for n, (row, plain) in enumerate(zip(window.over(window.shown), window.shown, strict=True)) if row != plain]
            assert [n + window.y for n in marked] == [10, 11, 12] and copies == []
            _type(live, _sent(0, 3, 12, "m"))
            assert await _copied(copies) == f"{rows[10][5:]}\n{rows[11]}\n{rows[12][:4]}"
            assert live.app.current_buffer.text == "draft"
            assert window.over is not None
            _type(live, "s")
            assert window.over is None and live.app.current_buffer.text == "drafts"
            # A plain click and a drag with Shift held copy nothing.
            _type(live, _sent(0, 5, 10) + _sent(0, 5, 10, "m") + _drag((0, 10), (5, 12), modifier=4))
            assert window.over is None
            await asyncio.sleep(0.01)
            assert len(copies) == 1
            assert live.app.layout.current_buffer.text == "drafts"

    asyncio.run(test())


def test_the_wheel_during_a_drag_takes_the_selection_on(copies):
    async def test():
        async with live_screen() as live:
            _lines(live)
            _type(live, _sent(0, 0, 10))
            first = painted_rows(live.app)[10]
            _type(live, _sent(UP, 0, 10) * 30 + _sent(0, 0, 10, "m"))
            text = await _copied(copies)
            assert int(first.split()[1]) - int(text.split("\n")[0].split()[1]) == 30 * mouse.WHEEL_ROWS
            assert text.count("\n") == 30 * mouse.WHEEL_ROWS

    asyncio.run(test())


def test_a_double_click_copies_a_word_and_a_triple_click_the_whole_broken_line(copies):
    prose = "see /etc/js/settings.json for it, " + "and some more words " * 8 + "to break it"

    async def test():
        async with live_screen() as live:
            live.scrollback.append(display.user_line(prose))
            live.paint()
            row = next(n for n, text in enumerate(painted_rows(live.app)) if "settings" in text)
            click = _sent(0, 12, row) + _sent(0, 12, row, "m")
            _type(live, click + click)
            assert await _copied(copies) == "/etc/js/settings.json"
            _type(live, click)
            assert await _copied(copies, 2) == prose

    asyncio.run(test())


def test_the_middle_button_pastes_what_was_selected(monkeypatch, copies):
    async def nothing_to_ask():
        return None

    monkeypatch.setattr(clipboard, "selection", nothing_to_ask)

    async def test():
        async with live_screen() as live:
            live.scrollback.append("hello there\n")
            live.paint()
            row = painted_rows(live.app).index("hello there")
            _type(live, _drag((0, row), (4, row)))
            await _copied(copies)
            _type(live, _sent(1, 0, row) + _sent(1, 0, row, "m"))
            await until(lambda: live.app.current_buffer.text == "hello", "the paste")

    asyncio.run(test())


ANSWER = """A paragraph that is long enough to be broken into rows at the width of this narrow screen.

- an item that is long enough to be broken into rows at the width of the screen too

> a quote that is long enough to be broken into rows at the width of the screen too

https://example.com/{long}

Run `make all` first.

```python
def f(x):
\treturn x

    y = 1
```
""".format(long="a" * 120)


def _taken(drawn: str) -> str:
    return copy_rows.text_of(drawn.rstrip("\n").split("\n"))


@pytest.mark.parametrize("markdown", [True, False])
def test_a_copied_answer_has_no_margin_and_no_line_break_js_put_in_it(markdown):
    if markdown:
        drawn = display.hang(rich_text.render_markdown(ANSWER, 50), *display.agent_speaker())
    else:
        out: list[str] = []
        plain = display.Display(out.append)
        plain.speaker(*display.agent_speaker())
        for chunk in range(0, len(ANSWER), 7):
            plain.chunk(ANSWER[chunk:chunk + 7])
        plain.end()
        drawn = "".join(out)
    rows = fset.plain(drawn).split("\n")
    assert len(rows) > len(ANSWER.split("\n"))
    lines = _taken(drawn).split("\n")
    assert ANSWER.split("\n")[0] in lines
    item, quote = (next(line for line in lines if word in line) for word in ("an item", "a quote"))
    assert item.endswith("item that is long enough to be broken into rows at the width of the screen too")
    assert quote.removeprefix("> ") == "a quote that is long enough to be broken into rows at the width of the screen too"
    assert "https://example.com/" + "a" * 120 in lines
    if not markdown:
        assert "Run `make all` first." in lines
    else:
        assert "Run make all first." in [line.replace("`", "") for line in lines]
        assert lines[-4:] == ["def f(x):", "\treturn x", "", "    y = 1"]


def test_a_copied_tool_result_has_no_rail_numbers_or_padding():
    output = "short\n" + "x" * 150 + "\n\n    indented  words"
    drawn = tool_display.render_exchange("shell", {"command": "ls"}, output, width=60)
    text, rail = _taken(drawn), fset.setting_value("EXCHANGE_RAIL").strip()
    assert f"\n{output}\n" in f"\n{text}\n"
    assert "ls" in text and not (rail and rail in text)


def test_a_copied_row_of_counted_calls_has_no_indent_and_no_line_break(monkeypatch):
    calls = [tool_display.RunCall(name, args, running=False, failed=name == "shell", exit_code=2 if name == "shell" else None,
                                  tail=("  no such file",) if name == "shell" else ())
             for name, args in (("read", {"path": "a.py"}), ("write", {"path": "b.py", "content": "x"}), ("shell", {"command": "make"}))]
    counted = fset.to_plain(tool_display._run_words(calls, tool_display.Theme()))
    # As wide as the row, which its indent then breaks in two.
    monkeypatch.setattr(tool_display, "block_width", lambda: len(counted))
    drawn = tool_display.render_run(calls)
    assert counted not in fset.plain(drawn)
    lines = _taken(drawn).split("\n")
    assert counted in lines and "  no such file" in lines
    assert any("make" in line and line == line.lstrip() for line in lines if line != counted)


def test_copied_reasoning_is_the_text_as_the_model_wrote_it(monkeypatch):
    monkeypatch.setattr(screen_scrollback.text_layout, "block_width", lambda: 40)
    # The last line: a word as wide as a row, and what comes after it.
    text = "one two three four " * 12 + "\n" + "y" * 100 + " end\n" + "z" * 40 + " and more"
    scrollback = screen_scrollback.Scrollback()
    block = scrollback.reasoning()
    for at in range(0, len(text), 5):
        block.append(text[at:at + 5])
    block.finish()
    written = "\n".join(line.strip() for line in text.split("\n"))
    assert f"\n{written}\n" in f"\n{_taken(scrollback.text)}\n"


def test_copy_asks_the_terminal_when_there_is_no_clipboard_program(monkeypatch):
    for name in ("WAYLAND_DISPLAY", "DISPLAY"):
        monkeypatch.delenv(name, raising=False)

    async def test():
        async with live_screen() as live:
            written: list[str] = []
            monkeypatch.setattr(live.app.output, "write_raw", written.append)
            await clipboard.copy("héllo")
            [asked] = [each for each in written if each.startswith("\x1b]52;")]
            assert base64.b64decode(asked.removeprefix("\x1b]52;c;").rstrip("\x07")).decode() == "héllo"

    asyncio.run(test())


def test_the_terminal_is_asked_for_drags_alone_and_told_to_stop_when_a_program_takes_it(monkeypatch):
    written: list[str] = []

    def reports() -> bool:
        return "".join(written).rfind("1002h") > "".join(written).rfind("1002l")

    async def test():
        async with live_screen() as live:
            monkeypatch.setattr(live.app.output, "write_raw", written.append)
            live.app.renderer.reset()
            live.paint()
            assert reports() and "1003" not in "".join(written)
            during: list[bool] = []
            monkeypatch.setattr(screen.subprocess, "call", lambda argv, env: during.append(reports()) or 0)
            await screen.InputEditor.run(["true"])
            assert during == [False]
            live.paint()
            assert reports()
        assert not reports()

    asyncio.run(test())


KILLED = """
import sys, time
from prompt_toolkit.application import Application
from prompt_toolkit.input import DummyInput
from prompt_toolkit.output.vt100 import Vt100_Output
from js import console, mouse, screen
app = Application(input=DummyInput(), output=Vt100_Output(sys.stdout, lambda: None))
console.STOP_LIMIT_S = 0
console.end_within_limit(mouse.Mouse(app, screen.Windows(), {}).give_back)
time.sleep(20)
"""


def test_a_stuck_js_told_to_end_gives_the_terminal_its_mouse_back_first():
    ended = subprocess.run([sys.executable, "-c", KILLED], capture_output=True, text=True, timeout=30)
    assert ended.returncode == 1, ended.stderr
    assert "\x1b[?1002l" in ended.stdout and "\x1b[?1049l" in ended.stdout


def test_old_style_events_are_read_and_unknown_ones_are_not_events():
    event = mouse.read("\x1b[M" + chr(96) + chr(32 + 5) + chr(32 + 7))
    assert (event.event_type, event.position) == (mouse.MouseEventType.SCROLL_UP, (4, 6))
    assert mouse.read("\x1b[<66;1;1M") is None and mouse.read("\x1b[31m") is None
