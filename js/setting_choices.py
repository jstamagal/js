"""The values and bounds settings and /fset entries take; set accepts others where Choices.open."""

from __future__ import annotations

import difflib
import functools
import textwrap
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field

from . import messages as msgs, settings as _s

STEER_MODES: tuple[str, ...] = ("now", "batch", "one")
HISTORY_ORDERS: tuple[str, ...] = ("last", "cwd")
WINDOW_CLOSE_MODES: tuple[str, ...] = ("ended", "seen", "never")
EDITING_MODES: tuple[str, ...] = ("emacs", "vi")
SESSION_SORTS: tuple[str, ...] = ("last", "started", "name", "turns")
GENERATE_PREVIEWS: tuple[str, ...] = ("auto", "kitty", "sixel", "symbols", "off")
# Where `js --bench` works.
FRESH_DIR_MODES: tuple[str, ...] = ("off", "run", "benchmark")
# Anthropic's thinking.display for adaptive thinking: summarized or omitted.
ANTHROPIC_THINKING_DISPLAYS: tuple[str, ...] = ("summarized", "omitted")
JAIL_ROOTS: tuple[str, ...] = ("auto", "full", "system")
ON_OFF: tuple[str, ...] = ("on", "off")


def _number(text: str) -> float | None:
    try:
        return float(text)
    except ValueError:
        return None


@dataclass(frozen=True)
class Choices:
    """open: other values are taken too; the listed ones are only the known ones."""

    values: tuple[str, ...]
    meanings: Mapping[str, msgs.Message] = field(default_factory=dict)
    groups: tuple[tuple[msgs.Message, tuple[str, ...]], ...] = ()
    empty: msgs.Message | None = None
    open: bool = False
    fold_case: bool = True
    source: str = ""

    def _key(self, text: str) -> str:
        return text.lower() if self.fold_case else text

    def match(self, text: str) -> str | None:
        text = text.strip()
        if not text:
            return "" if self.empty is not None else None
        wanted = self._key(text)
        return next((value for value in self.values if self._key(value) == wanted), None)

    def nearest(self, text: str, count: int = 3) -> list[str]:
        wanted = self._key(text.strip())
        number = _number(wanted)
        if number is not None and self.values and all(_number(value) is not None for value in self.values):
            return sorted(self.values, key=lambda value: abs(_number(value) - number))[:count]
        keys = {self._key(value): value for value in self.values}
        prefixed = [value for key, value in keys.items() if key.startswith(wanted) and wanted]
        alike = difflib.get_close_matches(wanted, list(keys), n=count, cutoff=0.0)
        found = list(dict.fromkeys([*prefixed, *(keys[key] for key in alike)]))
        return found[:count]

    def refusal(self, text: str) -> msgs.Said:
        return msgs.EXPECTED_CHOICE.said(value=text.strip(), nearest=", ".join(self.nearest(text)))

    def completions(self, token: str) -> list[str]:
        wanted = self._key(token)
        return sorted({value for value in self.values if self._key(value).startswith(wanted)})


@dataclass(frozen=True)
class Bound:
    low: float | None = None
    high: float | None = None
    above: bool = False

    def admits(self, number: float) -> bool:
        if self.low is not None and (number <= self.low if self.above else number < self.low):
            return False
        return self.high is None or number <= self.high

    def text(self, integer: bool) -> str:
        kind = (msgs.VALUE_INTEGER if integer else msgs.VALUE_NUMBER).words()
        low = None if self.low is None else f"{self.low:g}"
        high = None if self.high is None else f"{self.high:g}"
        if low is not None and high is not None:
            entry = msgs.BOUND_ABOVE_AT_MOST if self.above else msgs.BOUND_FROM_TO
            return entry.words(kind=kind, low=low, high=high)
        if low is not None:
            return (msgs.BOUND_ABOVE if self.above else msgs.BOUND_AT_LEAST).words(kind=kind, low=low)
        return msgs.BOUND_AT_MOST.words(kind=kind, high=high)


