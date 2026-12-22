"""STATUS_FORMAT: the status bar the owner writes in js's %-codes (`/fset
STATUS_FORMAT`). A code js does not know shows as written, and the format is
live."""

from __future__ import annotations

from js import fset, setcmd, status_bar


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
