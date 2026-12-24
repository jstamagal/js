"""The REPL's status bar: its styles, the line it draws (model, context, throbber, clock, session), and the tick that repaints it."""

from __future__ import annotations

import asyncio
import functools
import os
import re
from collections.abc import Callable
from pathlib import Path

from prompt_toolkit.styles import Style

from . import fset, messages as msgs, session_store, terminal_background, text_layout
from .toolkit.tool_suites import display_name

TICK_BUSY_S = 0.1
TICK_IDLE_S = 1.0


def status_style() -> str:
    """The bar's prompt_toolkit style: COLOR_STATUS_TEXT on COLOR_STATUS_BACKGROUND."""
    if not fset.colour_on():
        return "bold reverse"
    fg, bg = fset.hexes(("COLOR_STATUS_TEXT", "COLOR_STATUS_BACKGROUND"))
    return " ".join(filter(None, ("bold", fg, f"bg:{bg}" if bg else "")))


def screen_style() -> str:
    """The whole screen's prompt_toolkit style: the terminal's own text, on
    COLOR_BACKGROUND when it is set, else on the terminal's own."""
    if not fset.colour_on():
        return ""
    bg = fset.hex_for("COLOR_BACKGROUND")
    return f"bg:{bg}" if bg else ""


# The background of a band of the screen (the agents pane, the board panel)
# whose own colour is empty, on a screen on a background js does not know:
# a solid band close to black, or close to white under a light theme (one
# whose PALETTE_00, the text slot, is dark).
PANE_BG_DARK = "#1c1c24"
PANE_BG_LIGHT = "#ebebef"
# How far such a band moves from the screen's background: toward white on a
# dark background, toward black on a light one.
PANE_BG_SHIFT = 0.06


def _luminance(colour: str) -> float:
    """WCAG relative luminance of ``#rrggbb``."""
    def channel(value: int) -> float:
        c = value / 255
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
    r, g, b = (int(colour[i:i + 2], 16) for i in (1, 3, 5))
    return 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b)


def _toward(colour: str, target: int, amount: float) -> str:
    return "#" + "".join(f"{round(int(colour[i:i + 2], 16) + (target - int(colour[i:i + 2], 16)) * amount):02x}"
                         for i in (1, 3, 5))


def band_background(own: str) -> str | None:
    """The background of a band of the screen whose colour entry is
    ``own``: that colour, else a hair off the screen's background, lighter
    on a dark one and darker on a light one. The screen's background is
    COLOR_BACKGROUND, else the terminal's own as it reported it
    (`js.terminal_background`); with neither, `PANE_BG_DARK`
    (`PANE_BG_LIGHT` under a light theme). None with colour off."""
    if not fset.colour_on():
        return None
    colour, base, text = fset.hexes((own, "COLOR_BACKGROUND", "PALETTE_00"))
    if colour:
        return colour
    base = base or terminal_background.colour()
    if base:
        dark = _luminance(base) < 0.18
        return _toward(base, 255 if dark else 0, PANE_BG_SHIFT)
    return PANE_BG_LIGHT if text and _luminance(text) < 0.18 else PANE_BG_DARK


def pane_background() -> str | None:
    """The background of a pane that takes the keys (the agents pane):
    `band_background` of COLOR_PANE_BG."""
    return band_background("COLOR_PANE_BG")


def pane_style() -> str:
    """A key-taking pane's prompt_toolkit style: the terminal's own text on
    `pane_background`."""
    bg = pane_background()
    return f"bg:{bg}" if bg else ""


def board_style() -> str:
    """The board panel's prompt_toolkit style: COLOR_BOARD_TEXT (empty is
    the terminal's own) on `band_background` of COLOR_BOARD_BACKGROUND."""
    bg = band_background("COLOR_BOARD_BACKGROUND")
    fg = fset.hex_for("COLOR_BOARD_TEXT") if fset.colour_on() else None
    return " ".join(filter(None, (fg, f"bg:{bg}" if bg else "")))


@functools.lru_cache(maxsize=8)
def status_style_sheet(colours: str) -> Style:
    return Style.from_dict({"status": colours})


