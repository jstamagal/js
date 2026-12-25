"""A name typed or read in either spelling, COLOR or COLOUR, finds the one
registered name (`js.spelling`); js keeps that name for what it prints and
saves."""

from __future__ import annotations

import pytest

from js import fset, repl_commands, setcmd, setting_layers, settings, settings_save, spelling
from js.replcomplete import JsCompleter


@pytest.fixture
def colour_settings(monkeypatch):
    """Two registered settings with COLOR in their names: `DIFF_COLOR`, a
    string, and `COLOR_PARAMS`, a map."""
    settings.package_settings()  # read before the registry grows past defaults/settings.json
    added = (settings.SettingSpec("DIFF_COLOR", "str"), settings.SettingSpec("COLOR_PARAMS", "map"))
    registry = (*settings.REGISTRY, *added)
    monkeypatch.setattr(settings, "REGISTRY", registry)
    monkeypatch.setattr(setting_layers, "REGISTRY", registry)
    monkeypatch.setattr(settings, "SPEC_BY_KEY", {**settings.SPEC_BY_KEY, **{s.key: s for s in added}})
    folded = {**settings.SPEC_BY_FOLDED, **{spelling.fold(s.key): s for s in added}}
    monkeypatch.setattr(settings, "SPEC_BY_FOLDED", folded)
    monkeypatch.setattr(setting_layers, "SPEC_BY_FOLDED", folded)
    return added


# ---- the rule ----

def test_both_spellings_fold_to_one_key_in_any_case():
    assert spelling.fold("colour_error") == spelling.fold("COLOR_ERROR") == spelling.fold("Colour_Error")
    assert spelling.fold("EXPECTED_COLOUR") == spelling.fold("expected_color")
    assert spelling.fold("COLOUR_ERROR") != spelling.fold("COLOR_WARN")


def test_spellings_give_the_name_first_then_the_other_spelling_in_its_case():
    assert spelling.spellings("JS_DIFF_COLOR") == ("JS_DIFF_COLOR", "JS_DIFF_COLOUR")
    assert spelling.spellings("expected_colour") == ("expected_colour", "expected_color")
    assert spelling.spellings("MODEL") == ("MODEL",)


def test_no_two_names_are_one_name_in_two_spellings():
    for pool in (fset.names(), [spec.key for spec in settings.REGISTRY]):
        folded = [spelling.fold(name) for name in pool]
        assert len(folded) == len(set(folded))


# ---- /fset, fset lines, fset files and themes ----

@pytest.mark.parametrize("typed", ["COLOUR_ERROR", "colour_error", "COLOR_ERROR"])
def test_fset_sets_the_registered_entry_from_either_spelling(typed):
    result = setcmd.fset_command(f"{typed} 07")
    assert result.error is None
    assert fset.overrides() == {"COLOR_ERROR": "07"}
    assert fset.hex_for("COLOR_ERROR") == fset.hex_for("PALETTE_07")
    assert setcmd.fset_command(f"-{typed}").changed
    assert fset.overrides() == {}


def test_a_name_spelled_colour_is_found_from_color_too():
    assert fset.name_for("EXPECTED_COLOR") == "EXPECTED_COLOUR"
    assert setcmd.fset_command("EXPECTED_COLOR bad colour $0").error is None
    assert fset.overrides() == {"EXPECTED_COLOUR": "bad colour $0"}


def test_a_wildcard_or_a_bare_name_lists_in_either_spelling():
    assert setcmd.fset_command("COLOUR_*").lines == setcmd.fset_command("COLOR_*").lines
    listed = "\n".join(setcmd.fset_command("COLOUR_*").lines)
    assert all(role in listed for role in fset.ROLES)
    assert setcmd.fset_command("colour_error").lines == setcmd.fset_command("COLOR_ERROR").lines
    assert setcmd.fset_command("*_COLOR_VALUE").lines == setcmd.fset_command("EXPECTED_COLOUR_VALUE").lines


def test_a_colour_value_names_other_entries_in_either_spelling():
    assert setcmd.fset_command("HOST_COLOUR #0000aa").error is None
    assert setcmd.fset_command("COLOUR_AGENT_MARK $HOST_COLOUR|$COLOUR_AGENT").error is None
    assert fset.overrides()["COLOR_AGENT_MARK"] == "$HOST_COLOR|$COLOR_AGENT"
    assert fset.hex_for("COLOR_AGENT_MARK") == "#0000aa"


def test_an_fset_file_or_theme_reads_either_spelling(tmp_path):
    path = tmp_path / "fset"
    path.write_text("fset COLOUR_DIM 05\nfset colour_user_mark $HOST_COLOUR|11\nfset PALETTE_05 #123456\n")
    assert fset.read_file(path) == {"COLOR_DIM": "05", "COLOR_USER_MARK": "$HOST_COLOR|11",
                                    "PALETTE_05": "#123456"}


