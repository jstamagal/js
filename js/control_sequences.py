"""Model and tool text as text, never as terminal control sequences.

Every byte of model or tool output passes `clean()` before a terminal sees it,
so a model that cats a binary cannot leave the terminal needing `reset`.
"""

from __future__ import annotations

import re

# An SGR sequence (CSI ... m): the colour and style a rendered row carries.
SGR = re.compile(r"\x1b\[[0-9;]*m")
# Starts every row of a code block, so `hang` leaves it at column 0. It is an
# escape that conceals and reveals again: where one is left in, it draws nothing.
CODE_ROW = "\x1b[8;28m"

# The states of the DEC/ECMA-48 escape parser (Paul Williams, "A parser for
# DEC's ANSI-compatible video terminals"), those that hide the same characters
# taken as one: a CSI, and a string (OSC, DCS, SOS, PM, APC). Only ground
# prints. For each, the next character that is not simply printed (ground),
# part of the sequence or ignored in it.
GROUND, ESCAPE, INTERMEDIATE, CSI, STRING = "ground", "escape", "intermediate", "csi", "string"
_STOP = {
    # C0 but newline and tab, DEL, C1.
    GROUND: re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]"),
    ESCAPE: re.compile(r"[^\x00-\x17\x19\x1c-\x1f\x7f]"),
    INTERMEDIATE: re.compile(r"[^\x00-\x17\x19\x1c-\x2f\x7f]"),
    CSI: re.compile(r"[^\x00-\x17\x19\x1c-\x3f\x7f]"),
    # What can end it: BEL, CAN, SUB, ESC, C1.
    STRING: re.compile(r"[\x07\x18\x1a\x1b\x80-\x9f]"),
}
# Ground, for a cleaner that keeps the other controls: ESC and C1 only.
_ESCAPE_STOP = re.compile(r"[\x1b\x80-\x9f]")
_UNPRINTED = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")

# ASCII as ground prints it: None for a control, but newline and tab. A long
# text is most often all printed, which `str.translate` sees in a third of a search's time.
_PRINTED = [code if 32 <= code != 127 or code in (9, 10) else None for code in range(128)]
_LONG = 1000

# Where ESC and each C1 introducer lead, from any state, and what follows ESC.
_OPENS = {"\x1b": ESCAPE, "\x9b": CSI, **dict.fromkeys("\x9d\x90\x98\x9e\x9f", STRING)}
_AFTER_ESC = {"[": CSI, **dict.fromkeys("]PX^_", STRING), **dict.fromkeys(map(chr, range(0x20, 0x30)), INTERMEDIATE)}


class StreamCleaner:
    """Model and tool text as text, never as terminal control sequences: the
    DEC/ECMA-48 escape parser, kept across chunks. Ground text is passed on
    (newline and tab with it; every other C0 and C1 control dropped); CSI,
    other escapes and the strings (OSC, DCS, SOS, PM, APC, ended by ST or
    BEL) are dropped whole wherever a chunk cuts them. A string still open
    when the text ends is not a control sequence: its text comes back from
    `flush`. Model and tool text is cleaned here, at intake, and `clean` is
    this run over one whole text, so any chunking cleans the same. With
    ``controls``, ground keeps every C0 control but ESC, and DEL: the shell
    tool's output keeps its carriage returns."""

    def __init__(self, *, controls: bool = False) -> None:
        self.state = GROUND
        self._string: list[str] = []  # the text of a string still open
        self._controls = controls
        self._stop = {**_STOP, GROUND: _ESCAPE_STOP} if controls else _STOP

    def feed(self, text: str) -> str:
        if self.state == GROUND and len(text) >= _LONG and text.isascii() and text.translate(_PRINTED) == text:
            return text
        out: list[str] = []
        position = 0
        while True:
            state = self.state
            stop = self._stop[state].search(text, position)
            passed = text[position:stop.start() if stop else None]
            if state == GROUND:
                out.append(passed)
            elif state == STRING:
                self._string.append(passed)
            if stop is None:
                return "".join(out)
            char, position = stop[0], stop.end()
            self._string = []
            if char in _OPENS:
                self.state = _OPENS[char]
            elif state == ESCAPE and char in _AFTER_ESC:
                self.state = _AFTER_ESC[char]
            else:
                self.state = GROUND
                if char >= "\xa0":
                    # No sequence holds it: the sequence ends and it prints.
                    out.append(char)

    def flush(self) -> str:
        """The text has ended: an escape sequence still open is dropped, and
        the text of a string never ended is passed on."""
        held = "".join(self._string)
        self.state, self._string = GROUND, []
        return held if self._controls else _UNPRINTED.sub("", held)


def clean(text: str, *, controls: bool = False) -> str:
    """Model and tool output as text, never as terminal control sequences
    (`StreamCleaner` over the whole text)."""
    cleaner = StreamCleaner(controls=controls)
    return cleaner.feed(text) + cleaner.flush()
