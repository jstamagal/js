"""STATUS_FORMAT: the status bar the owner writes in js's %-codes (`/fset
STATUS_FORMAT`). The default draws the bar exactly as the code before the
format did (kept below as the oracle), a code js does not know shows as
written, and the format is live."""

from __future__ import annotations

import itertools
import random

import pytest

from js import fset, messages as msgs, setcmd, status_bar

# The bar as js drew it before STATUS_FORMAT: `status_bar.status_line` and the
# screen's `accent_clock`, as they were, the oracle the default format must match.

def _accent_clock_before(line: str) -> str:
    """The bar's `[HH:MM]` lead in COLOR_STATUS_ACCENT, as ANSI text. A
    reset ends it: on the bar a reset is the bar's own style again, its
    text in COLOR_STATUS_TEXT."""
    end = line.find("]") + 1 if line.startswith("[") else 0
    if not end:
        return line
    code = fset.fg("COLOR_STATUS_ACCENT")
    return f"{code}{line[:end]}{fset.RESET}{line[end:]}" if code else line




def _status_line_before(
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
) -> str:
    """The status bar as a plain string of exactly `width` cells.

    ``window`` is the number of the window on screen, shown after the clock
    while more than one is open; ``activity`` the windows with output not yet
    seen, shown ircII's way, `[Act: 3,5]`, at the head of the right group,
    runs of numbers drawn as one, `[Act: 2-9,12]`.

    Left `[HH:MM] provider/model context`, centre `throbber phase count` (only
    while `throbber` is set, i.e. a turn runs), right `agent/session cache N%
    cost`, where `cost` is the session's spend (`usage_display.status_text`).
    ``keepalive``, the clock time of the idle cache keepalive's next refresh,
    shows before the cache field. ``below``, the mark that output has landed
    under a view that does not follow the tail (`STATUS_BELOW`), heads the
    right group and gives way to nothing; ``cap``, what is left of the run's
    --cap, ends it and gives way to nothing either. Each field is drawn
    through its /fset format, STATUS_CLOCK and the rest. Groups that do not fit give way in a
    fixed order: the keepalive, then the activity list past its first
    `ACTIVITY_RUNS_SHORT` runs, then cache, then the model's head, then the
    provider, then the centre count, then the cost, then the agent id. The
    session name stays, elided with an ellipsis when it still does not fit.
    """
    if width <= 0:
        return ""
    model_text = model or ""
    session_text = session_short or ""
    show = {"keepalive": bool(keepalive), "cache": cache_pct is not None, "provider": bool(provider),
            "count": output_tokens is not None, "agent": bool(agent_id), "cost": bool(cost),
            "activity": True}

    clock_text = status_bar._field(msgs.STATUS_CLOCK, clock=clock)
    if window is not None:
        clock_text += " " + status_bar._field(msgs.STATUS_WINDOW, number=window)

    def groups() -> tuple[str, str, str]:
        runs = None if show["activity"] else status_bar.ACTIVITY_RUNS_SHORT
        activity_text = status_bar._field(msgs.STATUS_ACTIVITY, numbers=status_bar.activity_numbers(activity, runs)) if activity else ""
        route = "/".join(filter(None, (provider if show["provider"] else "", model_text)))
        left = " ".join(filter(None, (
            clock_text, status_bar._field(msgs.STATUS_ROUTE, route=route) if route else "",
            "" if context_tokens is None else status_bar._field(msgs.STATUS_CONTEXT, tokens=f"{context_tokens:,}"))))
        centre = ""
        if throbber:
            count = (status_bar._field(msgs.STATUS_REPLY, tokens=status_bar.format_count(output_tokens))
                     if show["count"] and output_tokens is not None else "")
            centre = " ".join(filter(None, (status_bar._field(msgs.STATUS_SPINNER, spinner=throbber),
                                            status_bar._field(msgs.STATUS_PHASE, phase=phase) if phase else "", count)))
        who = "/".join(filter(None, (agent_id if show["agent"] else "", session_text)))
        right = " ".join(filter(None, (below or "", activity_text, status_bar._field(msgs.STATUS_WHO, who=who) if who else "",
                                       status_bar._field(msgs.STATUS_KEEPALIVE, at=keepalive) if show["keepalive"] else "",
                                       status_bar._field(msgs.STATUS_CACHE, pct=cache_pct) if show["cache"] else "",
                                       status_bar._field(msgs.STATUS_COST, cost=cost) if show["cost"] else "",
                                       status_bar._field(msgs.STATUS_CAP, left=cap) if cap else "")))
        return left, centre, right

    def fits(left: str, centre: str, right: str) -> bool:
        gaps = 4 if centre else (2 if right else 0)
        return status_bar._width(left) + status_bar._width(centre) + status_bar._width(right) + gaps <= width

    def truncate_model() -> None:
        nonlocal model_text
        if len(model_text) > 12:
            model_text = "…" + model_text[-12:]

    steps = (
        lambda: show.update(keepalive=False),
        lambda: show.update(activity=False),
        lambda: show.update(cache=False),
        truncate_model,
        lambda: show.update(provider=False),
        lambda: show.update(count=False),
        lambda: show.update(cost=False),
        lambda: show.update(agent=False),
    )
    left, centre, right = groups()
    for step in steps:
        if fits(left, centre, right):
            break
        step()
        left, centre, right = groups()

    gap = width - status_bar._width(left) - status_bar._width(right)
    if centre and gap >= status_bar._width(centre) + 4:
        before = max(2, (gap - status_bar._width(centre)) // 2)
        middle = " " * before + centre
        line = left + middle + " " * (gap - status_bar._width(middle)) + right
    elif not centre and gap >= (2 if right else 0):
        line = left + " " * gap + right
    else:
        # Still too wide: keep the clock, throbber and session, cut the left group.
        room = width - status_bar._width(clock_text) - 1 - (status_bar._width(centre) + 1 if centre else 0)
        session_text = status_bar._elide(session_text, room)
        left, centre, right = (fset.plain(group) for group in groups())
        tail = " ".join(filter(None, (centre, right)))
        room = max(status_bar._width(clock_text), width - status_bar._width(tail) - 1)
        line = " ".join(filter(None, (status_bar._cut(left, room), tail)))
    if status_bar._width(line) > width:
        line = status_bar._cut(fset.plain(line), width)
    return line + " " * (width - status_bar._width(line))




def _fields(rng: random.Random) -> dict:
    """One bar's worth of what the REPL hands the bar, picked by ``rng``."""
    def maybe(value):
        return value if rng.random() < 0.6 else None

    busy = rng.random() < 0.5
    return dict(
        clock=f"{rng.randrange(24):02d}:{rng.randrange(60):02d}",
        provider=maybe(rng.choice(["cpa", "anthropic", "opencode-go"])),
        model=maybe(rng.choice(["claude-opus-5-5", "gpt-6-luna", "a-very-long-model-name-indeed"])),
        context_tokens=maybe(rng.randrange(0, 900_000)),
        phase=rng.choice(["", "shell 12s", "compacting", "waiting for first byte 3s"]) if busy else "",
        output_tokens=maybe(rng.randrange(0, 40_000)) if busy else None,
        throbber=rng.choice("⠋⠙⠹") if busy else "",
        agent_id=maybe(rng.choice(["defaultagent", "coder"])),
        session_short=maybe(rng.choice(["b61643c8", "repl-2026-12-19-13-25", "a named session of some length"])),
        cache_pct=maybe(rng.randrange(101)),
        cost=maybe(rng.choice(["$0.0123", "$12.40", "48k tok"])),
        window=maybe(rng.randrange(2, 12)),
        activity=maybe(sorted(rng.sample(range(2, 30), rng.randrange(1, 9)))),
        keepalive=maybe("14:05"),
        below=maybe(msgs.STATUS_BELOW.line()),
        cap=maybe(rng.choice(["4m59s", "48k tok", "4m59s 48k tok"])),
    )


@pytest.mark.parametrize("colour", [True, False])
def test_the_default_format_draws_the_bar_exactly_as_before(monkeypatch, colour):
    if colour:
        monkeypatch.delenv("NO_COLOR", raising=False)
    else:
        monkeypatch.setenv("NO_COLOR", "1")
    rng = random.Random(7)
    widths = (1, 8, 20, 33, 40, 57, 80, 120, 200)
    with fset.held():
        # A field's own format coloured, as the owner may have it.
        fset.set_entry("STATUS_ROUTE", "%C04$0")
        for fields, width in itertools.product((_fields(rng) for _ in range(40)), widths):
            assert status_bar.status_line(width, **fields) == _status_line_before(width, **fields), (width, fields)
            # As the screen draws it, the clock in its accent.
            assert status_bar.accent_clock(status_bar.status_line(width, **fields)) == _accent_clock_before(
                _status_line_before(width, **fields)), (width, fields)
            # Effort and editing mode are not in the default bar.
            assert status_bar.status_line(width, effort="high", editing="vi", **fields) == \
                status_bar.status_line(width, **fields)


def test_the_stock_format_is_the_default_one():
    assert fset.defaults()["STATUS_FORMAT"] == status_bar.DEFAULT_FORMAT == status_bar.status_format()


BAR = dict(clock="23:59", provider="cpa", model="claude-opus-5-5", context_tokens=121000, phase="",
           output_tokens=None, throbber="", agent_id="defaultagent", session_short="b61643c8", cache_pct=87,
           cost="$1.20")


def _plain(fmt: str, width: int = 100, **fields) -> str:
    return fset.plain(status_bar.status_line(width, fmt=fmt, **{**BAR, **fields})).rstrip()


def test_each_code_shows_its_piece_and_a_code_with_nothing_takes_its_space():
    assert _plain("%m %e %k %p") == "claude-opus-5-5 cpa"
    assert _plain("%m · %e · %k", effort="high", editing="vi") == "claude-opus-5-5 · effort high · vi"
    assert _plain("%m %e %k|%g@%s", editing="emacs") == "claude-opus-5-5 emacs|defaultagent@b61643c8"
    assert _plain("%c %n %x %h %$") == "[23:59] ctx 121,000 cache 87% $1.20"
    assert _plain("%t %$", cap="4m59s") == "cap 4m59s $1.20"
    assert _plain("%c %n", window=3) == "[23:59] [3]"
    assert _plain("%r %w %a %u", activity=[2, 3, 4, 7], keepalive="14:05") == \
        "cpa/claude-opus-5-5 defaultagent/b61643c8 [Act: 2-4,7] warm 14:05"
    # The spinner, phase and count only while a turn runs.
    assert _plain("%b %d %o", phase="shell 3s", output_tokens=1234) == ""
    assert _plain("%b %d %o", throbber="⠋", phase="shell 3s", output_tokens=1234) == "⠋ shell 3s out 1,200"
    assert _plain("%v %m", below="▼ below") == "▼ below claude-opus-5-5"


def test_groups_sit_left_centre_and_right():
    row = _plain("%c%=%b%|%$", width=40, throbber="*")
    assert row.startswith("[23:59]") and row.endswith("$1.20")
    assert row.index("*") in range(18, 23)
    assert _plain("%|%m", width=30) == " " * 15 + "claude-opus-5-5"


def test_an_unknown_code_shows_as_written_and_percent_is_doubled():
    assert _plain("%q %m %% %{NOPE} %C99 50%") == "%q claude-opus-5-5 % %{NOPE} %C99 50%"


def test_colour_codes_paint_text_and_codes(monkeypatch):
    monkeypatch.delenv("NO_COLOR", raising=False)
    line = status_bar.status_line(60, fmt="%C04model %m%C rest", **BAR)
    red = "\x1b[38;2;255;0;0m"
    assert f"{red}model " in line and f"{red}claude-opus-5-5" in line
    assert fset.plain(line).rstrip() == "model claude-opus-5-5 rest"
    # The clock is in COLOR_STATUS_ACCENT wherever it sits.
    accent = fset.fg("COLOR_STATUS_ACCENT")
    assert f"{accent}[23:59]{fset.RESET}" in status_bar.accent_clock(status_bar.status_line(60, fmt="%m %c", **BAR))


def test_fset_status_format_is_live_and_unset_goes_back():
    with fset.held():
        settings: dict = {}
        assert setcmd.fset_command(settings, "STATUS_FORMAT %m %e").error is None
        assert fset.plain(status_bar.status_line(40, effort="low", **BAR)).rstrip() == "claude-opus-5-5 effort low"
        assert setcmd.fset_command(settings, "-STATUS_FORMAT").changed
        assert status_bar.status_format() == status_bar.DEFAULT_FORMAT