_NONNEGATIVE = Bound(low=0)
_POSITIVE_INTEGER = Bound(low=1)
_POSITIVE = Bound(low=0, above=True)
_FRACTION = Bound(low=0, high=1)

# Every number with a limit, by setting.
_SETTING_BOUNDS: dict[str, Bound] = {
    **dict.fromkeys((
        "RETRY_COUNT_MAX", "RETRY_WAIT_MAX", "CONNECT_TIMEOUT", "FIRST_BYTE_TIMEOUT", "STREAM_IDLE_TIMEOUT",
        "OUTPUT_TOKENS_RETRY_MAX", "OUTPUT_RESUMES_MAX",
        "COMPACTION_HEADROOM_TOKENS", "COMPACTION_REPLY_RESERVE_TOKENS", "COMPACTION_KEEP_TOOL_RESULTS",
        "COMPACTION_OVERFLOW_KEEP_TOOL_RESULTS", "COMPACTION_REATTACH_FILES_MAX",
        "COMPACTION_REATTACH_TOKENS_MAX", "COMPACTION_REATTACH_FILE_TOKENS_MAX",
        "COMPACTION_SUMMARY_RESULT_CHARS_MAX", "COMPACTION_CACHE_TTL", "ATTACHMENT_INLINE_MAX",
        "CACHE_KEEPALIVE_IDLE_MAX", "CACHE_KEEPALIVE_COMPACTION_TOKENS_MIN", "TOP_K",
        "SUBAGENT_TREE_MAX", "BOARD_LINES_MAX", "AUTO_TITLE_CHECK",
    ), _NONNEGATIVE),
    **dict.fromkeys((
        "SUBAGENT_DEPTH_MAX", "SUBAGENT_WORKERS_MAX",
        "GENERATE_PREVIEW_ROWS_MAX",
        "TERMINAL_COLUMNS", "TERMINAL_ROWS", "PARALLEL_TOOLS_MAX", "HISTORY_SIZE",
        "CONTEXT_SIZE_UNKNOWN", "COMPACTION_KEEP_RECENT_TOKENS", "COMPACTION_MIN_SAVINGS_TOKENS",
        "COMPACTION_FAILURES_MAX", "COMPACTION_HINT_TIMEOUT", "COMPACTION_SUMMARY_TOKENS_MAX",
        "COMPACTION_SUMMARY_REQUEST_TOKENS_MAX", "COMPACTION_CONSECUTIVE_MAX",
    ), _POSITIVE_INTEGER),
    "MCP_TIMEOUT": _POSITIVE,
    "COMPACTION_CHARS_PER_TOKEN": _POSITIVE,
    # Fractions of the context window.
    **dict.fromkeys(("COMPACTION_WARN_AT", "COMPACTION_START_AT", "COMPACTION_FORCE_AT"),
                    Bound(low=0, high=1, above=True)),
    "COMPACTION_KEEP_RECENT_SHARE": Bound(low=0, high=1),
    "TEMPERATURE": _NONNEGATIVE,
    "TOP_P": _FRACTION,
    "REPETITION_PENALTY": _NONNEGATIVE,
    "PRESENCE_PENALTY": Bound(low=-2, high=2),
    "MIN_P": _FRACTION,
    "XTC_PROBABILITY": _FRACTION,
    "XTC_THRESHOLD": _FRACTION,
    "DRY_MULTIPLIER": _NONNEGATIVE,
    "DRY_BASE": _NONNEGATIVE,
}

_FSET_BOUNDS: dict[str, Bound] = {"MARK_GAP": _NONNEGATIVE}


def _effort() -> Choices:
    from . import reasoning

    return Choices(("off", *reasoning.EFFORT_LADDER[1:]), open=True)


