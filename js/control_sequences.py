"""Strips terminal control sequences from model and tool text; whoever prints
such text calls it, so a binary a model cats cannot leave the terminal needing
`reset`."""

from __future__ import annotations

import re

SGR = re.compile(r"\x1b\[[0-9;]*m")
# Marks a top-level code row so `hang` keeps it at column 0; draws nothing.
CODE_ROW = "\x1b[8;28m"

# Parser states from Paul Williams' "A parser for DEC's ANSI-compatible video
# terminals"; each stop set holds the characters that end that state.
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
# Ground, for a cleaner that keeps the other controls.
_ESCAPE_STOP = re.compile(r"[\x1b\x80-\x9f]")

# ASCII as ground prints it: on long clean text `str.translate` takes a third of a search's time.
_PRINTED = [code if 32 <= code != 127 or code in (9, 10) else None for code in range(128)]
_LONG = 1000

# Where ESC and each C1 introducer lead, from any state, and what follows ESC.
_OPENS = {"\x1b": ESCAPE, "\x9b": CSI, **dict.fromkeys("\x9d\x90\x98\x9e\x9f", STRING)}
_AFTER_ESC = {"[": CSI, **dict.fromkeys("]PX^_", STRING), **dict.fromkeys(map(chr, range(0x20, 0x30)), INTERMEDIATE)}


class StreamCleaner:
    """The DEC/ECMA-48 escape parser, kept across chunks: ground text is passed
    on, sequences and strings (OSC, DCS, SOS, PM, APC) are dropped wherever a
    chunk cuts them. A string never ended comes back from `flush`. ``controls``
    keeps the C0 controls but ESC, for the shell tool's carriage returns."""

    def __init__(self, *, controls: bool = False) -> None:
        self.state = GROUND
        self._string: list[str] = []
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
        held = "".join(self._string)
        self.state, self._string = GROUND, []
        return held if self._controls else _STOP[GROUND].sub("", held)


def clean(text: str, *, controls: bool = False) -> str:
    """Model and tool output as text, never as terminal control sequences
    (`StreamCleaner` over the whole text)."""
    cleaner = StreamCleaner(controls=controls)
    return cleaner.feed(text) + cleaner.flush()
