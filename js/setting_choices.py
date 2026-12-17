"""What a setting or an /fset entry can be set to: the one place that owns it.

`for_setting(NAME)` and `for_fset(NAME)` give a name's `Choices`, the values
it takes, read from where they are defined: the tuples below, the installed
Pygments styles, the theme files found in the layers, the provider table,
the reasoning ladder. Every on/off setting takes on and off.
`bound_for_setting(NAME)` and `bound_for_fset(NAME)` give a number's `Bound`.

`set` and `fset` refuse a value that is not a choice (`Choices.refusal`,
which names the nearest ones) or not inside the bound; `/set NAME`,
`/fset NAME` and `/show NAME` list them (`listing`), with the current value
marked; `/help set NAME` and `/help fset NAME` list them too; Tab completes
them (`Choices.completions`).
"""

from __future__ import annotations

import difflib
import functools
import textwrap
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field

from . import messages as msgs, settings as _s

# What a line typed while a turn runs does.
STEER_MODES: tuple[str, ...] = ("now", "batch", "one")
# The order Up offers prompts in.
HISTORY_ORDERS: tuple[str, ...] = ("last", "cwd")
# When a subagent's window closes by itself once its agent has ended.
WINDOW_CLOSE_MODES: tuple[str, ...] = ("ended", "seen", "never")
# The input line's key bindings.
EDITING_MODES: tuple[str, ...] = ("emacs", "vi")
# The orders the session picker opens in (SESSION_SORT).
SESSION_SORTS: tuple[str, ...] = ("last", "started", "name", "turns")
# How the pictures of what `generate` wrote are drawn (`media_preview.way`).
GENERATE_PREVIEWS: tuple[str, ...] = ("auto", "kitty", "sixel", "symbols", "off")
# How much of a kernel or toolbox call is drawn.
KERNEL_VERBOSITIES: tuple[str, ...] = ("quiet", "normal", "verbose")
# Where `js --bench` works.
FRESH_DIR_MODES: tuple[str, ...] = ("off", "run", "benchmark")
# How an Anthropic model returns adaptive thinking (its `thinking.display`).
ANTHROPIC_THINKING_DISPLAYS: tuple[str, ...] = ("summarized", "omitted")
# What the -C jail shows at / (JAIL_ROOT).
JAIL_ROOTS: tuple[str, ...] = ("auto", "full", "system")
# The levels of a *_DISPLAY setting.
DISPLAY_LEVELS: tuple[str, ...] = ("0", "1", "2", "3")
ON_OFF: tuple[str, ...] = ("on", "off")


def _number(text: str) -> float | None:
    try:
        return float(text)
    except ValueError:
        return None


@dataclass(frozen=True)
class Choices:
    """The values a name takes. ``groups`` splits a long list under
    headings; ``meanings`` says what a value does; ``empty`` is what the
    empty value means when empty is taken too. ``open`` means any other
    value is taken as well: these are the known ones, offered and listed,
    never a reason to refuse. ``source`` says where they were read from."""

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
        """The choice ``text`` names, spelled as the choice; "" for the empty
        value when it is taken; None for anything else."""
        text = text.strip()
        if not text:
            return "" if self.empty is not None else None
        wanted = self._key(text)
        return next((value for value in self.values if self._key(value) == wanted), None)

    def nearest(self, text: str, count: int = 3) -> list[str]:
        """Up to ``count`` choices closest to ``text``: for a number among
        numbers, the nearest in value; else those it starts, then the most
        alike."""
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
        """Why ``text`` is not one of these, naming the nearest choices."""
        return msgs.EXPECTED_CHOICE.said(value=text.strip(), nearest=", ".join(self.nearest(text)))

    def completions(self, token: str) -> list[str]:
        """The choices ``token`` starts (in any case when the choices fold
        case), sorted."""
        wanted = self._key(token)
        return sorted({value for value in self.values if self._key(value).startswith(wanted)})