def _anthropic_effort() -> Choices:
    from . import reasoning

    return Choices(reasoning.ANTHROPIC_EFFORTS)


def _paranoid() -> Choices:
    from . import paranoid

    return Choices(paranoid.MODES)


def _rotate_format() -> Choices:
    from . import archive

    return Choices(tuple(archive.FORMATS))


def _provider() -> Choices:
    from . import providers

    return Choices(tuple(sorted(providers.known_provider_ids())), source=msgs.CHOICES_FROM_PROVIDERS.words())


_SETTINGS: dict[str, Callable[[], Choices]] = {
    "STEER_MODE": lambda: Choices(STEER_MODES, meanings={
        "now": msgs.CHOICE_STEER_NOW, "batch": msgs.CHOICE_STEER_BATCH, "one": msgs.CHOICE_STEER_ONE}),
    "HISTORY_ORDER": lambda: Choices(HISTORY_ORDERS, meanings={
        "last": msgs.CHOICE_HISTORY_LAST, "cwd": msgs.CHOICE_HISTORY_CWD}),
    "EDITING_MODE": lambda: Choices(EDITING_MODES),
    "SESSION_SORT": lambda: Choices(SESSION_SORTS),
    "WINDOW_CLOSE": lambda: Choices(WINDOW_CLOSE_MODES, meanings={
        "ended": msgs.CHOICE_WINDOW_CLOSE_ENDED, "seen": msgs.CHOICE_WINDOW_CLOSE_SEEN,
        "never": msgs.CHOICE_WINDOW_CLOSE_NEVER}),
    "GENERATE_PREVIEW": lambda: Choices(GENERATE_PREVIEWS, meanings={
        "auto": msgs.CHOICE_GENERATE_PREVIEW_AUTO, "kitty": msgs.CHOICE_GENERATE_PREVIEW_KITTY,
        "sixel": msgs.CHOICE_GENERATE_PREVIEW_SIXEL, "symbols": msgs.CHOICE_GENERATE_PREVIEW_SYMBOLS,
        "off": msgs.CHOICE_GENERATE_PREVIEW_OFF}),
    "BENCH_FRESH_DIR": lambda: Choices(FRESH_DIR_MODES, meanings={
        "off": msgs.CHOICE_BENCH_OFF, "run": msgs.CHOICE_BENCH_RUN, "benchmark": msgs.CHOICE_BENCH_BENCHMARK}),
    "JAIL_ROOT": lambda: Choices(JAIL_ROOTS, meanings={
        "auto": msgs.CHOICE_JAIL_ROOT_AUTO, "full": msgs.CHOICE_JAIL_ROOT_FULL,
        "system": msgs.CHOICE_JAIL_ROOT_SYSTEM}),
    "ANTHROPIC_THINKING_DISPLAY": lambda: Choices(ANTHROPIC_THINKING_DISPLAYS),
    "ANTHROPIC_REQUIRED_EFFORT": _anthropic_effort,
    "PARANOID_MODE": _paranoid,
    "ROTATE_FORMAT": _rotate_format,
    "EFFORT": _effort,
    "OBSERVER_EFFORT": _effort,
    "PROVIDER": _provider,
}


def _luminance(colour: str) -> float:
    digits = colour.lstrip("#")
    if len(digits) == 3:
        digits = "".join(digit * 2 for digit in digits)
    try:
        red, green, blue = (int(digits[i:i + 2], 16) / 255 for i in (0, 2, 4))
    except ValueError:
        return 1.0
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue


