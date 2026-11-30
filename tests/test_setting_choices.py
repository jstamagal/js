"""What a setting or /fset entry takes: one owner (`js.setting_choices`)
read by validation, the `/set NAME` and `/fset NAME` listing, /help and Tab."""

from __future__ import annotations

import pytest
from pygments.styles import get_all_styles

from js import (
    fset,
    paths,
    repl_commands,
    setcmd,
    setting_choices,
    setting_values,
    settings,
    turn_settings,
)
from js.replcomplete import JsCompleter
from js.toolkit import ToolContext, python_kernel

_CLOSED = [spec.key for spec in settings.REGISTRY
           if (found := setting_choices.for_setting(spec.key)) is not None and not found.open]


def _choices(key: str) -> setting_choices.Choices:
    found = setting_choices.for_setting(key)
    assert found is not None
    return found


def test_the_named_settings_have_choices():
    for key in ("STEER_MODE", "HISTORY_ORDER", "EDITING_MODE", "KERNEL_VERBOSITY", "PARANOID_MODE",
                "BENCH_FRESH_DIR", "ROTATE_FORMAT", "ANTHROPIC_THINKING_DISPLAY",
                "ANTHROPIC_REQUIRED_EFFORT", "REASONING_DISPLAY", "NET_DISPLAY", "TOOLS_DISPLAY",
                "EFFORT", "PROVIDER", "MARKDOWN"):
        assert _choices(key).values


def test_every_on_off_setting_takes_on_and_off():
    for spec in settings.REGISTRY:
        if spec.type == "bool":
            assert set(_choices(spec.key).values) == {"on", "off"}


@pytest.mark.parametrize("key", _CLOSED)
def test_every_choice_is_taken_and_a_value_outside_them_is_refused(key):
    spec = settings.SPEC_BY_KEY[key]
    for value in _choices(key).values:
        assert setting_values.coerce_value(spec, value)[1] is None, value
    _value, error = setting_values.coerce_value(spec, "9zz-not-a-choice")
    assert error is not None


@pytest.mark.parametrize("key", _CLOSED)
def test_the_default_of_every_setting_with_choices_is_one_of_them(key):
    default = settings.default_value(key)
    if default is None:
        return
    assert _choices(key).match(setting_values.config_value_text(default)) is not None


@pytest.mark.parametrize("key, typed, nearest", [
    ("KERNEL_VERBOSITY", "verbos", "verbose"),
    ("STEER_MODE", "batc", "batch"),
    ("TOOLS_DISPLAY", "7", "3"),
    ("ROTATE_FORMAT", "xzz", "xz"),
])
def test_a_refusal_names_the_nearest_choice(key, typed, nearest):
    _value, error = setting_values.coerce_value(settings.SPEC_BY_KEY[key], typed)
    assert error is not None and nearest in error


def test_a_choice_in_another_case_is_stored_as_the_choice():
    value, error = setting_values.coerce_value(settings.SPEC_BY_KEY["KERNEL_VERBOSITY"], "Verbose")
    assert (value, error) == ("verbose", None)


def test_effort_lists_the_ladder_and_takes_any_one_word():
    assert {"off", "low", "high", "max"} <= set(_choices("EFFORT").values)
    assert _choices("EFFORT").open
    assert setting_values.coerce_value(settings.SPEC_BY_KEY["EFFORT"], "turbo") == ("turbo", None)


def test_each_display_level_says_what_it_does():
    for key in ("REASONING_DISPLAY", "NET_DISPLAY", "TOOLS_DISPLAY"):
        found = _choices(key)
        assert found.values == ("0", "1", "2", "3")
        assert all(found.meanings[value].words() for value in found.values)


@pytest.mark.parametrize("key", ["ANTHROPIC_REQUIRED_EFFORT", "ANTHROPIC_THINKING_DISPLAY",
                                 "PARANOID_MODE"])
def test_a_turn_reads_exactly_the_choices_set_takes(key):
    [row] = [row for row in turn_settings.TURN_SETTINGS if row.key == key]
    for value in _choices(key).values:
        assert row.read(value) == value
    assert row.read("9zz-not-a-choice") is turn_settings.INVALID


def test_the_kernel_draws_at_exactly_the_verbosities_set_takes():
    # KERNEL_VERBOSITY is a display setting, read as each cell is drawn.
    context = ToolContext()
    for value in _choices("KERNEL_VERBOSITY").values:
        settings.bind_screen_settings({"KERNEL_VERBOSITY": value})
        assert python_kernel.resolve_verbosity(context) == value
    settings.bind_screen_settings({"KERNEL_VERBOSITY": "9zz-not-a-choice"})
    assert python_kernel.resolve_verbosity(context) == settings.default_value("KERNEL_VERBOSITY")


# --- numbers ---------------------------------------------------------------

@pytest.mark.parametrize("key", sorted(setting_choices._SETTING_BOUNDS))
def test_a_number_outside_its_bound_is_refused_and_one_inside_is_taken(key):
    spec = settings.SPEC_BY_KEY[key]
    bound = setting_choices.bound_for_setting(key)
    step = 1 if spec.type == "int" else 0.5
    if bound.low is not None:
        outside = bound.low if bound.above else bound.low - step
        assert setting_values.coerce_value(spec, str(outside))[1] is not None
        inside = bound.low + step if bound.high is None else bound.high
        assert setting_values.coerce_value(spec, str(int(inside) if spec.type == "int" else inside))[1] is None
    if bound.high is not None:
        assert setting_values.coerce_value(spec, str(bound.high + step))[1] is not None


