"""js/fset.py: every line js prints goes through a rewritable /fset format,
and every colour is a 24-bit entry of the theme under the operator's own."""

from __future__ import annotations

import copy

import pytest

from js import fset, messages as msgs, setcmd, setting_layers, settings, settings_save, status_bar


def _plain(fmt: str, line: list[str]) -> str:
    return fset.to_plain(fset.runs(fmt, fset.words(line)))


def test_holes_name_words_of_the_line_in_any_order():
    line = ["503", "127.0.0.1", "The server is unavailable"]
    assert _plain("$1 said $0", line) == "127.0.0.1 said 503"
    assert _plain("$2-", line) == "The server is unavailable"
    assert _plain("$3", line) == "server"
    assert _plain("$*", line) == "503 127.0.0.1 The server is unavailable"
    assert _plain("$7 and $7-|", line) == " and |"
    assert _plain("no holes", line) == "no holes"
    assert _plain("100%% $$5 $0", ["x"]) == "100% $5 x"


def test_a_field_before_the_last_is_one_word_whatever_it_holds():
    assert _plain("[$0] [$1-]", ["a path", "b c"]) == "[a path] [b c]"


def test_a_colour_code_paints_what_follows_and_bare_c_ends_it():
    red = fset.hex_for("PALETTE_04")
    assert fset.runs("%C04%G%C Unknown setting: %C04$0%C", fset.words(["X"])) == [
        (red, msgs.BANNER), ("", " Unknown setting: "), (red, "X")]


def test_a_format_that_names_a_code_or_word_its_event_lacks_is_refused():
    for bad in ("model is %s", "$NOPE", "%C99", "$1", "100%"):
        assert setcmd.fset_command(f"MODEL_SET {bad}").error is not None, bad
    assert setcmd.fset_command("NO_ALIASES none: $0").error is not None
    assert setcmd.fset_command("MODEL_SET %C04$0-%C is $* $$ 100%%").error is None


def test_a_set_format_is_what_the_message_shows():
    assert setcmd.fset_command("MODEL_SET model is now $0!").error is None
    assert msgs.MODEL_SET.line(colour=False, model="m1") == "model is now m1!"
    assert msgs.MODEL_SET.text(model="m1") == "Model: m1"


def _layer(jsrc):
    """The config files of the layer of ``jsrc``: its settings file, then it."""
    return [jsrc.with_name("settings.json"), jsrc]


def _save(path, before, live, *, fset_before):
    """/save's write into the layer of jsrc ``path``: the settings that
    differ from ``before`` and the /fset entries that differ from
    ``fset_before``."""
    return settings_save.save_settings(path.with_name("settings.json"), path, live,
                                       keys=settings_save.changed_keys(before, live),
                                       fset_names=settings_save.changed_fset_names(fset_before))


def test_fset_lines_survive_save_and_load(tmp_path):
    live = settings.seed_defaults()
    setcmd.fset_command("THEME paper")
    setcmd.fset_command("MODEL_SET now on $0-")
    setcmd.set_command(live, "DEBUG on")
    path = tmp_path / "jsrc"
    _save(path, settings.seed_defaults(), live, fset_before={})
    fset.reset()

    reloaded = settings.seed_defaults()
    assert setting_layers.load_config_files(_layer(path), reloaded) == []
    assert fset.theme_name() == "paper"
    assert msgs.MODEL_SET.line(colour=False, model="m") == "now on m"
    assert settings.knob(reloaded, "DEBUG") is True


def _saved_then_reloaded(path, change):
    """Load the layer of jsrc ``path``, run ``change`` on the live settings,
    /save, and load the layer again from scratch. What the save said is set back."""
    live = settings.seed_defaults()
    setting_layers.load_config_files(_layer(path), live)
    before, fset_before = copy.deepcopy(live), fset.overrides()
    change(live)
    saved = _save(path, before, live, fset_before=fset_before)
    fset.reset()
    reloaded = settings.seed_defaults()
    setting_layers.load_config_files(_layer(path), reloaded)
    return saved


def test_a_cleared_entry_the_jsrc_sets_is_named_as_set_back_by_save(tmp_path):
    path = tmp_path / "jsrc"
    path.write_text("fset THEME paper\nfset THEME github\n", encoding="utf-8")
    saved = _saved_then_reloaded(path, lambda live: setcmd.fset_command("-THEME"))
    assert saved.set_back == ("THEME",)
    assert path.read_text(encoding="utf-8") == "fset THEME paper\nfset THEME github\n"