def format_count(n: int) -> str:
    """Output tokens as a heartbeat: hundreds under 10k, then one-decimal k."""
    if n < 10_000:
        return f"{n // 100 * 100:,}"
    return f"{n / 1000:.1f}k"


def throbber_frame(now: float) -> str:
    frames = fset.setting_value("SPINNER_FRAMES")
    return frames[int(now / TICK_BUSY_S) % len(frames)] if frames else ""


def turn_centre(status, *, now: float) -> tuple[str, int | None]:
    """(phase, output_tokens) for the bar's centre group from a TurnStatus.

    A retry's wait wins, then a running tool, then compaction, then the wait
    for a request's first byte once it passes a second, then the
    output-token count.
    """
    if status.retry:
        left = max(0.0, status.retry_at - now)
        return msgs.STATUS_RETRY.words(n=status.retry, of=status.retry_of, seconds=left), None
    if status.tool:
        extra = msgs.STATUS_TOOL_EXTRA.words(tool_extra=status.tool_extra) if status.tool_extra else ""
        elapsed = int(max(0.0, now - status.tool_started))
        return msgs.STATUS_TOOL_ELAPSED.words(tool=display_name(status.tool), extra=extra, elapsed=elapsed), None
    if status.compacting:
        return msgs.STATUS_COMPACTING.line(), None
    if status.waiting_since and now - status.waiting_since >= 1:
        return msgs.STATUS_FIRST_BYTE_WAIT.words(waited=msgs.duration(now - status.waiting_since)), None
    return "", status.output_tokens or None


def _width(text: str) -> int:
    """Columns ``text`` takes on the bar (`js.text_layout.cells`)."""
    return text_layout.cells(text)


def _runs(numbers: list[int]) -> list[tuple[int, int]]:
    """Sorted numbers as (lowest, highest) runs of consecutive ones."""
    runs: list[list[int]] = []
    for number in sorted(set(numbers)):
        if runs and number == runs[-1][1] + 1:
            runs[-1][1] = number
        else:
            runs.append([number, number])
    return [(low, high) for low, high in runs]


def number_ranges(numbers: list[int]) -> list[str]:
    """Sorted window numbers as runs, ircII's way: `[2, 3, 4, 7]` is
    `2-4` and `7`."""
    return [f"{low}-{high}" if high > low else str(low) for low, high in _runs(numbers)]


# The runs an activity list keeps once the bar runs short of room.
ACTIVITY_RUNS_SHORT = 3


def activity_numbers(numbers: list[int], runs: int | None = None) -> str:
    """The `[Act: ...]` list's numbers: every run, or the first ``runs`` of
    them and how many windows the rest holds."""
    parts = number_ranges(numbers)
    if runs is None or len(parts) <= runs:
        return ",".join(parts)
    rest = sum(high - low + 1 for low, high in _runs(numbers)[runs:])
    return msgs.STATUS_ACTIVITY_MORE.words(numbers=",".join(parts[:runs]), more=rest)


# What each %-code of STATUS_FORMAT shows: one piece of what the bar knows.
CODES: dict[str, str] = {
    "c": "clock", "n": "window", "r": "route", "p": "provider", "m": "model", "x": "context",
    "b": "spinner", "d": "phase", "o": "output", "v": "below", "a": "activity", "w": "who",
    "g": "agent", "s": "session", "u": "keepalive", "h": "cache", "$": "cost", "t": "cap", "e": "effort",
    "k": "editing", "T": "title", "D": "directory",
}
# Those that show only while a turn runs, and change as it goes.
TURN_CODES = {"b", "d", "o"}
# The codes that start the centred group and the right-aligned one.
CENTRE, RIGHT = "=", "|"
# The bar js draws when STATUS_FORMAT is not set: the bar as it was before it.
DEFAULT_FORMAT = "%c %n %r %x%=%b %d %o%|%v %a %w %u %h %$ %t"
# The top bar js draws when TOPBAR_FORMAT is not set: the chat's title on the
# left, the working directory on the right. TOPBAR_FORMAT none hides it.
TOPBAR_DEFAULT_FORMAT = "%{*COLOR_STATUS_ACCENT}js%C — %T%|%D"
TOPBAR_OFF = "none"

