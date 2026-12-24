"""Settings values retain their content and column when they span rows."""

import json

import pytest

from js import fset, messages, repl_settings_commands, setcmd, settings, text_layout
from js.repl_state import ReplState


@pytest.mark.parametrize("columns", [20, 40, 50, 60, 100])
@pytest.mark.parametrize("key", ["CLEANUP_DIRS", "MCP_SERVERS"])
def test_settings_values_wrap_under_the_value(monkeypatch, tmp_path, capsys, columns, key):
    from repl_driver import output_of, run_async

    from js.config import from_env

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(text_layout, "terminal_width", lambda: columns)
    values = settings.seed_defaults()
    spec = settings.spec_for(key)
    settings.set_dotted(values, spec.path, {"example": {"command": "word " * 60, "url": "https://example.org/" + "a" * 180}})
    shown = []

    async def typing(enter):
        shown.append(await output_of(enter, capsys, f"/set {key}"))

    run_async(monkeypatch, from_env(), typing, live_settings=values)
    lines = shown[0].splitlines()
    assert len(lines) > 1
    assert all(text_layout.cells(line) < columns for line in lines)
    value = setcmd.render_value(spec, settings.knob(values, key), masked=setcmd.masks_secrets(values))
    original = messages.SETTING_IS.line(colour=False, key=key, value=value)
    marker = messages.SETTING_IS.line(colour=False, key=key, value="\x00")
    indent = text_layout.cells(marker.partition("\x00")[0])
    if indent > (columns - 1) // 2:
        indent = min(4, (columns - 1) // 2)
    assert all(line.startswith(" " * indent) for line in lines[1:])
    assert "".join("".join(lines).split()) == "".join(original.split())


def test_settings_wrap_retains_custom_format_colour_and_live_source(monkeypatch):
    monkeypatch.setattr(messages, "is_terminal", lambda _stream: True)
    monkeypatch.setattr(fset, "colour_on", lambda: True)
    monkeypatch.setattr(messages.SETTING_IS.__class__, "format", lambda self: "%C04$0 => %C03$1- END" if self is messages.SETTING_IS else self.default_format())
    values = {"banner": "visible banner"}
    result = setcmd.show_lines(values, "BANNER", {"BANNER": setcmd.LiveValue("wide 界 " * 30, "test-source")}, columns=50)
    lines = result.lines
    assert all(text_layout.cells(line) <= 50 for line in lines)
    assert any("\x1b[" in line for line in lines)
    plain = " ".join(fset.plain(line).strip() for line in lines)
    assert "END" in plain and "live: test-source" in plain
    assert plain.count("界") == 30


@pytest.mark.parametrize("fmt", ["$0", "$1- and $1-"])
def test_settings_custom_format_without_unique_value_stays_bounded(monkeypatch, fmt):
    monkeypatch.setattr(messages.SETTING_IS.__class__, "format", lambda self: fmt if self is messages.SETTING_IS else self.default_format())
    result = setcmd.show_lines({}, "BANNER", {"BANNER": setcmd.LiveValue("x" * 150, "source")}, columns=30)
    assert all(text_layout.cells(line) <= 30 for line in result.lines)
    assert "".join(result.lines).count("x") == (300 if fmt.count("$1-") == 2 else 0)


def test_settings_list_wraps_and_still_masks_secret_values():
    values = {"PARANOID_MODE": "on"}
    spec = settings.spec_for("MCP_SERVERS")
    settings.set_dotted(values, spec.path, {"secret": "private" * 30})
    result = setcmd.show_lines(values, key="*_SERVERS", columns=40)
    assert all(text_layout.cells(line) <= 40 for line in result.lines)
    plain = "".join(result.lines)
    assert "MCP_SERVERS" in plain
    assert "private" not in plain


def test_hanging_rows_keeps_multiline_colour_and_words():
    parts = [("#ff0000", "label: one two three\nfour five six")]
    rows = text_layout.hanging_rows(parts, 15, 7)
    assert all(text_layout.cells(row) <= 15 for row in rows)
    assert all(fset.plain(row).startswith(" " * 7) for row in rows[1:])
    assert " ".join(fset.plain(row).strip() for row in rows) == "label: one two three four five six"


@pytest.mark.parametrize("width,indent", [(10, 9), (2, 1)])
def test_hanging_rows_keeps_room_for_wide_characters(width, indent):
    rows = text_layout.hanging_rows([("", "labelxxx 界界界")], width, indent)
    assert all(text_layout.cells(row) <= width for row in rows)
    assert "".join(rows).count("界") == 3


@pytest.mark.parametrize("columns", [40, 50, 100])
def test_set_confirmation_wraps_and_preserves_ordinary_words(monkeypatch, capsys, columns):
    monkeypatch.setattr(text_layout, "terminal_width", lambda: columns)
    raw = json.dumps({"example": {"command": "long-hyphenated-word", "url": "https://example.org/" + "x" * 180}})
    assert repl_settings_commands.cmd_set("CLEANUP_DIRS " + raw, ReplState(settings={}), None) is None
    lines = capsys.readouterr().out.splitlines()
    assert all(text_layout.cells(line) < columns for line in lines)
    assert any("long-hyphenated-word" in line for line in lines)
    original = messages.SETTING_CHANGED.line(colour=False, key="CLEANUP_DIRS", value=raw)
    assert "".join("".join(lines).split()) == "".join(original.split())


def test_unset_confirmation_wraps_restored_value():
    spec = settings.spec_for("CLEANUP_DIRS")
    values, baseline = {}, {}
    settings.set_dotted(values, spec.path, {"old": "short"})
    settings.set_dotted(baseline, spec.path, {"new": "word " * 50})
    result = setcmd.set_command(values, "-CLEANUP_DIRS", baseline, columns=50)
    assert not result.error
    assert all(text_layout.cells(line) <= 50 for line in result.lines)
    assert "".join(result.lines).count("word") == 50


def test_live_custom_prefix_is_included_in_value_alignment(monkeypatch):
    original_format = messages.Message.format
    monkeypatch.setattr(messages.Message, "format", lambda self: "prefix $0-" if self is messages.SETTING_LIVE else original_format(self))
    value = "word " * 40
    result = setcmd.show_lines({}, "BANNER", {"BANNER": setcmd.LiveValue(value, "source")}, columns=100)
    marker = messages.SETTING_LIVE.line(colour=False, line=messages.SETTING_IS.said(key="BANNER", value="\x00"), source="source")
    indent = text_layout.cells(marker.partition("\x00")[0])
    assert all(fset.plain(line).startswith(" " * indent) for line in result.lines[1:])
    assert all(text_layout.cells(line) <= 100 for line in result.lines)
