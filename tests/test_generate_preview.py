"""Pictures of what `generate` wrote: drawn on the operator's screen and on
`js generate`'s terminal, never in what the model gets. chafa and ffmpeg are
stubbed; the kitty way needs only Pillow."""

from __future__ import annotations

import asyncio
import io
import subprocess
import sys

import pytest
from PIL import Image
from prompt_toolkit.application import create_app_session
from prompt_toolkit.application.current import set_app
from prompt_toolkit.data_structures import Size
from prompt_toolkit.formatted_text import ANSI, to_formatted_text
from prompt_toolkit.history import InMemoryHistory
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output.vt100 import Vt100_Output

from js import entry, fset, generate_cli, media_preview, screen, tool_display
from js.toolkit.core import ToolContext, call_tool
from js.toolkit.registry import build_default_registry

SIXEL = "\x1bPq#0;2;0;0;0#0~~-\x1b\\"
SYMBOLS = "\x1b[38;2;1;2;3;48;2;4;5;6m▀▄\x1b[0m\n\x1b[38;2;7;8;9;48;2;1;1;1m▄▀\x1b[0m\n"


@pytest.fixture
def picture(tmp_path):
    path = tmp_path / "out.png"
    Image.new("RGB", (64, 32), "purple").save(path)
    return path


@pytest.fixture
def sent(monkeypatch):
    """What the screen would send the terminal outside its text."""
    writes: list[str] = []
    monkeypatch.setattr(media_preview, "_terminal", writes.append)
    return writes


@pytest.fixture
def chafa(monkeypatch):
    """chafa stubbed: sixel or symbols, as asked. ``calls`` lists each command."""
    calls: list[list[str]] = []
    real = subprocess.run

    def run(command, *args, **kwargs):
        if command[0] != "chafa":
            return real(command, *args, **kwargs)
        calls.append(command)
        text = SIXEL + "\n" if "--format=sixels" in command else SYMBOLS
        return subprocess.CompletedProcess(command, 0, text.encode(), b"")

    monkeypatch.setattr(media_preview.subprocess, "run", run)
    return calls


@pytest.fixture
def no_chafa(monkeypatch):
    def run(command, *args, **kwargs):
        raise FileNotFoundError(command[0])

    monkeypatch.setattr(media_preview.subprocess, "run", run)


def _exchange(path, way, *, pictures=True, width=60):
    return tool_display.render_exchange(
        "generate", {"operation": "t2i", "prompt": "owl"}, f"{path}\ncost $0.07", width=width,
        settings={"GENERATE_PREVIEW": way, "GENERATE_PREVIEW_ROWS_MAX": 4}, pictures=pictures)


@pytest.mark.parametrize(("environ", "way"), [
    ({"TERM": "xterm-kitty"}, "kitty"),
    ({"TERM": "xterm-256color", "KITTY_WINDOW_ID": "3"}, "kitty"),
    ({"TERM": "xterm-ghostty"}, "kitty"),
    ({"TERM": "xterm-256color", "TERM_PROGRAM": "ghostty"}, "kitty"),
    ({"TERM": "foot"}, "sixel"),
    ({"TERM": "foot-extra"}, "sixel"),
    ({"TERM": "xterm-256color"}, "symbols"),
])
def test_auto_picks_the_way_from_the_terminal(environ, way):
    assert media_preview.way("auto", environ) == way
    assert media_preview.way("symbols", environ) == "symbols"
    assert media_preview.way("off", environ) is None


def test_kitty_sends_the_image_once_and_draws_placeholder_cells(picture, sent):
    shown = _exchange(picture, "kitty")
    again = _exchange(picture, "kitty")

    assert len(sent) == 1 and sent[0].startswith("\x1b_Ga=T,U=1,f=100,q=2,") and sent[0].endswith("\x1b\\")
    image_id = int(sent[0].split(",i=")[1].split(",")[0])
    colour = f"38;2;{image_id >> 16 & 255};{image_id >> 8 & 255};{image_id & 255}m"
    rows = [line for line in shown.split("\n") if media_preview.PLACEHOLDER in line]
    assert rows and len(rows) <= 4
    assert all(colour in row for row in rows)
    # Each row's first cell numbers its row and column 0.
    for number, row in enumerate(rows):
        first = media_preview.PLACEHOLDER + media_preview.DIACRITICS[number] + media_preview.DIACRITICS[0]
        assert first in row
    assert again == shown