def test_a_cleared_entry_a_loaded_file_sets_is_named_as_set_back_by_save(tmp_path):
    stock = fset.theme_name()
    (tmp_path / "child").write_text("fset THEME paper\n", encoding="utf-8")
    path = tmp_path / "jsrc"
    path.write_text("load child\n", encoding="utf-8")
    saved = _saved_then_reloaded(path, lambda live: setcmd.fset_command("-THEME"))
    # The jsrc runs over its settings file: the save says the file it loads sets THEME back.
    assert saved.set_back == ("THEME",)
    assert fset.theme_name() == "paper" != stock


def test_save_leaves_the_live_banner_as_it_is(tmp_path):
    (tmp_path / "child").write_text("set BANNER old\n", encoding="utf-8")
    path = tmp_path / "jsrc"
    path.write_text("load child\n", encoding="utf-8")
    live = settings.seed_defaults()
    setting_layers.load_config_files(_layer(path), live)
    before, fset_before = copy.deepcopy(live), fset.overrides()
    setcmd.set_command(live, "-BANNER")
    stock = msgs.BANNER
    _save(path, before, live, fset_before=fset_before)
    assert msgs.BANNER == stock != "old"


def test_a_format_on_two_lines_survives_save_and_a_fresh_load(tmp_path):
    path = tmp_path / "jsrc"
    live = settings.seed_defaults()
    assert fset.set_entry("MODEL_SET", "first $0\nsecond") is None
    _save(path, settings.seed_defaults(), live, fset_before={})
    fset.reset()
    setting_layers.load_config_files(_layer(path), settings.seed_defaults())
    assert fset.lookup("MODEL_SET") == "first $0\nsecond"


def test_an_entry_set_to_nothing_stays_set_to_nothing_after_save(tmp_path):
    path = tmp_path / "jsrc"
    live = settings.seed_defaults()
    assert setcmd.fset_command('MODEL_SET ""').error is None
    _save(path, settings.seed_defaults(), live, fset_before={})
    fset.reset()
    setting_layers.load_config_files(_layer(path), settings.seed_defaults())
    assert fset.lookup("MODEL_SET") == ""


def test_a_theme_file_reads_its_lines_as_a_jsrc_does(tmp_path):
    path = tmp_path / "theme"
    path.write_text('fset\tMARK_GAP\t2\nfset MARK_USER ""\nfset MODEL_SET "two\\nlines $0"\n', encoding="utf-8")
    assert fset.read_file(path) == {"MARK_GAP": "2", "MARK_USER": "", "MODEL_SET": "two\nlines $0"}


def test_no_theme_is_set_by_default_and_the_palette_is_js_fset_s():
    assert fset.theme_name() == ""
    assert fset.hex_for("PALETTE_04") == fset.defaults()["PALETTE_04"].lower()


def test_every_built_in_theme_is_a_palette():
    assert {name: str(fset.theme_error(name)) for name in fset.themes() if fset.theme_error(name)} == {}


@pytest.mark.parametrize("theme", ["", *fset.themes()])
def test_the_status_bar_reads_on_its_background_in_every_theme(theme):
    if theme:
        fset.set_entry("THEME", theme)
    ground = status_bar._luminance(fset.hex_for("COLOR_STATUS_BACKGROUND"))
    for role in ("COLOR_STATUS_TEXT", "COLOR_STATUS_ACCENT"):
        lighter, darker = sorted((ground, status_bar._luminance(fset.hex_for(role))), reverse=True)
        assert (lighter + 0.05) / (darker + 0.05) > 3, role


def test_a_theme_in_the_home_wins_over_the_built_in_and_an_unknown_one_is_refused(monkeypatch, tmp_path):
    from js import paths

    monkeypatch.setattr(paths, "home", lambda: tmp_path)
    (tmp_path / "etc" / "themes").mkdir(parents=True)
    (tmp_path / "etc" / "themes" / "crush").write_text("fset PALETTE_04 #123456\n", encoding="utf-8")
    (tmp_path / "etc" / "themes" / "broken").write_text("fset COLOR_ERROR #123456\n", encoding="utf-8")
    assert setcmd.fset_command("THEME crush").error is None
    assert fset.hex_for("COLOR_ERROR") == "#123456"
    assert setcmd.fset_command("THEME no-such-theme").error is not None
    assert setcmd.fset_command("THEME broken").error is not None
    assert fset.theme_name() == "crush"


def test_the_debug_switch_is_a_set_setting_and_fset_refuses_it():
    live = settings.seed_defaults()
    assert setcmd.set_command(live, "DEBUG on").error is None
    assert settings.knob(live, "DEBUG") is True
    assert setcmd.fset_command("DEBUG on").error is not None
