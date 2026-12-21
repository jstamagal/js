"""`js --login`'s screen: the rows each tab lists, and the screen driven
headless through `cli.main`, writing the real files under the test's home."""

from __future__ import annotations

import sys

import pytest
from login_screen import CLEAR_LINE, DOWN, DRAW, END, ENTER, HOME, drive

from js import cli, dotenv, login_tui, logins, model_roles, paths, settings, settings_file


@pytest.fixture(autouse=True)
def at_a_terminal(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)


def _roles() -> dict:
    layer = settings_file.read(paths.global_settings_file()).settings
    return settings.get_dotted(layer, settings.spec_for("MODEL_ROLES").path, None)


# -- rows -------------------------------------------------------------------

def test_provider_rows_mark_a_login_ready_with_a_key_and_cached_models():
    saved = {
        "box": logins.Login("box", provider_base_url="http://box:8000/v1", provider_api_key="k"),
        "bare": logins.Login("bare", provider_base_url="http://bare/v1", provider_api_key="k"),
        "keyless": logins.Login("keyless", provider_base_url="http://keyless/v1"),
    }
    cache = {"box": ["a", "b"], "keyless": ["c"]}

    rows = {row.id: row for row in login_tui.provider_rows(saved, cache)}

    assert [row.id for row in login_tui.provider_rows(saved, cache)] == ["bare", "box", "keyless"]
    assert (rows["box"].ready, rows["box"].models, rows["box"].base_url) == (True, 2, "http://box:8000/v1")
    assert (rows["bare"].ready, rows["bare"].models) == (False, 0)
    assert rows["keyless"].ready is False


def test_key_rows_say_where_each_key_comes_from():
    keys = (("A_KEY", "a tool"), ("B_KEY", "b tool"), ("C_KEY", "c tool"))
    rows = login_tui.key_rows({"A_KEY": "from-file", "EXTRA": "x", "C_KEY": ""},
                              {"B_KEY": "from-env", "A_KEY": "env-loses"}, keys)

    assert [(row.name, row.use, row.source, row.value) for row in rows] == [
        ("A_KEY", "a tool", "file", "from-file"),
        ("B_KEY", "b tool", "environment", "from-env"),
        ("C_KEY", "c tool", "missing", ""),
        ("EXTRA", "", "file", "x"),
    ]


def test_role_rows_show_own_models_fallbacks_and_custom_roles():
    live = settings.seed_defaults()
    settings.set_dotted(live, ("MODEL",), "cpa/main")
    settings.set_dotted(live, ("MODEL_ROLES",), {"vision": {"model": "cpa/eyes", "effort": "low"},
                                                  "review": "cpa/critic"})

    rows = {row.name: row for row in login_tui.role_rows(live)}

    assert list(rows)[: len(model_roles.ROLES)] == [role.name for role in model_roles.ROLES]
    assert rows["default"].own == ("cpa/main", None)
    assert rows["vision"].own == ("cpa/eyes", "low")
    assert rows["visual-design"].own is None
    assert rows["visual-design"].auto == model_roles.Assignment("cpa/eyes", "low", "vision")
    assert rows["smol"].auto.source == "default"
    assert rows["review"].own == ("cpa/critic", None) and rows["review"].use == ""


def test_model_choices_and_filter():
    choices = login_tui.model_choices({"zeta": ["m1"], "cpa": ["gpt-5", "gemini-3-flash", "ag/gemini-flash"]})

    assert choices == ["cpa/gpt-5", "cpa/gemini-3-flash", "cpa/ag/gemini-flash", "zeta/m1"]
    assert login_tui.filter_models(choices, "") == choices
    assert login_tui.filter_models(choices, "FLASH gem") == ["cpa/gemini-3-flash", "cpa/ag/gemini-flash"]
    # Letters in order come after whole words.
    assert login_tui.filter_models(choices, "gpt5") == ["cpa/gpt-5"]
    assert login_tui.filter_models(choices, "nothing") == []


def test_a_typed_model_id_leads_when_nothing_cached_holds_it():
    logins.save_login(logins.Login("cpa", provider_api_key="k"))
    logins.cache_models("cpa", ["gpt-5", "gpt-5-mini"])
    screen = login_tui.LoginScreen()
    screen._open_picker("vision")

    screen.field.text = "gpt"
    assert screen._pick_list() == ["cpa/gpt-5", "cpa/gpt-5-mini", "gpt"]
    screen.field.text = "other/model"
    assert screen._pick_list()[0] == "other/model"
    screen.field.text = "two words"
    assert "two words" not in screen._pick_list()