_FORMAT_TOKEN = re.compile(r"%%|%C(\d\d)?|%G|%\{(\*?)([A-Za-z0-9_]*)\}|%(.)|%$", re.DOTALL)

# A piece of a group: literal text, or a code, with the colour in force there.
_Piece = tuple[str, str, str]


def parse_format(fmt: str) -> tuple[list[_Piece], list[_Piece], list[_Piece]]:
    """STATUS_FORMAT ``fmt`` as its left, centre and right groups, each a
    list of ("text", text, colour) and ("code", letter, colour) pieces. `%=`
    starts the centre group and `%|` the right one; `%Cnn`, `%C`, `%{NAME}`
    and `%{*NAME}` colour what follows, as in a /fset format; `%G` is the
    banner glyph and `%%` a `%`. A code js does not know is its text."""
    groups: tuple[list[_Piece], list[_Piece], list[_Piece]] = ([], [], [])
    group, colour, pos = groups[0], "", 0

    def text(value: str) -> None:
        if value:
            group.append(("text", value, colour))

    for match in _FORMAT_TOKEN.finditer(fmt):
        text(fmt[pos:match.start()])
        pos = match.end()
        token, slot, bold, name, code = match.group(0), match.group(1), match.group(2), match.group(3), match.group(4)
        if token == "%%":
            text("%")
        elif token == "%G":
            text(fset.banner_text())
        elif token.startswith("%C"):
            if slot is None:
                colour = ""
            elif int(slot) < fset.PALETTE_SIZE:
                colour = fset.hex_for(fset.palette_name(int(slot))) or ""
            else:
                text(token)
        elif name is not None:
            if fset.is_colour_name(name):
                found = fset.hex_for(fset.name_for(name) or name) or ""
                colour = f"{fset.BOLD_STYLE} {found}".rstrip() if bold else found
            else:
                text(token)
        elif code == CENTRE:
            group = groups[1]
        elif code == RIGHT:
            group = groups[2]
        elif code in CODES:
            group.append(("code", code, colour))
        else:
            text(token)
    text(fmt[pos:])
    return groups


def codes(fmt: str) -> set[str]:
    """The letters of ``fmt``'s %-codes."""
    return {match[4] for match in _FORMAT_TOKEN.finditer(fmt) if match[4]}


def _painted(colour: str, text: str) -> str:
    """``text``, which may carry colour of its own, in ``colour`` wherever its own is reset."""
    if not colour or not text or not fset.colour_on():
        return text
    code = fset.to_ansi([(colour, "\x00")]).split("\x00")[0]
    return code + text.replace(fset.RESET, fset.RESET + code) + fset.RESET


def render_group(pieces: list[_Piece], values: dict[str, str]) -> str:
    """One group of a format with each code's text from ``values``. A code
    with nothing to show takes the spaces before it with it (after it, when
    none are before it), so the pieces around it stay one space apart; the
    group's own leading and trailing spaces go. A tab is one space."""
    out: list[list[str]] = []
    eat = False
    for kind, value, colour in pieces:
        if kind == "text":
            if eat:
                value, eat = value.lstrip(" "), False
            if value:
                out.append(["text", value, colour])
            continue
        shown = values.get(value, "")
        if shown:
            out.append(["code", shown, colour])
            eat = False
            continue
        stripped = False
        while out and out[-1][0] == "text" and out[-1][1].endswith(" "):
            out[-1][1] = out[-1][1].rstrip(" ")
            stripped = True
            if out[-1][1]:
                break
            out.pop()
        eat = not stripped
    while out and out[0][0] == "text":
        out[0][1] = out[0][1].lstrip(" ")
        if out[0][1]:
            break
        out.pop(0)
    while out and out[-1][0] == "text":
        out[-1][1] = out[-1][1].rstrip(" ")
        if out[-1][1]:
            break
        out.pop()
    return "".join(fset.to_ansi([(colour, value)]) if kind == "text" else _painted(colour, value)
                   for kind, value, colour in out).replace("\t", " ")


def status_format() -> str:
    """The format the bar is drawn in: STATUS_FORMAT, else `DEFAULT_FORMAT`."""
    return fset.lookup("STATUS_FORMAT") or DEFAULT_FORMAT


