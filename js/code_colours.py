"""Code in the colours of a Pygments style, twice as fast as Pygments: a
state's regexes are joined into one, compiled when the state is first entered.

Patches Pygments process-wide through private parts (_process_regex, _tokens);
a Pygments update can break colouring."""

from __future__ import annotations

import functools
import itertools
import operator
import re
import threading
from collections.abc import Callable, Iterator
from typing import Any

from pygments.lexer import Future, RegexLexer, RegexLexerMeta
from pygments.lexers import find_lexer_class_by_name
from pygments.styles import get_style_by_name
from pygments.token import Error, Whitespace, _TokenType
from pygments.util import ClassNotFound

from . import fset
from .pieces import Row


class _Regex:
    """The regex of a lexer's rule, called as its `match` is, compiled at the first call."""

    def __init__(self, source: Any, flags: int) -> None:
        self._source, self._flags = source, flags

    @functools.cached_property
    def source(self) -> str:
        return self._source.get() if isinstance(self._source, Future) else self._source

    @functools.cached_property
    def _match(self) -> Callable:
        return re.compile(self.source, self._flags).match

    def __call__(self, *where: Any) -> re.Match | None:
        return self._match(*where)


_FLAGS = re.compile(r"\(\?([ims]+)\)")
# What reads otherwise beside other regexes: a group called by its number or name, and other flags.
_ALONE = re.compile(r"\\[1-9]|\(\?(?:P|\(|[aiLmsux]+\))")
# A group that keeps what it matched; what is escaped or in a class is no group.
_GROUP = re.compile(r"(\\.|\[\^?\]?(?:\\.|[^\]\\])*\])|\((?!\?)", re.DOTALL)
# Shortens a regex class listing 50 or more non-ASCII letters to its first.
_SCRIPTS = re.compile(r"([^\x00-\x7f])(?:-?[^\x00-\x7f]){50,}")


def _steps(lexer: RegexLexer, state: str, ascii_text: bool) -> list[tuple[Callable, list, tuple | None]]:
    """The rules of ``state`` in as few regexes as they go in: the match of
    each, and its rules by the group that ends each, or its one rule. For ASCII
    text, long runs of non-ASCII letters are cut: slow to compile, no match."""
    if (kept := lexer._tokens.get((state, ascii_text))) is not None:
        return kept
    rules = []
    for rule in lexer._tokens[state]:
        # Pygments compiles the empty regex of a rule that has none, and the lexers made before this module was loaded.
        source = rule[0].source if isinstance(rule[0], _Regex) else rule[0].__self__.pattern
        if whole := _FLAGS.match(source):
            source = f"(?{whole[1]}:{source[whole.end():]})"
        rules.append((bool(lexer.flags & re.VERBOSE or _ALONE.search(source)), source, rule))
    steps = lexer._tokens[state, ascii_text] = []
    for alone, run in itertools.groupby(rules, key=operator.itemgetter(0)):
        _, sources, of = zip(*run)
        if alone:
            steps += [(rule[0], [], rule) for rule in of]
            continue
        if ascii_text:
            sources = [_SCRIPTS.sub(r"\1", source) for source in sources]
        # A capture group slows the joined regexes; an action reads its own regex's groups.
        joined = "|".join(f"(?:{_GROUP.sub(lambda found: found[1] or '(?:', source)})()" for source in sources)
        steps.append((re.compile(joined, lexer.flags).match, [None, *of], None))
    return steps


def _tokens(lexer: RegexLexer, text: str, stack: tuple[str, ...] = ("root",)) -> Iterator[tuple[int, _TokenType, str]]:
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
        regex, action, moves = rule or rules[found.lastindex]
        if type(action) is _TokenType:
            yield position, action, found[0]
        elif action is not None:
            yield from action(lexer, found if rule else regex(text, position))
        position = found.end()
        if moves is None:
            continue
        for move in moves if isinstance(moves, tuple) else (moves,):
            if move == "#push":
                states.append(states[-1])
            elif move == "#pop" or isinstance(move, int):
                del states[max(1, len(states) + (-1 if move == "#pop" else move)):]
            else:
                states.append(move)
        steps = _steps(lexer, states[-1], ascii_text)


RegexLexerMeta._process_regex = lambda _lexer, source, flags, _state: _Regex(source, flags)  # type: ignore[method-assign]
RegexLexer.get_tokens_unprocessed = _tokens  # type: ignore[method-assign]


def background(style: str) -> str:
    return fset.codes(get_style_by_name(style).background_color, 48)


class _Codes(dict):
    """The codes of each kind of token in a Pygments style, without ``colour``
    those of its bold, italic and underline. With ``back``, styled tokens
    without a colour are black; back 49 is the terminal's background."""

    def __init__(self, style: str, back: str, colour: bool) -> None:
        super().__init__()
        self._style, self._back, self._colour = get_style_by_name(style), back, colour

    def __missing__(self, token: _TokenType) -> str:
        if not self._style.styles_token(token):
            self[token] = (self._back if self._colour else "") or self[token.parent]
            return self[token]
        look, back = self._style.style_for_token(token), self._back
        codes = [code for code, name in (("1", "bold"), ("3", "italic"), ("4", "underline")) if look[name]]
        if self._colour:
            if colour := look["color"] or back and "000000":
                codes.append(fset.codes(f"#{colour}"))
            if behind := fset.codes(f"#{look['bgcolor']}", 48) if look["bgcolor"] and back != "49" else back:
                codes.append(behind)
        self[token] = ";".join(codes)
        return self[token]


_codes = functools.lru_cache(8)(_Codes)
_lexer_class = functools.lru_cache(16)(find_lexer_class_by_name)

# Colouring runs one at a time: a lexer is compiled once, not once per thread.
_colouring = threading.Lock()


def coloured(code: str, language: str, style: str, back: str = "", tab: int = 0) -> list[Row]:
    """Each line of ``code`` as runs, their codes and their text. Tabs expand
    to multiples of ``tab`` columns, 0 keeps them; unknown languages become text."""
    with _colouring:
        try:
            kind = _lexer_class(language)
        except ClassNotFound:
            if not back:
                return [[("", line)] for line in (code.expandtabs(tab) if tab else code).split("\n")]
            kind = _lexer_class("text")
        # A new one for each text: some lexers remember the last.
        lexer = kind(stripnl=False, ensurenl=False, tabsize=tab)
        codes = _codes(style, back, fset.colour_on())
        return fset.split_lines([(codes[token], text) for token, text in lexer.get_tokens(code)])[:code.count("\n") + 1]
