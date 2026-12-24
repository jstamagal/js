"""STATUS_FORMAT: the status bar the owner writes in js's %-codes (`/fset
STATUS_FORMAT`). A code js does not know shows as written, and the format is
live."""

from __future__ import annotations

from js import fset, setcmd, status_bar

BAR = dict(clock="23:59", provider="cpa", model="claude-opus-5-5", context_tokens=121000, phase="",
           output_tokens=None, throbber="", agent_id="defaultagent", session_short="b61643c8", cache_pct=87,
           cost="$1.20")


def _plain(fmt: str, width: int = 100, **fields) -> str:
    return fset.plain(status_bar.status_line(width, fmt=fmt, **{**BAR, **fields})).rstrip()


def test_each_code_shows_its_own_value():
    for code, value, fields in (
            ("%m", "claude-opus-5-5", {}), ("%e", "high", {"effort": "high"}), ("%k", "vi", {"editing": "vi"}), ("%p", "cpa", {}),
            ("%g", "defaultagent", {}), ("%s", "b61643c8", {}), ("%c", "23:59", {}), ("%h", "87", {}), ("%$", "1.20", {}),
            ("%t", "4m59s", {"cap": "4m59s"}), ("%n", "3", {"window": 3}), ("%u", "14:05", {"keepalive": "14:05"})):
        assert value in _plain(code, **fields), code


def test_an_unknown_code_shows_as_written_and_percent_is_doubled():
    assert _plain("%q %m %% %{NOPE} %C99 50%") == "%q claude-opus-5-5 % %{NOPE} %C99 50%"


def test_colour_codes_paint_text_and_codes(monkeypatch):
    monkeypatch.delenv("NO_COLOR", raising=False)
    line = status_bar.status_line(60, fmt="%C04model %m%C rest", **BAR)
    colour = fset.fg("PALETTE_04")
    assert colour and f"{colour}model " in line and f"{colour}claude-opus-5-5" in line
    assert fset.plain(line).rstrip() == "model claude-opus-5-5 rest"


def test_fset_status_format_is_live_and_unset_goes_back():
    with fset.held():
        assert setcmd.fset_command("STATUS_FORMAT %m").error is None
        assert fset.plain(status_bar.status_line(40, **BAR)).rstrip() == "claude-opus-5-5"
        assert setcmd.fset_command("-STATUS_FORMAT").changed
        assert status_bar.status_format() == status_bar.DEFAULT_FORMAT
