"""What stands in the input line besides typed text: large pastes and clipboard
images.

Each of them is a `Part`, kept here for the life of the process and held in
the line as one character of its own from a private plane of Unicode. The
screen draws the part's label in its place (`PartLabels`): `[paste #N +X lines]`,
`[paste #N X chars]` when only the character limit is passed, or `[image #N]`.
So Backspace takes a part whole, a line recalled from history still holds it,
and text that reads like a label is only text. `parts` is the one reader of
such a line; `expand` puts the pastes back and `shown` puts labels in.

A bracketed paste of more than `PASTE_COLLAPSE_LINES` lines, or more than
`PASTE_COLLAPSE_CHARS` characters, becomes a part (pi's editor).
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping

from prompt_toolkit.enums import DEFAULT_BUFFER
from prompt_toolkit.formatted_text.utils import fragment_list_to_text
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout.processors import Processor, Transformation, TransformationInput
from prompt_toolkit.layout.utils import explode_text_fragments

from . import messages as msgs, settings as _settings

# The characters parts take, in the order they are kept: plane 16's private
# use up to U+10EEEE, which kitty draws pictures with.
_FIRST = 0x100000
_PART = re.compile("([\U00100000-\U0010eeed])")


class Part(str):
    """One part of the input line that is not typed text: its label as text,
    the `char` that stands for it in the line, and what it holds."""

    char: str
    content: str | bytes


class Paste(Part):
    content: str


class Image(Part):
    content: bytes


_kept: list[Part] = []


def _keep(kind: type[Part], label: Callable[[int], str], content: str | bytes) -> str:
    part = kind(label(1 + sum(isinstance(kept, kind) for kept in _kept)))
    part.char, part.content = chr(_FIRST + len(_kept)), content
    _kept.append(part)
    return part.char


def keep(text: str, line_limit: int) -> str:
    """Keep the paste ``text``; the character that stands for it."""
    lines = text.count("\n") + 1

    def label(n: int) -> str:
        if 0 < line_limit < lines:
            return msgs.PASTE_MARKER_LINES.format(n=n, lines=lines)
        return msgs.PASTE_MARKER_CHARACTERS.format(n=n, value=len(text))
    return _keep(Paste, label, text)


def keep_image(data: bytes) -> str:
    """Keep the image ``data``; the character that stands for it."""
    return _keep(Image, lambda n: msgs.IMAGE_PLACEHOLDER.format(n=n), data)


def kept_image(label: str, size: int, data: bytes | None) -> str | None:
    """The character of the image kept as ``label``, with ``size`` bytes, or
    holding ``data`` when that is known."""
    return next((part.char for part in _kept if isinstance(part, Image) and part == label
                 and (len(part.content) == size if data is None else part.content == data)), None)


def image_labels(text: str) -> list[str]:
    """What reads like the label of a pasted image in ``text``."""
    return re.findall(re.escape(msgs.IMAGE_PLACEHOLDER.format(n=0)).replace("0", r"\d+"), text)


def parts(line: str) -> list[str]:
    """``line`` cut into its runs of text and its `Part`s, in order."""
    return [_kept[at] if _PART.match(piece) and (at := ord(piece[0]) - _FIRST) < len(_kept) else piece
            for piece in _PART.split(line) if piece]


def expand(line: str) -> str:
    """``line`` with its pastes put back, as it is sent; an image stays the
    character `attach.split_repl_attachments` attaches it by."""
    return "".join(part.content if isinstance(part, Paste) else part.char if isinstance(part, Image) else part
                   for part in parts(line))


def collapse(text: str) -> str:
    """``text`` with each paste it holds whole made its character again:
    `expand` undone. A line loses the space around it when it is sent."""
    for part in sorted(_kept, key=lambda part: len(part.content), reverse=True):
        if isinstance(part, Paste) and (content := part.content.strip()):
            text = text.replace(content, part.char)
    return text


def shown(line: str) -> str:
    """``line`` with each part's label in its place."""
    return "".join(parts(line))


def literal(text: str) -> str:
    """``text`` from outside js as the line takes it: its line endings made
    `\\n`, as prompt_toolkit does, and no character a part could have."""
    return _PART.sub("\ufffd", text.replace("\r\n", "\n").replace("\r", "\n"))


def collapses(text: str, line_limit: int, char_limit: int) -> bool:
    """Whether a paste of ``text`` becomes a part. A limit of 0 is no limit."""
    return 0 < line_limit < text.count("\n") + 1 or 0 < char_limit < len(text)


def insert(buffer, data: str, settings: Mapping | None) -> None:
    """Insert pasted ``data`` at the cursor: a part for a large paste into
    the input line (the buffer named DEFAULT_BUFFER), the text itself
    otherwise, as in the ex line and the history search."""
    text = literal(data)
    line_limit = int(_settings.knob(settings, "PASTE_COLLAPSE_LINES") or 0)
    char_limit = int(_settings.knob(settings, "PASTE_COLLAPSE_CHARS") or 0)
    if buffer.name == DEFAULT_BUFFER and collapses(text, line_limit, char_limit):
        text = keep(text, line_limit)
    buffer.insert_text(text)


def key_bindings(get_settings: Callable[[], Mapping | None]) -> KeyBindings:
    """The bracketed-paste binding; limits are read on every paste."""
    kb = KeyBindings()

    @kb.add(Keys.BracketedPaste)
    def _paste(event) -> None:
        insert(event.current_buffer, event.data, get_settings())

    return kb


class PartLabels(Processor):
    """Draws each part of an input buffer's line as its label. The cursor
    steps over a label as the one character it is."""

    def apply_transformation(self, transformation_input: TransformationInput) -> Transformation:
        fragments = transformation_input.fragments
        if _PART.search(fragment_list_to_text(fragments)) is None:
            return Transformation(fragments)
        drawn, starts, at = [], [], 0
        for style, char, *_ in explode_text_fragments(fragments):
            text = shown(char)
            drawn.append((style, text))
            starts.append(at)
            at += len(text)

        def source_to_display(position: int) -> int:
            return starts[position] if position < len(starts) else at + position - len(starts)

        def display_to_source(position: int) -> int:
            if position >= at:
                return len(starts) + position - at
            return next(n for n in reversed(range(len(starts))) if starts[n] <= position)

        return Transformation(drawn, source_to_display, display_to_source)