def test_sixel_rows_are_blank_marks_of_the_picture(picture, sent, chafa):
    shown = _exchange(picture, "sixel")

    marks = [media_preview.sixel_marks(to_formatted_text(ANSI(line))) for line in shown.split("\n")]
    marks = [mark for line in marks for mark in line]
    assert marks
    number = marks[0][0]
    assert [row for _number, row, _column in marks] == list(range(media_preview.sixel_rows(number)))
    assert media_preview.sixel(number) == SIXEL
    assert not sent


def test_symbols_are_chafa_cells_under_the_exchange(picture, chafa):
    shown = _exchange(picture, "symbols")
    assert "\x1b[38;2;1;2;3;48;2;4;5;6m▀▄" in shown
    assert "--format=symbols" in chafa[0] and "--probe=off" in chafa[0]


@pytest.mark.parametrize("way", ["sixel", "symbols"])
def test_without_chafa_there_is_no_picture(picture, no_chafa, way):
    assert _exchange(picture, way) == _exchange(picture, way, pictures=False)


def test_no_picture_when_off_or_off_screen(picture, sent, chafa):
    plain_text = _exchange(picture, "kitty", pictures=False)
    assert _exchange(picture, "off") == plain_text
    assert media_preview.PLACEHOLDER not in plain_text and "\x1b[8;" not in plain_text
    assert not sent and not chafa


def test_the_model_gets_the_paths_and_no_picture(picture, sent, chafa, monkeypatch, tmp_path):
    monkeypatch.setattr(generate_cli, "run",
                        lambda a, values=None, asks=(): generate_cli.Generated(outputs=[picture], cost_ticks=None))
    tool = build_default_registry().resolve("generate")
    text = call_tool(tool, {"operation": "t2i", "prompt": "owl"}, ToolContext(cwd=tmp_path))
    assert text == str(picture)
    assert not sent and not chafa


def test_a_failed_call_draws_no_picture(picture, sent):
    shown = tool_display.render_exchange("generate", {"operation": "t2i"}, f"ERROR: refused\n{picture}",
                                         width=60, settings={"GENERATE_PREVIEW": "kitty"}, pictures=True)
    assert media_preview.PLACEHOLDER not in shown and not sent


def _screen(rows: int, cols: int):
    written = io.StringIO()
    output = Vt100_Output(written, lambda: Size(rows=rows, columns=cols), term="xterm-256color")
    return written, output


def test_placeholder_cells_are_one_column_each_on_the_screen(picture, sent):
    asyncio.run(_placeholder_cells(picture))


async def _placeholder_cells(picture):
    written, output = _screen(30, 60)
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=output):
        app, scrollback = screen.build_app(prompt="> ", history=InMemoryHistory(), completer=None,
                                           on_line=None, on_interrupt=lambda: None, on_eof=lambda: None)
        scrollback.append(_exchange(picture, "kitty", width=59) + "after\n")
        scrollback.flush()
        with set_app(app):
            app.renderer.render(app, app.layout)
        cells = app.renderer._last_screen.data_buffer
    rows = [y for y in sorted(cells) if any(media_preview.PLACEHOLDER in cell.char for cell in cells[y].values())]
    assert rows
    for number, y in enumerate(rows):
        row = cells[y]
        drawn = [x for x in sorted(row) if media_preview.PLACEHOLDER in row[x].char]
        # One cell a placeholder, side by side; the first carries its numbering.
        assert drawn == list(range(drawn[0], drawn[0] + len(drawn)))
        assert row[drawn[0]].char.endswith(media_preview.DIACRITICS[number] + media_preview.DIACRITICS[0])
        assert all(row[x].char == media_preview.PLACEHOLDER for x in drawn[1:])
    after = rows[-1] + 1
    assert "".join(cells[after][x].char for x in range(60)).strip() == "after"


