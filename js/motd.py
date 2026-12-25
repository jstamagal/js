"""The message of the day: art printed once when the REPL starts.

`MOTD_FILE` names one file of entries in fortune(6) form, `MOTD_DIR` a
directory of art files (TheDraw `.ANS` and the like); one entry or file is
picked at random. Escape codes go to scrollback as they are: colours show
there, cursor moves do not.
"""

from __future__ import annotations

import contextlib
import random
import re
from pathlib import Path

# Ends what the art drew, so its colours do not run on into js's own output.
RESET = "\x1b[0m"


def decode(data: bytes) -> str:
    # A SAUCE record follows the 0x1A byte. What is not UTF-8 is in CP437, the code page TheDraw art is drawn in.
    data = data.split(b"\x1a", 1)[0]
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("cp437")


def entries(text: str) -> list[str]:
    # `^` starts a line after a newline only: art holds form feeds and other
    # bytes str.splitlines would also break on.
    return [entry for entry in re.split(r"^%\r*(?:\n|\Z)", text, flags=re.M) if entry.strip()]


def pick(motd_file: str | None, motd_dir: str | None) -> str | None:
    # IndexError: a file of no entries, or a directory of no files.
    with contextlib.suppress(OSError, IndexError):
        if motd_file:
            return random.choice(entries(decode(Path(motd_file).expanduser().read_bytes())))
        if motd_dir:
            files = [path for path in Path(motd_dir).expanduser().iterdir() if path.is_file()]
            return decode(random.choice(files).read_bytes())
    return None


_SGR = re.compile(r"\x1b\[([0-9;]*)m")
_EMPTY = re.compile(r"(?<!\d)(?=;|$)")
_CODE = re.compile(r"[345]8;(?:5;\d+|2;\d+;\d+;\d+)|\d+")
# What a code turns on, and what one turns off.
_ON = {**{number: number for number in range(1, 10)},
       **dict.fromkeys((*range(30, 39), *range(90, 98)), "text"),
       **dict.fromkeys((*range(40, 49), *range(100, 108)), "behind")}
_OFF = {22: (1, 2), 23: (3,), 24: (4,), 25: (5, 6), 27: (7,), 28: (8,), 29: (9,), 39: ("text",), 49: ("behind",)}


def lines_for_scrollback(text: str) -> str:
    """The scrollback reads each line alone, so each starts with the SGR state in force."""
    state: dict[int | str, str] = {}  # the code of each attribute that is on, of the text's colour and what is behind it
    out: list[str] = []
    for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        out.append((f"\x1b[{';'.join(state.values())}m" if state else "") + line)
        for code in _CODE.findall(";".join(_EMPTY.sub("0", codes) for codes in _SGR.findall(line))):
            number = int(code.partition(";")[0])
            if number == 0:
                state.clear()
            elif number in _ON:
                state[_ON[number]] = code
            for on in _OFF.get(number, ()):
                state.pop(on, None)
    return "\n".join(out)
