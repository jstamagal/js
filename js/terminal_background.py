"""The terminal's own background colour, as the terminal reports it.

A pane that reads as a band of the screen (the board panel, the agents
pane) is drawn a hair off the screen's background. When COLOR_BACKGROUND is
empty that background is the terminal's own, which js does not draw and so
does not know: `query` asks the terminal (OSC 11), once, before the screen
starts, and `colour` gives what it said.

The question goes out followed by a request every terminal answers (DA1,
`ESC [ c`), so a terminal that does not answer OSC 11 costs only one round
trip: the read stops at the DA1 reply, or after `QUERY_TIMEOUT_S`. With keys
typed ahead and not yet read, nothing is asked. Keys typed while the answer
comes are kept apart from it (`typed`), for the screen to read first.
"""

from __future__ import annotations

import contextlib
import os
import re
import select
import termios
import time

# How long `query` waits for the terminal's answer at most.
QUERY_TIMEOUT_S = 0.25

_ASK = b"\x1b]11;?\x1b\\\x1b[c"
_ANSWER = re.compile(rb"\x1b\]11;rgba?:([0-9a-fA-F]{1,4})/([0-9a-fA-F]{1,4})/([0-9a-fA-F]{1,4})")
_DA1 = re.compile(rb"\x1b\[\?[0-9;]*c")
# Each whole answer, OSC 11 ended by BEL or ST, and DA1.
_ANSWERS = re.compile(rb"\x1b\]11;[^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[\?[0-9;]*c")

_colour: str | None = None
_typed = ""


def typed() -> str:
    """The keys typed while `query` read the answer, taken: the screen reads them first."""
    global _typed
    keys, _typed = _typed, ""
    return keys


def colour() -> str | None:
    """The background the terminal reported, `#rrggbb`; None when it was not asked or did not say."""
    return _colour


def parse(reply: bytes) -> str | None:
    """The `#rrggbb` an OSC 11 reply names (`rgb:RRRR/GGGG/BBBB`, one to four
    hex digits a channel), or None."""
    found = _ANSWER.search(reply)
    if found is None:
        return None
    channels = []
    for digits in found.groups():
        top = (1 << (4 * len(digits))) - 1
        channels.append(round(int(digits, 16) * 255 / top))
    return "#" + "".join(f"{c:02x}" for c in channels)


def keys_in(reply: bytes) -> str:
    """What came in with the answers that is no answer: keys typed meanwhile."""
    return _ANSWERS.sub(b"", reply).decode("utf-8", "replace")


def query(timeout: float = QUERY_TIMEOUT_S) -> str | None:
    """Ask the controlling terminal for its background and keep the answer
    for `colour`; None when there is no terminal or it does not say. Call it
    before the screen reads the keys: the answer comes in on the input."""
    global _colour, _typed
    try:
        fd = os.open("/dev/tty", os.O_RDWR | os.O_NOCTTY)
    except OSError:
        return None
    try:
        saved = termios.tcgetattr(fd)
    except termios.error:
        os.close(fd)
        return None
    reply = b""
    try:
        quiet = list(saved)
        quiet[3] &= ~(termios.ICANON | termios.ECHO)
        termios.tcsetattr(fd, termios.TCSANOW, quiet)
        if select.select([fd], [], [], 0)[0]:
            # Keys typed ahead wait to be read: they are the screen's, whole.
            return None
        os.write(fd, _ASK)
        deadline = time.monotonic() + timeout
        while (left := deadline - time.monotonic()) > 0:
            ready, _, _ = select.select([fd], [], [], left)
            if not ready:
                break
            chunk = os.read(fd, 1024)
            if not chunk:
                break
            reply += chunk
            if _DA1.search(reply):
                break
    except OSError:
        pass
    finally:
        with contextlib.suppress(termios.error):
            termios.tcsetattr(fd, termios.TCSANOW, saved)
        os.close(fd)
    _colour = parse(reply)
    _typed += keys_in(reply)
    return _colour