def test_the_screen_draws_a_sixel_once_where_it_shows_whole(picture, chafa):
    asyncio.run(_sixel_frames(picture))


async def _sixel_frames(picture):
    written, output = _screen(30, 60)
    windows = screen.Windows()
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=output):
        app, scrollback = screen.build_app(prompt="> ", history=InMemoryHistory(), completer=None,
                                           on_line=None, on_interrupt=lambda: None, on_eof=lambda: None,
                                           windows=windows)

        def frame() -> str:
            written.seek(0)
            written.truncate()
            with set_app(app):
                erased = app.renderer._last_screen is None
                app.renderer.render(app, app.layout)
                windows.place_sixels(app, erased)
            return written.getvalue()

        # The view follows the bottom: a line added under the picture moves it up.
        scrollback.append("".join(f"earlier line {n}\n" for n in range(40)))
        exchange = _exchange(picture, "sixel", width=59)
        before = next(line.partition("\x1b[8;")[0] for line in exchange.split("\n") if "\x1b[8;" in line)
        column = len(fset.plain(before))
        scrollback.append(exchange)
        scrollback.flush()
        first = frame()
        assert first.count(SIXEL) == 1
        # Placed at the picture's own column, the cursor kept.
        place = first[first.index("\x1b7"):first.index(SIXEL)]
        assert place.startswith("\x1b7\x1b[") and place.endswith(f";{column + 1}H")
        assert first[first.index(SIXEL) + len(SIXEL):].startswith("\x1b8")
        assert SIXEL not in frame()
        scrollback.append("one more line\n")
        scrollback.flush()
        moved = frame()
        assert moved.count(SIXEL) == 1 and moved[moved.index("\x1b7"):moved.index(SIXEL)] != place
        # Its top row scrolled off: not drawn until it shows whole again.
        scrollback.append("".join(f"later line {n}\n" for n in range(26)))
        scrollback.flush()
        assert SIXEL not in frame()


def test_js_generate_draws_the_picture_on_a_terminal_only(picture, monkeypatch, capsys):
    monkeypatch.setenv("JS_GENERATE_PREVIEW", "kitty")
    monkeypatch.setattr(generate_cli, "run",
                        lambda a, values=None, asks=(): generate_cli.Generated(outputs=[picture], cost_ticks=None))
    assert entry.main(["generate", "--t2i", "-p", "owl"]) == 0
    assert capsys.readouterr().out == f"{picture}\n"

    terminal = io.StringIO()
    terminal.isatty = lambda: True  # type: ignore[method-assign]
    monkeypatch.setattr(sys, "stdout", terminal)
    assert entry.main(["generate", "--t2i", "-p", "owl"]) == 0
    out = terminal.getvalue()
    assert f"{picture}\n" in out and "\x1b_Ga=T,U=1," in out
    # The picture's colour, which holds its number, does not go on after it.
    assert "\x1b[39m" in out[out.rindex(media_preview.PLACEHOLDER):] and out.endswith("\n")


def test_off_draws_nothing_on_a_terminal(picture, monkeypatch):
    monkeypatch.setenv("JS_GENERATE_PREVIEW", "off")
    monkeypatch.setattr(generate_cli, "run",
                        lambda a, values=None, asks=(): generate_cli.Generated(outputs=[picture], cost_ticks=None))
    terminal = io.StringIO()
    terminal.isatty = lambda: True  # type: ignore[method-assign]
    monkeypatch.setattr(sys, "stdout", terminal)
    assert entry.main(["generate", "--t2i", "-p", "owl"]) == 0
    assert terminal.getvalue() == f"{picture}\n"