@dataclass(frozen=True)
class Bound:
    """The numbers a number takes: at least ``low`` (above it when
    ``above``), at most ``high``; None is no limit that side."""

    low: float | None = None
    high: float | None = None
    above: bool = False

    def admits(self, number: float) -> bool:
        if self.low is not None and (number <= self.low if self.above else number < self.low):
            return False
        return self.high is None or number <= self.high

    def text(self, integer: bool) -> str:
        """The numbers this takes, worded: "an integer >= 1"."""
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
        "SUBAGENT_TREE_MAX", "SUBAGENT_CHILDREN_MAX",
    ), _NONNEGATIVE),
    # Integer settings whose readers take only 1 and up.
    **dict.fromkeys((
        "REPLY_TOOL_CALLS_MAX", "SUBAGENT_WORKERS_MAX", "TOOLS_PREVIEW_LINES", "KERNEL_LINES_MAX",
        "GENERATE_PREVIEW_ROWS_MAX",
        "TERMINAL_COLUMNS", "TERMINAL_ROWS", "PARALLEL_TOOLS_MAX", "HISTORY_SIZE", "LSP_TIMEOUT",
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
    # Sampling.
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


def _display_levels(meanings: tuple[msgs.Message, ...]) -> Callable[[], Choices]:
    return lambda: Choices(DISPLAY_LEVELS, meanings=dict(zip(DISPLAY_LEVELS, meanings, strict=True)))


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
    "KERNEL_VERBOSITY": lambda: Choices(KERNEL_VERBOSITIES, meanings={
        "quiet": msgs.CHOICE_KERNEL_QUIET, "normal": msgs.CHOICE_KERNEL_NORMAL,
        "verbose": msgs.CHOICE_KERNEL_VERBOSE}),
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
    "PROVIDER": _provider,
    "REASONING_DISPLAY": _display_levels((
        msgs.CHOICE_REASONING_0, msgs.CHOICE_REASONING_1, msgs.CHOICE_REASONING_2, msgs.CHOICE_REASONING_3)),
    "NET_DISPLAY": _display_levels((
        msgs.CHOICE_NET_0, msgs.CHOICE_NET_1, msgs.CHOICE_NET_2, msgs.CHOICE_NET_3)),
    "TOOLS_DISPLAY": _display_levels((
        msgs.CHOICE_TOOLS_0, msgs.CHOICE_TOOLS_1, msgs.CHOICE_TOOLS_2, msgs.CHOICE_TOOLS_3)),
}


def _luminance(colour: str) -> float:
    """The relative luminance of a `#rgb` or `#rrggbb` colour, 0 to 1."""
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
    """The values setting ``name`` (any case) takes, or None when it is not
    one of a known set."""
    spec = _s.spec_for(name)
    if spec is None:
        return None
    make = _SETTINGS.get(spec.key)
    if make is not None:
        return make()
    return Choices(ON_OFF) if spec.type == "bool" else None


def _fset_entry(name: str) -> str:
    """The /fset entry ``name`` (any case and spelling) names."""
    from . import fset  # fset checks its values here

    return fset.name_for(name) or name.upper()


def for_fset(name: str) -> Choices | None:
    """The values /fset entry ``name`` (any case and spelling) takes, or None."""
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
    return f"[{value}]" if current is not None and value == current else value


def _empty_word(current: str | None) -> str:
    """How the list names the empty value; in brackets when it is current."""
    word = msgs.SETTING_VALUE_NONE.words()
    return f"[{word}]" if current == "" else word


def listing(choices: Choices | None, bound: Bound | None, *, integer: bool,
            current: str | None = None, width: int | None = None) -> list[str]:
    """The lines that list what a name takes: its choices, under their
    headings or each with its meaning, the one equal to ``current`` in
    brackets; or the numbers its bound admits. Wrapped to ``width`` with a
    hanging indent; None leaves each row one line."""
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
    """`listing` for setting ``name``."""
    return listing(for_setting(name), bound_for_setting(name), integer=setting_integer(name),
                   current=current, width=width)


def fset_listing(name: str, *, current: str | None = None, width: int | None = None) -> list[str]:
    """`listing` for /fset entry ``name``."""
    return listing(for_fset(name), bound_for_fset(name), integer=True, current=current, width=width)
