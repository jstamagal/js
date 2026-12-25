"""The terminal's own background colour, as the terminal reports it.

A pane that reads as a band of the screen (the board panel, the agents
pane) is drawn a hair off the screen's background. When COLOR_BACKGROUND is
empty that background is the terminal's own, which js does not draw and so
does not know: the screen sends `ASK` (OSC 11) once as it starts, and
`js.mouse` takes the answer out of the keys whenever it comes.
"""

from __future__ import annotations

import re

ASK = "\x1b]11;?\x1b\\"
_COLOUR = re.compile(r"rgba?:([0-9a-fA-F]{1,4})/([0-9a-fA-F]{1,4})/([0-9a-fA-F]{1,4})")

_colour: str | None = None


def colour() -> str | None:
    """The background the terminal reported, `#rrggbb`; None when it was not asked or did not say."""
    return _colour


def answered(reply: str) -> None:
    """Keep the colour an OSC 11 reply names, one to four hex digits a channel."""
    global _colour
    if found := _COLOUR.search(reply):
        _colour = "#" + "".join(f"{round(int(digits, 16) * 255 / (16 ** len(digits) - 1)):02x}"
                                for digits in found.groups())