def test_a_jsrc_fset_line_in_either_spelling_loads(tmp_path):
    jsrc = tmp_path / "jsrc"
    jsrc.write_text("fset COLOUR_ERROR 05\nset BANNER $COLOUR_ERROR\n")
    store = settings.seed_defaults()
    assert setting_layers.load_config_files([jsrc], store) == []
    assert fset.overrides() == {"COLOR_ERROR": "05"}
    assert settings.knob(store, "BANNER") == "05"


def test_save_writes_the_registered_name_of_the_operators_colour(tmp_path, monkeypatch):
    from js import paths

    monkeypatch.setattr(paths, "home", lambda: tmp_path)
    jsrc, saved = tmp_path / "jsrc", tmp_path / "settings.json"
    jsrc.write_text("fset COLOUR_ERROR 05\n")
    store = settings.seed_defaults()
    setting_layers.load_config_files([saved, jsrc], store)
    before = fset.overrides()
    setcmd.fset_command("COLOUR_ERROR 06")
    settings_save.save_settings(saved, jsrc, store, keys=[], fset_names=settings_save.changed_fset_names(before))
    assert "COLOR_ERROR" in saved.read_text() and "COLOUR_ERROR" not in saved.read_text()
    setcmd.fset_command("-COLOR_ERROR")
    setting_layers.load_config_files([saved], settings.seed_defaults())
    assert fset.overrides() == {"COLOR_ERROR": "06"}


def test_help_fset_finds_either_spelling():
    assert repl_commands._help_fset("colour_error") is None
    assert repl_commands._help_fset("HOST_COLOUR") is None


# ---- Tab completion ----

def _completer(setting_keys=()) -> JsCompleter:
    return JsCompleter(commands=lambda: {"fset": "fset", "set": "set"},
                       setting_keys=setting_keys, fset_names=fset.names())


def test_completion_continues_the_spelling_typed():
    found, length = _completer().candidates("/fset COLOU")
    assert length == len("COLOU")
    assert sorted(found) == sorted("COLOUR" + role[len("COLOR"):] for role in fset.ROLES)
    assert "colour_error" in _completer().candidates("/fset colou")[0]
    assert "-COLOUR_ERROR" in _completer().candidates("/fset -COLOUR_E")[0]
    assert "COLOR_ERROR" in _completer().candidates("/fset COLO")[0]
    assert _completer().candidates("/fset EXPECTED_COLOR_V")[0] == ["EXPECTED_COLOR_VALUE"]


def test_setting_completion_continues_the_spelling_typed():
    keys = ("DIFF_COLOR", "MODEL")
    assert _completer(keys).candidates("/set DIFF_COLOU")[0] == ["DIFF_COLOUR"]
    assert _completer(keys).candidates("/set diff_col")[0] == ["diff_color"]


# ---- /set, set lines, the environment and --extra ----

def test_set_sets_a_colour_setting_from_either_spelling(colour_settings):
    store: dict = {}
    assert settings.spec_for("diff_colour").key == "DIFF_COLOR"
    result = setcmd.set_command(store, "DIFF_COLOUR blue")
    assert result.error is None and result.changed_keys == ["DIFF_COLOR"]
    assert store == {"DIFF_COLOR": "blue"}
    assert setcmd.set_command(store, "colour_params.Team 1").error is None
    assert store["COLOR_PARAMS"] == {"Team": 1}
    assert setcmd.set_command(store, "-DIFF_COLOUR").changed
    assert "DIFF_COLOR" not in store


def test_set_wildcard_matches_either_spelling(colour_settings):
    shown = setcmd.select("*_COLOUR")
    assert shown is not None and [spec.key for spec in shown[0]] == ["DIFF_COLOR"]


def test_the_environment_reads_either_spelling_the_registered_one_first(colour_settings):
    assert setting_layers.apply_env_overrides({}, env={"JS_DIFF_COLOUR": "blue"}) == {"DIFF_COLOR": "blue"}
    both = {"JS_DIFF_COLOUR": "blue", "JS_DIFF_COLOR": "red"}
    assert setting_layers.apply_env_overrides({}, env=both) == {"DIFF_COLOR": "red"}


def test_extra_takes_either_spelling(colour_settings):
    assert setting_layers.parse_extra_arg("diff_colour=blue") == (("DIFF_COLOR",), "blue")
    assert setting_layers.parse_extra_arg("COLOUR_PARAMS.Team=1") == (("COLOR_PARAMS", "Team"), 1)