@functools.cache
def _code_styles(names: tuple[str, ...]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """(dark, light): the Pygments styles ``names``, split by background."""
    from pygments.styles import get_style_by_name

    dark: list[str] = []
    light: list[str] = []
    for name in names:
        background = get_style_by_name(name).background_color or "#ffffff"
        (dark if _luminance(background) < 0.5 else light).append(name)
    return tuple(dark), tuple(light)


def _code_style() -> Choices:
    from pygments.styles import get_all_styles

    names = tuple(sorted(get_all_styles()))
    dark, light = _code_styles(names)
    return Choices(names, groups=((msgs.CHOICES_DARK, dark), (msgs.CHOICES_LIGHT, light)),
                   source=msgs.CHOICES_FROM_PYGMENTS.words())


def _theme() -> Choices:
    from . import fset, paths

    return Choices(tuple(fset.themes()), empty=msgs.CHOICE_NO_THEME, fold_case=False,
                   source=msgs.CHOICES_FROM_THEMES.words(searched=paths.searched("themes")))


def _turn_rule() -> Choices:
    from . import fset

    return Choices(tuple(fset.TURN_RULES))


_FSET: dict[str, Callable[[], Choices]] = {
    "CODE_STYLE": _code_style,
    "THEME": _theme,
    "TURN_RULE": _turn_rule,
}


def for_setting(name: str) -> Choices | None:
    spec = _s.spec_for(name)
    if spec is None:
        return None
    make = _SETTINGS.get(spec.key)
    if make is not None:
        return make()
    return Choices(ON_OFF) if spec.type == "bool" else None


def _fset_entry(name: str) -> str:
    from . import fset

    return fset.name_for(name) or name.upper()


def for_fset(name: str) -> Choices | None:
    make = _FSET.get(_fset_entry(name))
    return make() if make is not None else None


def bound_for_setting(name: str) -> Bound | None:
    spec = _s.spec_for(name)
    return _SETTING_BOUNDS.get(spec.key) if spec is not None else None


def bound_for_fset(name: str) -> Bound | None:
    return _FSET_BOUNDS.get(_fset_entry(name))


def setting_integer(name: str) -> bool:
    spec = _s.spec_for(name)
    return spec is not None and spec.type == "int"


def _marked(value: str, current: str | None) -> str:
    return f"[{value}]" if value == current else value


def _empty_word(current: str | None) -> str:
    word = msgs.SETTING_VALUE_NONE.words()
    return f"[{word}]" if current == "" else word


def listing(choices: Choices | None, bound: Bound | None, *, integer: bool,
            current: str | None = None, width: int | None = None) -> list[str]:
    rows: list[tuple[str, str]] = []
    if choices is not None:
        if choices.meanings:
            rows = [(_marked(value, current), choices.meanings[value].words()) for value in choices.values]
            if choices.empty is not None:
                rows.insert(0, (_empty_word(current), choices.empty.words()))
        else:
            groups = choices.groups or ((msgs.CHOICES_KNOWN if choices.open else msgs.CHOICES_ALL,
                                         choices.values),)
            for heading, values in groups:
                words = [_marked(value, current) for value in values]
                if choices.empty is not None and heading is groups[0][0]:
                    words.insert(0, _empty_word(current))
                rows.append((heading.words() + ":", " ".join(words)))
    elif bound is not None:
        rows.append((msgs.CHOICES_TAKES.words() + ":", bound.text(integer)))
    if not rows:
        return []
    label_width = max(len(label) for label, _text in rows)
    lines: list[str] = []
    for label, text in rows:
        head = label.ljust(label_width) + "  "
        if width is None or width <= len(head) + 8:
            lines.append((head + text).rstrip())
            continue
        lines.extend(textwrap.wrap(text, width, initial_indent=head, subsequent_indent=" " * len(head),
                                   break_on_hyphens=False, break_long_words=False) or [head.rstrip()])
    return lines


def setting_listing(name: str, *, current: str | None = None, width: int | None = None) -> list[str]:
    return listing(for_setting(name), bound_for_setting(name), integer=setting_integer(name),
                   current=current, width=width)


def fset_listing(name: str, *, current: str | None = None, width: int | None = None) -> list[str]:
    return listing(for_fset(name), bound_for_fset(name), integer=True, current=current, width=width)
