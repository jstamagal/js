"""What a copy off the screen takes of the rows js drew: the text, without
the margins, marks and frames around it and without the line breaks js put in
it to fit the width (`js.mouse` copies what was selected).

A renderer says where those are with a mark of no width in the row it lays
out; `marked` makes each an escape that draws nothing, as
`control_sequences.CODE_ROW` is, and `text_of` reads them back.
"""

from __future__ import annotations

import re

from .control_sequences import SGR

# After it comes the row's own text: a line of its own, a line that goes on
# from the row above, which was cut at a space, or one cut inside a word.
LINE, WRAP, SPLIT = "\u2061", "\u2062", "\u2063"
# What comes after it js drew: a rule, the end of a frame, a key hint.
DRAWN = "\u2064"
# Reveal, which changes nothing where nothing is concealed.
_ESCAPES = {LINE: "\x1b[28;28m", WRAP: "\x1b[28;28;28m", SPLIT: "\x1b[28;28;28;28m", DRAWN: "\x1b[28m"}
_START = re.compile("|".join(re.escape(_ESCAPES[mark]) for mark in (LINE, WRAP, SPLIT)))


def marked(text: str) -> str:
    """``text`` as it goes to the screen: its marks as escapes."""
    for mark, escape in _ESCAPES.items():
        text = text.replace(mark, escape)
    return text


def text_of(rows: list[str]) -> str:
    """What a copy of drawn ``rows`` holds."""
    lines: list[list[str]] = []
    for row in rows:
        own, drawn, _ = row.partition(_ESCAPES[DRAWN])
        if drawn and not SGR.sub("", own).strip():
            continue  # js drew the whole row
        text = SGR.sub("", _START.split(own)[-1])
        if not drawn:
            text = text.rstrip()  # what fills the row up to its background's edge
        if lines and _ESCAPES[WRAP] in own:
            lines[-1] += " ", text
        elif lines and _ESCAPES[SPLIT] in own:
            lines[-1].append(text)
        else:
            lines.append([text])
    return "\n".join(map("".join, lines))


def goes_on(row: str) -> bool:
    """Whether ``row`` goes on from the row above it."""
    return _ESCAPES[WRAP] in row or _ESCAPES[SPLIT] in row
