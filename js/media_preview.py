"""Pictures of the media `generate` writes, drawn in the terminal, each the
image itself or a video's first frame (ffmpeg takes it out). Three ways, the
best the terminal takes first (`way`):

kitty   The kitty graphics protocol's Unicode placeholders (kitty, ghostty).
        The image goes to the terminal once (`a=T,U=1`); its rows are text,
        cells of U+10EEEE whose foreground colour is the image's id and whose
        diacritics number the row and column. The terminal draws the picture
        wherever those cells are, so a redraw, a scroll or a fold moves it
        with the text around it.
sixel   (foot) The rows are blank cells marked with the picture's number and
        row (`sixel_marks`); the screen draws the sixel over them after each
        frame that shows them whole (`js.screen`). chafa encodes it.
symbols chafa's coloured character cells, for any other terminal.

Without Pillow, chafa where the way needs it, or ffmpeg for a video, or when
one of them fails, there is no picture."""

from __future__ import annotations

import base64
import fcntl
import io
import math
import os
import random
import struct
import subprocess
import sys
import termios
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

IMAGE_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif"})
VIDEO_SUFFIXES = frozenset({".mp4", ".webm", ".mov", ".mkv"})

PLACEHOLDER = "\U0010eeee"
# The diacritics that number a placeholder's row and column, in order: the
# kitty graphics protocol's rowcolumn-diacritics.txt.
DIACRITICS = (
    "\u0305\u030d\u030e\u0310\u0312\u033d\u033e\u033f\u0346\u034a\u034b\u034c\u0350\u0351\u0352\u0357"
    "\u035b\u0363\u0364\u0365\u0366\u0367\u0368\u0369\u036a\u036b\u036c\u036d\u036e\u036f\u0483\u0484"
    "\u0485\u0486\u0487\u0592\u0593\u0594\u0595\u0597\u0598\u0599\u059c\u059d\u059e\u059f\u05a0\u05a1"
    "\u05a8\u05a9\u05ab\u05ac\u05af\u05c4\u0610\u0611\u0612\u0613\u0614\u0615\u0616\u0617\u0657\u0658"
    "\u0659\u065a\u065b\u065d\u065e\u06d6\u06d7\u06d8\u06d9\u06da\u06db\u06dc\u06df\u06e0\u06e1\u06e2"
    "\u06e4\u06e7\u06e8\u06eb\u06ec\u0730\u0732\u0733\u0735\u0736\u073a\u073d\u073f\u0740\u0741\u0743"
    "\u0745\u0747\u0749\u074a\u07eb\u07ec\u07ed\u07ee\u07ef\u07f0\u07f1\u07f3\u0816\u0817\u0818\u0819"
    "\u081b\u081c\u081d\u081e\u081f\u0820\u0821\u0822\u0823\u0825\u0826\u0827\u0829\u082a\u082b\u082c"
    "\u082d\u0951\u0953\u0954\u0f82\u0f83\u0f86\u0f87\u135d\u135e\u135f\u17dd\u193a\u1a17\u1a75\u1a76"
    "\u1a77\u1a78\u1a79\u1a7a\u1a7b\u1a7c\u1b6b\u1b6d\u1b6e\u1b6f\u1b70\u1b71\u1b72\u1b73\u1cd0\u1cd1"
    "\u1cd2\u1cda\u1cdb\u1ce0\u1dc0\u1dc1\u1dc3\u1dc4\u1dc5\u1dc6\u1dc7\u1dc8\u1dc9\u1dcb\u1dcc\u1dd1"
    "\u1dd2\u1dd3\u1dd4\u1dd5\u1dd6\u1dd7\u1dd8\u1dd9\u1dda\u1ddb\u1ddc\u1ddd\u1dde\u1ddf\u1de0\u1de1"
    "\u1de2\u1de3\u1de4\u1de5\u1de6\u1dfe\u20d0\u20d1\u20d4\u20d5\u20d6\u20d7\u20db\u20dc\u20e1\u20e7"
    "\u20e9\u20f0\u2cef\u2cf0\u2cf1\u2de0\u2de1\u2de2\u2de3\u2de4\u2de5\u2de6\u2de7\u2de8\u2de9\u2dea"
    "\u2deb\u2dec\u2ded\u2dee\u2def\u2df0\u2df1\u2df2\u2df3\u2df4\u2df5\u2df6\u2df7\u2df8\u2df9\u2dfa"
    "\u2dfb\u2dfc\u2dfd\u2dfe\u2dff\ua66f\ua67c\ua67d\ua6f0\ua6f1\ua8e0\ua8e1\ua8e2\ua8e3\ua8e4\ua8e5"
    "\ua8e6\ua8e7\ua8e8\ua8e9\ua8ea\ua8eb\ua8ec\ua8ed\ua8ee\ua8ef\ua8f0\ua8f1\uaab0\uaab2\uaab3\uaab7"
    "\uaab8\uaabe\uaabf\uaac1\ufe20\ufe21\ufe22\ufe23\ufe24\ufe25\ufe26\U00010a0f\U00010a38\U0001d185"
    "\U0001d186\U0001d187\U0001d188\U0001d189\U0001d1aa\U0001d1ab\U0001d1ac\U0001d1ad\U0001d242"
    "\U0001d243\U0001d244"
)

