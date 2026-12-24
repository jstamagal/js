"""Code in the colours of a Pygments style: `coloured` gives each line as runs
of text, each with the codes of the escape that paints it.

Pygments tries the regexes of a lexer's state one by one at every token, a
call each, and compiles all of a lexer's before its first token. Here the
regexes of a state are one regex, which finds the first that matches at once,
compiled when the state is first entered. The tokens are the same.
"""

from __future__ import annotations

import functools
import re
import threading
from collections.abc import Callable, Iterator
from typing import Any

from pygments.lexer import Future, RegexLexer, RegexLexerMeta
from pygments.lexers import get_lexer_by_name
from pygments.styles import get_style_by_name
from pygments.token import Error, Whitespace, _TokenType
from pygments.util import ClassNotFound

from . import fset
from .pieces import Row


class _Regex:
    """The regex of a lexer's rule, called as its `match` is, compiled at the first call."""

    def __init__(self, source: Any, flags: int) -> None:
        self._source, self.flags = source, flags
        self._match: Callable | None = None

    @property
    def source(self) -> str:
        if isinstance(self._source, Future):
            self._source = self._source.get()
        return self._source

    def __call__(self, *where: Any) -> re.Match | None:
        if self._match is None:
            self._match = re.compile(self.source, self.flags).match
        return self._match(*where)


# Flags a regex starts with, for all of it.
_FLAGS = re.compile(r"\(\?([ims]+)\)")
# What reads otherwise beside other regexes: a group called by its number or name, and other flags.
_ALONE = re.compile(r"\\[1-9]|\(\?(?:P|\(|[aiLmsux]+\))")
# A group that keeps what it matched; what is escaped or in a class is no group.
_GROUP = re.compile(r"(\\.|\[\^?\]?(?:\\.|[^\]\\])*\])|\((?!\?)", re.DOTALL)
# The letters of all scripts, as a regex's class spells them out.
_SCRIPTS = re.compile(r"([^\x00-\x7f])(?:-?[^\x00-\x7f]){50,}")


def _steps(lexer: RegexLexer, state: str, ascii_text: bool) -> list[tuple[Callable, dict[str, tuple] | None, tuple]]:
    """The rules of ``state`` in as few regexes as they go in, in order: the
    match of each, and its rules by the name of the empty group that ends
    each, or its one rule. For ``ascii_text`` a regex is without the letters
    that cannot match: compiling them is most of a lexer's first use. They
    are kept with the lexer's own rules."""
    if (kept := lexer._tokens.get((state, ascii_text))) is not None:
        return kept
    steps: list[tuple[Callable, dict[str, tuple] | None, tuple]] = []
    beside: list[str] = []
    rules: dict[str, tuple] = {}

    def close(flags: int) -> None:
        nonlocal beside, rules
        if beside:
            steps.append((re.compile("|".join(beside), flags).match, rules, ()))
        beside, rules = [], {}

    for number, rule in enumerate(lexer._tokens[state]):
        regex = rule[0]
        # Pygments compiles the empty regex of a rule that has none, and the lexers made before this module was loaded.
        source = regex.source if isinstance(regex, _Regex) else regex.__self__.pattern
        if whole := _FLAGS.match(source):
            source = f"(?{whole[1]}:{source[whole.end():]})"
        if lexer.flags & re.VERBOSE or _ALONE.search(source):
            close(lexer.flags)
            steps.append((regex, None, rule))
            continue
        if ascii_text:
            source = _SCRIPTS.sub(r"\1", source)
        # A group costs time in every regex it stands beside; an action reads those of its own regex.
        source = _GROUP.sub(lambda found: found[1] or "(?:", source)
        beside.append(f"(?:{source})(?P<r{number}>)")
        rules[f"r{number}"] = rule
    close(lexer.flags)
    lexer._tokens[state, ascii_text] = steps
    return steps