def topbar_format() -> str | None:
    """The format the top bar is drawn in: TOPBAR_FORMAT, else
    `TOPBAR_DEFAULT_FORMAT`; None when TOPBAR_FORMAT is `none`."""
    fmt = fset.lookup("TOPBAR_FORMAT")
    if fmt is None or fmt == "":
        return TOPBAR_DEFAULT_FORMAT
    return None if fmt.strip().lower() == TOPBAR_OFF else fmt


def status_line(
    width: int,
    *,
    clock: str,
    provider: str | None,
    model: str | None,
    context_tokens: int | None,
    phase: str,
    output_tokens: int | None,
    throbber: str,
    agent_id: str | None,
    session_short: str | None,
    cache_pct: int | None,
    cost: str | None = None,
    window: int | None = None,
    activity: list[int] | None = None,
    keepalive: str | None = None,
    below: str | None = None,
    cap: str | None = None,
    effort: str | None = None,
    editing: str | None = None,
    fmt: str | None = None,
    title: str | None = None,
    directory: str | None = None,
) -> str:
    """The status bar as a string of exactly `width` cells, drawn in ``fmt``
    (`status_format` when None, STATUS_FORMAT): its %-codes (`CODES`) in a
    left group, a centred one after `%=` and a right-aligned one after `%|`.

    ``window`` is the number of the window on screen, shown while more than
    one is open; ``activity`` the windows with output not yet seen, shown
    ircII's way, `[Act: 3,5]`, runs of numbers drawn as one, `[Act: 2-9,12]`.
    ``throbber`` is set while a turn runs: the spinner, ``phase`` and the
    output count show only then. ``cost`` is the session's spend
    (`usage_display.status_text`); ``keepalive``, the clock time of the idle
    cache keepalive's next refresh; ``below``, the mark that output has landed
    under a view that does not follow the tail (`STATUS_BELOW`), which gives
    way to nothing, as does ``cap``, what is left of the run's --cap;
    ``effort`` the reasoning effort the next turn asks for;
    ``editing`` the input's editing mode; ``title`` the chat's title (%T)
    and ``directory`` the working directory (%D), which the top bar draws. Each code's text is drawn through
    its /fset format, STATUS_CLOCK and the rest, the clock in
    COLOR_STATUS_ACCENT. Fields that do not fit give way in a fixed order:
    the directory, then the keepalive, then the activity list past its first
    `ACTIVITY_RUNS_SHORT` runs, then cache, then the model's head, then the
    provider, then the centre count, then the cost, then the agent id. The
    session name stays, elided with an ellipsis when it still does not fit.
    """
    if width <= 0:
        return ""
    left_pieces, centre_pieces, right_pieces = parse_format(status_format() if fmt is None else fmt)
    model_text = model or ""
    session_text = session_short or ""
    show = {"keepalive": bool(keepalive), "cache": cache_pct is not None, "provider": bool(provider),
            "count": output_tokens is not None, "agent": bool(agent_id), "cost": bool(cost),
            "activity": True, "directory": True}

    used = {value for pieces in (left_pieces, centre_pieces, right_pieces)
            for kind, value, _colour in pieces if kind == "code"}
    clock_text = msgs.STATUS_CLOCK.line(clock=clock).replace("\t", " ") if "c" in used else ""

    def values() -> dict[str, str]:
        runs = None if show["activity"] else ACTIVITY_RUNS_SHORT
        shown_provider = provider if show["provider"] else ""
        route = "/".join(filter(None, (shown_provider, model_text)))
        shown_agent = agent_id if show["agent"] else ""
        who = "/".join(filter(None, (shown_agent, session_text)))
        busy = bool(throbber)
        pieces: dict[str, Callable[[], str]] = {
            "c": lambda: clock_text,
            "n": lambda: msgs.STATUS_WINDOW.line(number=window) if window is not None else "",
            "r": lambda: msgs.STATUS_ROUTE.line(route=route) if route else "",
            "p": lambda: shown_provider or "",
            "m": lambda: model_text,
            "x": lambda: "" if context_tokens is None else msgs.STATUS_CONTEXT.line(tokens=f"{context_tokens:,}"),
            "b": lambda: msgs.STATUS_SPINNER.line(spinner=throbber) if busy else "",
            "d": lambda: msgs.STATUS_PHASE.line(phase=phase) if busy and phase else "",
            "o": lambda: (msgs.STATUS_REPLY.line(tokens=format_count(output_tokens))
                          if busy and show["count"] and output_tokens is not None else ""),
            "v": lambda: below or "",
            "a": lambda: (msgs.STATUS_ACTIVITY.line(numbers=activity_numbers(activity, runs))
                          if activity else ""),
            "w": lambda: msgs.STATUS_WHO.line(who=who) if who else "",
            "g": lambda: shown_agent or "",
            "s": lambda: session_text,
            "u": lambda: msgs.STATUS_KEEPALIVE.line(at=keepalive) if show["keepalive"] else "",
            "h": lambda: msgs.STATUS_CACHE.line(pct=cache_pct) if show["cache"] else "",
            "$": lambda: msgs.STATUS_COST.line(cost=cost) if show["cost"] else "",
            "t": lambda: msgs.STATUS_CAP.line(left=cap) if cap else "",
            "e": lambda: msgs.STATUS_EFFORT.line(effort=effort) if effort else "",
            "k": lambda: msgs.STATUS_EDITING.line(mode=editing) if editing else "",
            "T": lambda: title or "",
            "D": lambda: (directory or "") if show["directory"] else "",
        }
        # Only the codes the format names are drawn.
        return {code: pieces[code]() for code in used}

    def groups() -> list[str]:
        found = values()
        return [render_group(pieces, found) for pieces in (left_pieces, centre_pieces, right_pieces)]

    def truncate_model() -> None:
        nonlocal model_text
        if len(model_text) > 12:
            model_text = "…" + model_text[-12:]

    steps = (
        lambda: show.update(directory=False),
        lambda: show.update(keepalive=False),
        lambda: show.update(activity=False),
        lambda: show.update(cache=False),
        truncate_model,
        lambda: show.update(provider=False),
        lambda: show.update(count=False),
        lambda: show.update(cost=False),
        lambda: show.update(agent=False),
    )
    texts = groups()
    cells = [_width(text) for text in texts]
    for step in steps:
        if sum(cells) + (4 if texts[1] else 2 if texts[2] else 0) <= width:
            break
        step()
        texts = groups()
        cells = [_width(text) for text in texts]

    left, centre, right = texts
    gap = width - cells[0] - cells[2]
    if centre and gap >= cells[1] + 4:
        before = max(2, (gap - cells[1]) // 2)
        line = left + " " * before + centre + " " * (gap - before - cells[1]) + right
    elif not centre and gap >= (2 if right else 0):
        line = left + " " * gap + right
    else:
        # Still too wide: keep the clock, throbber and session, cut the left group.
        lead = _width(clock_text)
        if window is not None:
            lead += 1 + _width(msgs.STATUS_WINDOW.line(number=window))
        session_text = text_layout.elide(session_text, width - lead - 1 - (cells[1] + 1 if centre else 0))
        left, centre, right = (fset.plain(group) for group in groups())
        tail = " ".join(filter(None, (centre, right)))
        line = " ".join(filter(None, (_cut(left, max(lead, width - _width(tail) - 1)), tail)))
        if _width(line) > width:
            line = _cut(line, width)
        line += " " * (width - _width(line))
    if clock_text and (accent := fset.fg("COLOR_STATUS_ACCENT")):
        line = line.replace(clock_text, f"{accent}{clock_text}{fset.RESET}", 1)
    return line


def session_short(session_file) -> str:
    """The session as the bar names it: its chat's name."""
    if not session_file or str(session_file) == os.devnull:
        return ""
    return session_store.chat_label(Path(session_file))


def _cut(text: str, room: int) -> str:
    """The head of plain ``text`` that fits in ``room`` columns."""
    return text[:text_layout.cut_points(text, max(room, 0), words=False)[0]] if room > 0 else ""


async def tick(refresh: Callable[[], None], busy: Callable[[], bool]) -> None:
    """Call ``refresh``, which redraws a bar that would read otherwise now:
    every 0.1s while `busy()`, else once a second for the clock."""
    while True:
        refresh()
        await asyncio.sleep(TICK_BUSY_S if busy() else TICK_IDLE_S)