# chafa's options for output kept as text: no terminal probe (its answer
# would land in the REPL's input), no cursor moves, no repeat escapes.
_QUIET = ("--probe=off", "--polite=on", "--relative=off", "--optimize=0", "--animate=off")

# A cell's size in pixels when the terminal does not say.
_CELL = (10, 20)

_lock = threading.Lock()
# Each picture made, by (way, path, mtime, size, columns, rows): the escape
# that sends it to the terminal (kitty's image, the sixel; "" for symbols) and
# its rows of text.
_made: dict[tuple, tuple[str, list[str]]] = {}
# The kitty images already sent to the terminal; each sixel picture's escape
# and rows, by its number.
_sent: set[str] = set()
_sixels: dict[int, tuple[str, int]] = {}
_next_id = random.randrange(0x100000, 0xF00000)

# Where an escape the screen does not draw goes to the terminal; the screen
# binds it (`bind_terminal`). None: nothing does.
_terminal: Callable[[str], None] | None = None


def bind_terminal(write: Callable[[str], None] | None) -> None:
    """Send what the terminal is told outside the screen's text (a kitty
    image) through ``write``."""
    global _terminal
    _terminal = write


def way(choice: Any, environ: Any = None) -> str | None:
    """How pictures are drawn for GENERATE_PREVIEW ``choice``: "kitty",
    "sixel" or "symbols"; None for off. `auto` reads the terminal from the
    environment: kitty and ghostty take kitty, foot sixel, any other
    symbols, and so does tmux, which swallows a kitty image."""
    if choice is False or choice == "off":
        return None
    if choice in ("kitty", "sixel", "symbols"):
        return choice
    environ = os.environ if environ is None else environ
    term = environ.get("TERM", "")
    if not environ.get("TMUX") and (environ.get("KITTY_WINDOW_ID") or term in ("xterm-kitty", "xterm-ghostty")
                                    or environ.get("TERM_PROGRAM") == "ghostty"):
        return "kitty"
    if term == "foot" or term.startswith("foot-"):
        return "sixel"
    return "symbols"


def cell_pixels() -> tuple[int, int] | None:
    """The terminal's cell in pixels, width and height, as it reports them
    (TIOCGWINSZ); None when it does not."""
    for stream in (sys.__stdout__, sys.__stderr__):
        try:
            rows, columns, width, height = struct.unpack(
                "HHHH", fcntl.ioctl(stream.fileno(), termios.TIOCGWINSZ, b"\0" * 8))
        except (AttributeError, OSError, ValueError):
            continue
        if rows and columns and width and height:
            return width // columns, height // rows
    return None


def _frame(path: str) -> bytes | None:
    """A video's first frame as PNG bytes; None without ffmpeg or when it fails."""
    try:
        done = subprocess.run(["ffmpeg", "-v", "error", "-i", path, "-frames:v", "1",
                               "-f", "image2pipe", "-c:v", "png", "-"],
                              stdin=subprocess.DEVNULL, capture_output=True, check=False)
    except OSError:
        return None
    return done.stdout if done.returncode == 0 and done.stdout else None