def _tokens(lexer: RegexLexer, text: str, stack: tuple[str, ...] = ("root",)) -> Iterator[tuple[int, _TokenType, str]]:
    """`RegexLexer.get_tokens_unprocessed`, by `_steps`."""
    ascii_text = text.isascii()
    states = list(stack)
    steps = _steps(lexer, states[-1], ascii_text)
    position, end = 0, len(text)
    while True:
        for match, rules, rule in steps:
            if (found := match(text, position)) is not None:
                break
        else:
            if position >= end:
                return
            if text[position] == "\n":
                states = ["root"]
                steps = _steps(lexer, "root", ascii_text)
                yield position, Whitespace, "\n"
            else:
                yield position, Error, text[position]
            position += 1
            continue
        if rules is not None:
            rule = rules[found.lastgroup]
        regex, action, moves = rule
        if type(action) is _TokenType:
            yield position, action, found[0]
        elif action is not None:
            # It reads the groups of the rule's own regex.
            yield from action(lexer, found if rules is None else regex(text, position))
        position = found.end()
        if moves is None:
            continue
        for move in moves if isinstance(moves, tuple) else (moves,):
            if move == "#push":
                states.append(states[-1])
            elif move == "#pop":
                del states[max(1, len(states) - 1):]
            elif isinstance(move, int):
                del states[max(1, len(states) + move):]
            else:
                states.append(move)
        steps = _steps(lexer, states[-1], ascii_text)


RegexLexerMeta._process_regex = lambda _lexer, source, flags, _state: _Regex(source, flags)  # type: ignore[method-assign]
RegexLexer.get_tokens_unprocessed = _tokens  # type: ignore[method-assign]


def background(style: str) -> str:
    """The codes of the background a Pygments style is for."""
    return fset.codes(get_style_by_name(style).background_color, 48)


class _Codes(dict):
    """The codes of each kind of token in a Pygments style, without ``colour``
    those of its bold, italic and underline. Over a background of its own, the
    codes ``back``, text the style names no colour for is black; the
    terminal's own background, 49, shows through every token."""

    def __init__(self, style: str, back: str, colour: bool) -> None:
        super().__init__()
        self._style, self._back, self._colour = get_style_by_name(style), back, colour

    def __missing__(self, token: _TokenType) -> str:
        if self._style.styles_token(token):
            look, back = self._style.style_for_token(token), self._back
            codes = [code for code, name in (("1", "bold"), ("3", "italic"), ("4", "underline")) if look[name]]
            if self._colour:
                if colour := look["color"] or back and "000000":
                    codes.append(fset.codes(f"#{colour}"))
                if behind := fset.codes(f"#{look['bgcolor']}", 48) if look["bgcolor"] and back != "49" else back:
                    codes.append(behind)
            self[token] = ";".join(codes)
        else:
            self[token] = (self._back if self._colour else "") or self[token.parent]
        return self[token]


_codes = functools.lru_cache(8)(_Codes)
_lexer = functools.lru_cache(16)(get_lexer_by_name)

# Colouring is pure computation on the thread of the tool call it draws: one
# at a time, so that a dozen agents' results leave the REPL's loop its turn at
# the interpreter, and a lexer is compiled once, not once a thread.
_colouring = threading.Lock()


def coloured(code: str, language: str, style: str, back: str = "", tab: int = 0) -> list[Row]:
    """Each line of ``code`` as runs, their codes and their text, over the
    background of the codes ``back``. A tab is out to the next of
    every ``tab`` columns; with 0 it stays a tab. In a ``language`` Pygments
    does not know it is text, which without ``back`` has no colour."""
    with _colouring:
        try:
            lexer = _lexer(language, stripnl=False, ensurenl=False, tabsize=tab)
        except ClassNotFound:
            if not back:
                return [[("", line)] for line in (code.expandtabs(tab) if tab else code).split("\n")]
            lexer = _lexer("text", stripnl=False, ensurenl=False, tabsize=tab)
        codes = _codes(style, back, fset.colour_on())
        lines: list[Row] = [[]]
        for token, text in lexer.get_tokens(code):
            look = codes[token]
            for index, piece in enumerate(text.split("\n")):
                if index:
                    lines.append([])
                if piece:
                    lines[-1].append((look, piece))
        return lines[:code.count("\n") + 1]