def test_a_bounded_setting_shows_its_bound():
    [line] = setting_choices.setting_listing("TOP_P")
    assert "0" in line and "1" in line


# --- /fset ------------------------------------------------------------------

def test_code_style_choices_are_the_installed_pygments_styles_split_by_background():
    found = setting_choices.for_fset("CODE_STYLE")
    assert set(found.values) == set(get_all_styles())
    grouped = [name for _heading, names in found.groups for name in names]
    assert sorted(grouped) == sorted(found.values)
    dark, light = (set(names) for _heading, names in found.groups)
    assert "monokai" in dark and "default" in light


def test_theme_choices_are_the_theme_files_in_the_layers():
    own = paths.etc_dir() / "themes" / "my-own-theme"
    own.parent.mkdir(parents=True, exist_ok=True)
    own.write_text("fset PALETTE_00 #000000\n", encoding="utf-8")
    found = setting_choices.for_fset("THEME")
    assert "my-own-theme" in found.values
    assert set(found.values) == set(fset.themes())
    assert found.match("") == ""


def test_fset_refuses_a_code_style_that_is_not_installed_naming_the_nearest():
    error = fset.check("CODE_STYLE", "monokay")
    assert error is not None and "monokai" in error


def test_turn_rule_choices_are_the_turn_rules():
    assert set(setting_choices.for_fset("turn_rule").values) == set(fset.TURN_RULES)


def test_fset_refuses_an_unknown_turn_rule_naming_the_nearest():
    error = fset.check("TURN_RULE", "dotty")
    assert error == setting_choices.for_fset("TURN_RULE").refusal("dotty")
    assert "dotted" in error


def test_fset_refuses_an_unknown_theme_naming_the_nearest():
    error = fset.theme_error("papr")
    assert error is not None and "paper" in error


def test_fset_name_lists_its_choices_with_the_current_one_marked():
    with fset.held():
        assert fset.set_entry("CODE_STYLE", "monokai") is None
        result = setcmd.fset_command({}, "CODE_STYLE")
    shown = "\n".join(result.lines)
    assert all(style in shown for style in get_all_styles())
    assert shown.count("[monokai]") == 1


def test_fset_with_no_name_lists_no_choices():
    rows = setcmd.fset_command({}, "").lines
    assert len(rows) == len(fset.names())


# --- /set NAME ---------------------------------------------------------------

def test_set_name_lists_its_choices_with_the_current_one_marked():
    store = settings.seed_defaults()
    setcmd.set_command(store, "KERNEL_VERBOSITY verbose")
    shown = setcmd.show_lines(store, "KERNEL_VERBOSITY").lines
    text = "\n".join(shown[1:])
    assert all(value in text for value in setting_choices.KERNEL_VERBOSITIES)
    assert text.count("[verbose]") == 1


def test_a_setting_list_shows_no_choices():
    store = settings.seed_defaults()
    group = [spec for spec in settings.REGISTRY if spec.section == "display"]
    assert len(setcmd.show_lines(store, "display").lines) == len(group)


# --- /help -------------------------------------------------------------------

def test_help_fset_code_style_lists_every_installed_style(capsys):
    assert repl_commands._help_fset("CODE_STYLE") is None
    out = capsys.readouterr().out
    assert all(style in out for style in get_all_styles())


def test_help_fset_theme_lists_every_theme(capsys):
    assert repl_commands._help_fset("THEME") is None
    out = capsys.readouterr().out
    assert all(theme in out for theme in fset.themes())


@pytest.mark.parametrize("key", ["KERNEL_VERBOSITY", "TOOLS_DISPLAY", "STEER_MODE", "EFFORT"])
def test_help_set_lists_every_choice(key, capsys):
    assert repl_commands._help_set(key) is None
    out = capsys.readouterr().out
    assert all(value in out for value in _choices(key).values)


# --- Tab -------------------------------------------------------------------------

def _completer() -> JsCompleter:
    return JsCompleter(lambda: {"set": "set", "fset": "fset"},
                       setting_keys=[spec.key for spec in settings.REGISTRY], fset_names=fset.names())


def test_tab_completes_a_code_style_after_fset_code_style():
    found, length = _completer().candidates("/fset CODE_STYLE mo")
    assert "monokai" in found and all(name.startswith("mo") for name in found) and length == 2


def test_tab_completes_every_turn_rule_after_fset_turn_rule():
    found, _length = _completer().candidates("/fset TURN_RULE ")
    assert found == sorted(fset.TURN_RULES)


def test_tab_completes_every_theme_after_fset_theme():
    found, _length = _completer().candidates("/fset THEME ")
    assert found == sorted(fset.themes())


def test_tab_completes_a_setting_s_choices_in_any_case():
    assert _completer().candidates("/set KERNEL_VERBOSITY ")[0] == sorted(setting_choices.KERNEL_VERBOSITIES)
    assert _completer().candidates("/set tools_display ")[0] == ["0", "1", "2", "3"]
    assert _completer().candidates("/set MARKDOWN o")[0] == ["off", "on"]


def test_tab_offers_no_value_after_an_fset_unset():
    assert _completer().candidates("/fset -CODE_STYLE mo")[0] == []