def test_every_line_fits_the_screen():
    logins.save_login(logins.Login("a-provider-with-a-very-long-name", provider_api_key="k",
                                   provider_base_url="http://" + "x" * 120))
    logins.cache_models("a-provider-with-a-very-long-name", ["m" * 90])
    screen = login_tui.LoginScreen()
    for tab in range(3):
        screen.go(tab)
        for width in (40, 80, 100):
            lines = screen.text(width, 12).splitlines()
            assert len(lines) == 12
            assert max(len(line) for line in lines) <= width


# -- the screen -------------------------------------------------------------

def test_the_roles_tab_gives_vision_a_model_and_an_effort(monkeypatch):
    logins.save_login(logins.Login("cpa", provider_api_key="k"))
    logins.cache_models("cpa", ["gpt-5", "gemini-3-flash", "gemini-3-pro"])
    # 3 opens Roles; vision is its third row. Typing filters the picker;
    # Enter takes the first match, then → → → picks low on the effort row.
    frames = drive(monkeypatch, "3" + DOWN + DOWN + ENTER + DRAW + "gem pro" + DRAW + ENTER
                   + DRAW + "lll" + ENTER + DRAW + "q")

    assert cli.main(["--login"]) == 0
    assert _roles()["vision"] == {"model": "cpa/gemini-3-pro", "effort": "low"}
    assert any("cpa/gemini-3-pro" in frame and "gemini-3-flash" not in frame for frame in frames)


def test_d_takes_a_role_back_to_auto(monkeypatch):
    model_roles.set_role(paths.global_settings_file(), "vision", "cpa/eyes")
    drive(monkeypatch, "3" + DOWN + DOWN + "dq")

    assert cli.main(["--login"]) == 0
    assert "vision" not in _roles()


def test_a_new_role_and_a_default_model_need_no_effort(monkeypatch):
    # A typed id nothing cached holds leads the picker; Enter on the effort
    # row keeps inherit. Default, the first row, saves without one.
    drive(monkeypatch, "3" + END + ENTER + "review" + ENTER + DRAW + "box/critic" + ENTER
          + DRAW + ENTER + DRAW + HOME + ENTER + DRAW + "box/main" + ENTER + DRAW + "q")

    assert cli.main(["--login"]) == 0
    assert _roles()["review"] == "box/critic"
    layer = settings_file.read(paths.global_settings_file()).settings
    assert settings.knob(layer, "MODEL") == "box/main"


def test_the_keys_tab_edits_adds_and_clears_keys_in_the_env_file(monkeypatch):
    env = paths.global_env_file()
    env.parent.mkdir(parents=True, exist_ok=True)
    env.write_text("# mine\nTAVILY_API_KEY=old\nKEEP=1\n")
    # The first row is TYPESAFE_API_KEY, the second TAVILY_API_KEY.
    # The first row is TYPESAFE_API_KEY, the second TAVILY_API_KEY; an added
    # key gets the cursor, and d then y clears it again.
    drive(monkeypatch,
          "2" + DOWN + ENTER + "tvly-new" + ENTER
          + DRAW + END + ENTER + "HF_TOKEN" + ENTER + "hf secret" + ENTER
          + DRAW + "dy" + DRAW + "q")

    assert cli.main(["--login"]) == 0
    text = env.read_text()
    assert text.splitlines()[:2] == ["# mine", "TAVILY_API_KEY=tvly-new"]
    assert dotenv.parse(text) == {"TAVILY_API_KEY": "tvly-new", "KEEP": "1"}
    assert oct(env.stat().st_mode & 0o777) == "0o600"


def test_clearing_a_key_asks_first(monkeypatch):
    env = paths.global_env_file()
    env.parent.mkdir(parents=True, exist_ok=True)
    env.write_text("TYPESAFE_API_KEY=keep\n")
    drive(monkeypatch, "2dnq")

    assert cli.main(["--login"]) == 0
    assert dotenv.parse(env.read_text()) == {"TYPESAFE_API_KEY": "keep"}


def test_rename_on_the_screen_keeps_the_login_and_its_models(monkeypatch):
    logins.save_login(logins.Login("mine", provider_api_key="k"))
    logins.cache_models("mine", ["m"])
    drive(monkeypatch, "r" + CLEAR_LINE + "yours" + ENTER + DRAW + "q")

    assert cli.main(["--login"]) == 0
    assert list(logins.load_logins()) == ["yours"]
    assert logins.load_model_cache() == {"yours": ["m"]}


def test_removing_a_provider_asks_first(monkeypatch):
    logins.save_login(logins.Login("mine", provider_api_key="k"))
    drive(monkeypatch, "dnq")

    assert cli.main(["--login"]) == 0
    assert list(logins.load_logins()) == ["mine"]