def _image(path: str) -> Any:
    """The picture of ``path`` as an RGB(A) Pillow image: the image, a
    video's first frame; None for anything else or what cannot be read."""
    suffix = Path(path).suffix.lower()
    source: Any = path
    if suffix in VIDEO_SUFFIXES:
        source = _frame(path)
        if source is None:
            return None
        source = io.BytesIO(source)
    elif suffix not in IMAGE_SUFFIXES:
        return None
    try:
        from PIL import Image

        with Image.open(source) as image:
            image.load()
            return image.convert("RGBA" if "A" in image.getbands() else "RGB")
    except Exception:  # noqa: BLE001 - Pillow missing, or a file it cannot read
        return None


def _fit(size: tuple[int, int], columns: int, rows: int, cell: tuple[int, int]) -> tuple[int, int, int, int]:
    """An image of ``size`` pixels fitted in ``columns`` by ``rows`` cells of
    ``cell`` pixels, never enlarged: its cells and its pixels, each (wide, high).
    The height is whole sixel bands of six pixels."""
    width, height = size
    scale = min(columns * cell[0] / width, rows * cell[1] / height, 1.0)
    pixels_wide = max(1, int(width * scale))
    pixels_high = max(6, int(height * scale) // 6 * 6)
    return (max(1, math.ceil(pixels_wide / cell[0])), max(1, math.ceil(pixels_high / cell[1])),
            pixels_wide, pixels_high)


def _png(image: Any, size: tuple[int, int]) -> bytes:
    out = io.BytesIO()
    image.resize(size).save(out, "PNG")
    return out.getvalue()


def kitty_send(png: bytes, image_id: int, columns: int, rows: int) -> str:
    """The escapes that send ``png`` to the terminal as image ``image_id``
    with a virtual placement of ``columns`` by ``rows`` cells for Unicode
    placeholders, the terminal answering nothing (`q=2`)."""
    data = base64.standard_b64encode(png).decode("ascii")
    chunks = [data[start:start + 4096] for start in range(0, len(data), 4096)] or [""]
    parts = []
    for index, chunk in enumerate(chunks):
        more = int(index < len(chunks) - 1)
        keys = f"a=T,U=1,f=100,q=2,i={image_id},c={columns},r={rows},m={more}" if index == 0 else f"q=2,m={more}"
        parts.append(f"\x1b_G{keys};{chunk}\x1b\\")
    return "".join(parts)


def placeholder_rows(image_id: int, columns: int, rows: int) -> list[str]:
    """The rows of Unicode placeholder cells that show image ``image_id``:
    its id the foreground colour, each row's first cell numbering its row and
    column 0, the cells after it taking the next columns."""
    colour = f"\x1b[38;2;{image_id >> 16 & 255};{image_id >> 8 & 255};{image_id & 255}m"
    return [f"{colour}{PLACEHOLDER}{DIACRITICS[row]}{DIACRITICS[0]}{PLACEHOLDER * (columns - 1)}\x1b[39m"
            for row in range(rows)]


def _kitty(path: str, columns: int, rows: int) -> tuple[str, list[str]] | None:
    global _next_id
    image = _image(path)
    if image is None:
        return None
    wide, high, pixels_wide, pixels_high = _fit(image.size, columns, rows, cell_pixels() or _CELL)
    image_id, _next_id = _next_id, _next_id + 1
    return kitty_send(_png(image, (pixels_wide, pixels_high)), image_id, wide, high), \
        placeholder_rows(image_id, wide, high)


def _sixel_text(image: Any, size: tuple[int, int]) -> str | None:
    """``image`` at ``size`` pixels as chafa's sixel escape; None when chafa fails."""
    try:
        done = subprocess.run(["chafa", "--format=sixels", "--exact-size=on", *_QUIET, "-"],
                              input=_png(image, size), capture_output=True, check=False)
    except OSError:
        return None
    text = done.stdout.decode("ascii", "replace").strip("\n")
    return text if done.returncode == 0 and text.startswith("\x1bP") else None


def sixel_marks(fragments: list[tuple[str, str]]) -> list[tuple[int, int, int]]:
    """The sixel picture rows a line of the screen holds, as prompt_toolkit
    parsed it into (style, text) fragments: (number, row, column of the
    row's first cell) for each."""
    marks: list[tuple[int, int, int]] = []
    column, previous = 0, None
    for style, text in fragments:
        mark = None
        words = style.split()
        if text.isspace() and "hidden" in words:
            colour = next((word for word in words if word.startswith("#") and len(word) == 7), None)
            if colour is not None:
                value = int(colour[1:], 16)
                mark = (value >> 8, value & 255)
        if mark is not None and mark != previous and mark[0] in _sixels:
            marks.append((mark[0], mark[1], column))
        previous = mark
        column += len(text)
    return marks


def sixel(number: int) -> str:
    """The sixel escape of picture ``number``; "" for none."""
    return _sixels.get(number, ("", 0))[0]


def sixel_rows(number: int) -> int:
    """The rows sixel picture ``number`` takes on the screen."""
    return _sixels.get(number, ("", 0))[1]


def has_sixels() -> bool:
    return bool(_sixels)


def _sixel(path: str, columns: int, rows: int) -> tuple[str, list[str]] | None:
    image = _image(path)
    if image is None:
        return None
    wide, high, pixels_wide, pixels_high = _fit(image.size, columns, min(rows, 255), cell_pixels() or _CELL)
    text = _sixel_text(image, (pixels_wide, pixels_high))
    if text is None or len(_sixels) >= 0xFFFF:
        return None
    number = len(_sixels) + 1
    _sixels[number] = (text, high)
    # Each row blank and hidden, its colour the picture's number and the row's.
    return text, [f"\x1b[8;38;2;{number >> 8};{number & 255};{row}m{' ' * wide}\x1b[0m" for row in range(high)]


def _symbols(path: str, columns: int, rows: int) -> tuple[str, list[str]] | None:
    suffix = Path(path).suffix.lower()
    if suffix in IMAGE_SUFFIXES:
        name, data = path, b""
    elif suffix in VIDEO_SUFFIXES and (frame := _frame(path)) is not None:
        name, data = "-", frame
    else:
        return None
    try:
        done = subprocess.run(["chafa", "--format=symbols", "--colors=full", *_QUIET,
                               f"--size={columns}x{rows}", name], input=data, capture_output=True, check=False)
    except OSError:
        return None
    if done.returncode != 0 or not done.stdout.strip():
        return None
    return "", done.stdout.decode("utf-8", "replace").rstrip("\n").split("\n")


_MAKERS = {"kitty": _kitty, "sixel": _sixel, "symbols": _symbols}


def _picture(drawn: str, path: str, columns: int, rows: int) -> tuple[str, list[str]] | None:
    """The picture of ``path`` drawn ``drawn`` way in at most ``columns`` by
    ``rows`` cells: the escape that sends it to the terminal ("" for none) and
    its rows of text. Made once for each file as it stands."""
    try:
        status = os.stat(path)
    except OSError:
        return None
    columns, rows = min(columns, len(DIACRITICS)), min(rows, len(DIACRITICS))
    if columns < 1 or rows < 1:
        return None
    key = (drawn, path, status.st_mtime_ns, status.st_size, columns, rows)
    with _lock:
        if key not in _made:
            made = _MAKERS[drawn](path, columns, rows)
            if made is None:
                return None
            _made[key] = made
        return _made[key]


def screen_rows(path: str, columns: int, rows: int, drawn: str) -> list[str]:
    """The rows of text that show the picture of ``path`` on the screen, at
    most ``columns`` by ``rows`` cells, drawn ``drawn`` way (`way`). A kitty
    image goes to the terminal the screen bound (`bind_terminal`) the first
    time; with none bound it is drawn in symbols. A sixel's rows are blank:
    the screen draws it over them (`sixel_marks`). [] when there is no
    picture."""
    if drawn == "kitty" and _terminal is None:
        drawn = "symbols"
    picture = _picture(drawn, path, columns, rows)
    if picture is None:
        return []
    send, lines = picture
    if drawn == "kitty" and send not in _sent:
        _sent.add(send)
        _terminal(send)  # type: ignore[misc]
    return lines


def show(path: str, columns: int, rows: int, drawn: str, write: Callable[[str], None]) -> None:
    """Write the picture of ``path`` through ``write`` to the terminal at its
    cursor, at most ``columns`` by ``rows`` cells, drawn ``drawn`` way (`way`),
    and end on the line under it. Nothing when there is no picture."""
    picture = _picture(drawn, path, columns, rows)
    if picture is None:
        return
    send, lines = picture
    write(send + "\n" if drawn == "sixel" else send + "".join(line + "\n" for line in lines))
