"""`js auth login`'s screen: the rows each tab lists, and the screen driven
headless through `cli.main`, writing the real files under the test's home."""

from __future__ import annotations

import json
import sys

import pytest
from login_screen import CLEAR_LINE, DOWN, DRAW, END, ENTER, ESC, HOME, SPACE, drive

from js import (
    cli,
    dotenv,
    install,
    login_tui,
    login_tui_kit,
    login_tui_models,
    login_tui_providers,
    login_tui_settings,
    logins,
    messages as msgs,
    model_roles,
    paths,
    providers,
    settings,
    settings_file,
)
from js.model_roles import Entry


@pytest.fixture(autouse=True)
def at_a_terminal(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)


def _layer() -> dict:
    return settings_file.read(paths.global_settings_file()).settings


def _roles() -> dict:
    return _layer().get("MODEL_ROLES")


def _fetch(monkeypatch, models=(), metadata=None) -> list[logins.Login]:
    """Each login the screen fetches models for is recorded; the server lists
    `models`, which the model catalog tags with no wire dialect."""
    from js import login_cli

    monkeypatch.setattr(login_cli, "dialect_map", lambda _provider_id: {})
    fetched: list[logins.Login] = []

    def fetch(login):
        fetched.append(login)
        return list(models), dict(metadata or {})

    monkeypatch.setattr(logins, "test_login_with_metadata", fetch)
    return fetched


def _down_to(name: str, names) -> str:
    """The keys that take the cursor from the first of ``names`` to ``name``."""
    return DOWN * list(names).index(name)


def _role(name: str) -> str:
    """The keys that open Roles with the cursor on ``name``."""
    return "3" + _down_to(name, model_roles.names(None))


def _key(name: str) -> str:
    """The keys that open Keys with the cursor on ``name``."""
    return "2" + _down_to(name, (known for known, _use in install.KEYS))


def _form(*keys: str) -> login_tui_providers.ProviderForm:
    """The connection form these keys open from the first tab."""
    screen = login_tui.LoginScreen()
    for key in keys:
        screen.key(key)
    form = screen.top()
    assert isinstance(form, login_tui_providers.ProviderForm)
    return form


def _fill(form: login_tui_providers.ProviderForm, button: str, **typed: str) -> str:
    """The keys that type into ``form``'s fields by name, then press ``button``."""
    shown = [form.fields[index].key for index in form.visible()]
    return "".join(typed.get(name, "") + DOWN for name in shown[:shown.index(button)]) + ENTER


# -- rows -------------------------------------------------------------------

def test_provider_status_marks_a_login_ready_with_a_key_and_cached_models():
    box = logins.Login("box", provider_base_url="http://box:8000/v1", provider_api_key="k")
    provider = providers.provider_for_login("box")
    ready = login_tui_providers.provider_status(box, 2, provider)
    # Saved, but no models kept yet.
    no_models = login_tui_providers.provider_status(box, 0, provider)
    # A provider that needs a key and has none.
    no_key = login_tui_providers.provider_status(logins.Login("openai"), 3, providers.provider_for_login("openai"))
    assert ready not in (no_models, no_key)


def test_key_rows_say_where_each_key_comes_from():
    keys = (("A_KEY", "a tool"), ("B_KEY", "b tool"), ("C_KEY", "c tool"))
    rows = login_tui.key_rows({"A_KEY": "from-file", "EXTRA": "x", "C_KEY": ""},
                              {"B_KEY": "from-env", "A_KEY": "env-wins"}, keys)

    # The environment wins over the .env, as `dotenv.load` fills only what is
    # unset; the row says the file has a value too.
    assert sorted((row.name, row.use, row.source, row.value, row.in_file) for row in rows) == [
        ("A_KEY", "a tool", "environment", "env-wins", True),
        ("B_KEY", "b tool", "environment", "from-env", False),
        ("C_KEY", "c tool", "missing", "", False),
        ("EXTRA", "", "file", "x", True),
    ]


def test_role_rows_show_own_models_fallbacks_and_custom_roles():
    logins.save_login(logins.Login("cpa", provider_base_url="http://127.0.0.1:9/v1", provider_api_key="k"))
    live = settings.seed_defaults()
    settings.set_dotted(live, ("MODEL",), "cpa/main")
    settings.set_dotted(live, ("EFFORT",), "high")
    settings.set_dotted(live, ("MODEL_ROLES",), {"vision": {"model": "cpa/eyes", "fallback": ["cpa/other", "x/y"], "effort": "low"},
                                                  "review": "cpa/critic"})

    rows = {row.name: row for row in login_tui.role_rows(live)}

    assert rows.keys() == {role.name for role in model_roles.ROLES} | {"review"}
    # Default is the plain MODEL while nothing sets the role.
    assert rows["default"].own == Entry("cpa/main")
    assert rows["vision"].own == Entry("cpa/eyes", ("cpa/other", "x/y"), "low")
    cell = "".join(text for _style, text in login_tui.role_cell(rows["vision"]))
    assert all(part in cell for part in ("cpa/eyes", "low", msgs.LOGIN_ROLE_FALLBACKS.text(count=2)))
    assert rows["visual-design"].own is None and rows["visual-design"].here.model == "eyes"
    assert rows["smol"].own is None and not rows["smol"].here.model
    assert rows["review"].own == Entry("cpa/critic") and rows["review"].use == ""


def test_model_choices_and_filter():
    choices = login_tui_models.model_choices({"zeta": ["m1"], "cpa": ["gpt-5", "gemini-3-flash", "ag/gemini-flash"]})

    assert sorted(choices) == ["cpa/ag/gemini-flash", "cpa/gemini-3-flash", "cpa/gpt-5", "zeta/m1"]
    assert [c for c in choices if login_tui_kit.matches(c, "")] == choices
    assert {c for c in choices if login_tui_kit.matches(c, "FLASH gem")} == {"cpa/gemini-3-flash",
                                                                             "cpa/ag/gemini-flash"}
    # Letters run on from the start of a word.
    assert [c for c in choices if login_tui_kit.matches(c, "gpt5")] == ["cpa/gpt-5"]
    assert [c for c in choices if login_tui_kit.matches(c, "nothing")] == []


def test_a_typed_model_id_leads_when_nothing_cached_holds_it():
    logins.save_login(logins.Login("cpa", provider_api_key="k"))
    logins.cache_models("cpa", ["gpt-5", "gpt-5-mini"])
    screen = login_tui.LoginScreen("roles")
    picker = login_tui_models.ModelPicker(screen, "vision", lambda _model: None)

    for char in "gpt":
        picker.key(char)
    assert sorted(picker.rows) == ["cpa/gpt-5", "cpa/gpt-5-mini", "gpt"]
    picker.edit.set("other/model")
    picker.key("end")
    picker.refilter()
    assert picker.rows[0] == "other/model"
    picker.edit.set("two words")
    picker.refilter()
    assert "two words" not in picker.rows


def test_a_click_moves_the_cursor_and_a_second_one_opens_the_row():
    for name in ("one", "two"):
        logins.save_login(logins.Login(name, provider_api_key="k"))
    logins.cache_models("two", ["m1", "m2"])
    screen = login_tui.LoginScreen("providers")

    def click(row: int) -> None:
        screen.top().click(row)(0)

    click(1)
    assert screen.top().cursor == 1 and isinstance(screen.top(), login_tui_providers.ProvidersView)
    click(1)
    assert isinstance(screen.top(), login_tui_providers.ProviderDetail) and screen.top().pid == "two"

    screen.pop()
    login_tui_providers.open_models(screen, "two")
    checklist = screen.top()
    click(1)
    assert checklist.kept == {"m1", "m2"}
    click(1)  # in the checklist a click on the cursor's row is space, not Enter
    assert checklist.kept == {"m1"} and screen.top() is checklist


def test_every_line_fits_the_screen():
    logins.save_login(logins.Login("a-provider-with-a-very-long-name", provider_api_key="k",
                                   provider_base_url="http://" + "x" * 120))
    logins.cache_models("a-provider-with-a-very-long-name", ["m" * 90])
    screen = login_tui.LoginScreen()
    for tab in login_tui.TABS:
        screen.go_tab(tab)
        for width in (40, 80, 100):
            lines = screen.text(width, 12).splitlines()
            assert len(lines) == 12
            assert max(len(line) for line in lines) <= width


# -- the screen -------------------------------------------------------------

def test_the_roles_tab_gives_vision_a_model_and_an_effort(monkeypatch):
    logins.save_login(logins.Login("cpa", provider_api_key="k"))
    logins.cache_models("cpa", ["gpt-5", "gemini-3-flash", "gemini-3-pro"])
    # 3 opens Roles. Typing filters the picker; Enter takes the first match.
    frames = drive(monkeypatch, _role("vision") + ENTER + DRAW + "gem pro" + DRAW + ENTER
                   + DRAW + _down_to("low", login_tui_models.EFFORTS) + ENTER + DRAW + "q")

    assert cli.main(["auth", "login"]) == 0
    assert _roles()["vision"] == {"model": "cpa/gemini-3-pro", "effort": "low"}
    assert any("cpa/gemini-3-pro" in frame and "gemini-3-flash" not in frame for frame in frames)


def test_d_takes_a_role_back_to_auto(monkeypatch):
    model_roles.set_role(paths.global_settings_file(), "vision", Entry("cpa/eyes"))
    drive(monkeypatch, _role("vision") + "d" + DRAW + "y" + DRAW + "q")

    assert cli.main(["auth", "login"]) == 0
    assert "vision" not in _roles()


def test_a_roles_fallbacks_are_reordered_added_and_removed(monkeypatch):
    logins.save_login(logins.Login("cpa-ant", provider_api_key="k"))
    logins.save_login(logins.Login("cpa-gpt", provider_api_key="k"))
    logins.cache_models("cpa-ant", ["claude-haiku-5-5", "claude-sonnet-5-6"])
    logins.cache_models("cpa-gpt", ["gpt-6-luna", "gpt-6.1-terra"])
    model_roles.set_role(paths.global_settings_file(), "default",
                         Entry("cpa-ant/claude-haiku-5-5", ("claude-opus >= 9", "claude-sonnet >= 5.6"), "low"))
    # f on default opens its fallbacks; J moves the first
    # down, then d removes it. f adds a family, its newest version offered and
    # typed over; m adds a model of the list and K moves it up.
    frames = drive(monkeypatch, _role("default") + "f" + DRAW + "J" + DRAW + "dy" + DRAW + "fluna" + DRAW + ENTER + DRAW
                   + CLEAR_LINE + "5.9" + ENTER + DRAW + "mterra" + DRAW + ENTER + DRAW + "K" + DRAW + ESC + "q")

    assert cli.main(["auth", "login"]) == 0
    # The main model and the effort stay through every change of the list.
    assert _roles()["default"] == {"model": "cpa-ant/claude-haiku-5-5", "effort": "low", "fallback": [
        "claude-sonnet >= 5.6", "cpa-gpt/gpt-6.1-terra", "gpt-luna >= 5.9"]}
    assert any("claude-sonnet >= 5.6" in frame and "cpa-ant/claude-sonnet-5-6" in frame for frame in frames)


def test_a_fallback_in_place_is_changed_and_the_last_one_taken_out_leaves_the_main_model(monkeypatch):
    logins.save_login(logins.Login("cpa-gpt", provider_api_key="k"))
    logins.cache_models("cpa-gpt", ["gpt-6-luna"])
    model_roles.set_role(paths.global_settings_file(), "tiny", Entry("cpa-gpt/x", ("gpt-luna >= 6",)))
    drive(monkeypatch, _role("tiny") + "f" + DRAW + ENTER + DRAW + CLEAR_LINE + "6.5" + ENTER + DRAW + ESC + "q",
          _role("tiny") + "f" + DRAW + "dy" + DRAW + ESC + "q")

    assert cli.main(["auth", "login"]) == 0
    assert _roles()["tiny"] == {"model": "cpa-gpt/x", "fallback": ["gpt-luna >= 6.5"]}
    assert cli.main(["auth", "login"]) == 0
    assert _roles()["tiny"] == "cpa-gpt/x"


def test_a_new_role_and_the_default_model_each_get_an_effort(monkeypatch):
    # A typed id nothing cached holds is the picker's only row. The new role
    # keeps auto (no effort of its own); default takes high.
    drive(monkeypatch, "3" + END + ENTER + DRAW + "review" + ENTER + DRAW + "box/critic" + ENTER
          + DRAW + ENTER + DRAW + HOME + _down_to("default", model_roles.names(None)) + ENTER + DRAW + "box/main" + ENTER
          + DRAW + _down_to("high", login_tui_models.EFFORTS) + ENTER + DRAW + "q")

    assert cli.main(["auth", "login"]) == 0
    assert _roles() == {"review": "box/critic", "default": {"model": "box/main", "effort": "high"}}


def test_the_first_login_saved_offers_to_fill_default(monkeypatch, no_main_model):
    _fetch(monkeypatch, ["alpha", "beta"])
    # c opens a custom endpoint; Fetch, Enter keeps both models, and the picker
    # for default is there: beta, at auto.
    form = _fill(_form("c"), "fetch", name="box", url="http://box:8000/v1", key="k")
    drive(monkeypatch, "c" + DRAW + form + DRAW + ENTER + DRAW + "beta" + ENTER + DRAW + ENTER + DRAW + "q")

    assert cli.main(["auth", "login"]) == 0
    assert _roles() == {"default": "box/beta"}


def test_the_keys_tab_edits_adds_and_clears_keys_in_the_env_file(monkeypatch):
    monkeypatch.delenv("SERPER_API_KEY", raising=False)
    env = paths.global_env_file()
    env.parent.mkdir(parents=True, exist_ok=True)
    env.write_text("# mine\nSERPER_API_KEY=old\nKEEP=1\n")
    # The field of SERPER_API_KEY holds the old value; an added key gets the
    # cursor, and d then y clears it again.
    drive(monkeypatch,
          _key("SERPER_API_KEY") + ENTER + DRAW + CLEAR_LINE + "sp-new" + ENTER
          + DRAW + END + ENTER + DRAW + "HF_TOKEN" + ENTER + DRAW + "hf secret" + ENTER
          + DRAW + "d" + DRAW + "y" + DRAW + "q")

    assert cli.main(["auth", "login"]) == 0
    text = env.read_text()
    assert text.splitlines()[:2] == ["# mine", "SERPER_API_KEY=sp-new"]
    assert dotenv.parse(text) == {"SERPER_API_KEY": "sp-new", "KEEP": "1"}
    assert oct(env.stat().st_mode & 0o777) == "0o600"


def test_clearing_a_key_asks_first(monkeypatch):
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    env = paths.global_env_file()
    env.parent.mkdir(parents=True, exist_ok=True)
    env.write_text("TYPESAFE_API_KEY=keep\n")
    drive(monkeypatch, _key("TYPESAFE_API_KEY") + "d" + DRAW + "n" + DRAW + "q")

    assert cli.main(["auth", "login"]) == 0
    assert dotenv.parse(env.read_text()) == {"TYPESAFE_API_KEY": "keep"}


def test_rename_on_the_screen_keeps_the_login_and_its_models(monkeypatch):
    logins.save_login(logins.Login("mine", provider_api_key="k"))
    logins.cache_models("mine", ["m"])
    drive(monkeypatch, "r" + DRAW + CLEAR_LINE + "yours" + ENTER + DRAW + "q")

    assert cli.main(["auth", "login"]) == 0
    assert list(logins.load_logins()) == ["yours"]
    assert logins.load_model_cache() == {"yours": ["m"]}


def test_removing_a_provider_asks_first(monkeypatch):
    logins.save_login(logins.Login("mine", provider_api_key="k"))
    drive(monkeypatch, "d" + DRAW + "n" + DRAW + "q")

    assert cli.main(["auth", "login"]) == 0
    assert list(logins.load_logins()) == ["mine"]


def test_adding_a_provider_offers_the_environment_key_and_caches_what_is_kept(monkeypatch):
    for name in ("DEEPSEEK_API_KEY", "DEEPSEEK_BASE_URL", "DEEPSEEK_MODEL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-from-env")
    metadata = {"deepseek-chat": logins.ModelCacheMetadata(context_window=128000)}
    fetched = _fetch(monkeypatch, ["deepseek-chat", "deepseek-reasoner"], metadata)
    # a opens the picker; in the form, Space takes the environment key. In
    # the checklist, space on the second row drops deepseek-reasoner; Enter
    # saves.
    form = _fill(_form("a", *"deepseek", "enter"), "fetch", env_key=SPACE)
    drive(monkeypatch, "a" + DRAW + "deepseek" + DRAW + ENTER + DRAW + form
          + DRAW + DOWN + SPACE + DRAW + ENTER + DRAW + ESC + DRAW + "q")

    assert cli.main(["auth", "login"]) == 0
    assert [login.provider_api_key for login in fetched] == ["sk-from-env"]
    assert logins.load_logins()["deepseek"].provider_api_key == "sk-from-env"
    assert logins.load_model_cache()["deepseek"] == ["deepseek-chat"]
    assert logins.cached_metadata("deepseek") == metadata


def test_a_server_whose_models_cannot_be_listed_is_saved_on_s(monkeypatch):
    def down(_login):
        raise ConnectionError("refused")

    monkeypatch.setattr(logins, "test_login_with_metadata", down)
    # c opens a custom endpoint.
    form = _fill(_form("c"), "fetch", name="box", url="http://box:8000/v1", key="k")
    frames = drive(monkeypatch, "c" + DRAW + form + DRAW + "s" + DRAW + ESC + DRAW + "q")

    assert cli.main(["auth", "login"]) == 0
    assert logins.load_logins()["box"].provider_base_url == "http://box:8000/v1"
    assert "box" not in logins.load_model_cache()
    assert any("refused" in frame for frame in frames)


def test_models_edit_drops_and_adds_models_without_a_fetch(monkeypatch):
    logins.save_login(logins.Login("box", provider_base_url="http://box/v1", provider_api_key="k"))
    logins.cache_models("box", ["alpha", "beta", "gamma"])
    monkeypatch.setattr(logins, "test_login_with_metadata", lambda _login: pytest.fail("unexpected fetch"))
    # / filters to beta; space drops it; + adds an id the server did not
    # list; Enter saves.
    drive(monkeypatch, "/" + DRAW + "beta" + ENTER + DRAW + SPACE + DRAW + ESC + DRAW + "+" + DRAW + "delta" + ENTER
          + DRAW + ENTER + DRAW + ESC + DRAW + "q")

    assert cli.main(["auth", "models", "box"]) == 0
    assert logins.load_model_cache()["box"] == ["alpha", "gamma", "delta"]


def test_p_on_a_kept_model_saves_its_parameters(monkeypatch):
    logins.save_login(logins.Login("box", provider_base_url="http://box/v1", provider_api_key="k"))
    logins.cache_models("box", ["alpha"])
    # p opens alpha's parameters; the cursor passes over their headings.
    parameters = [row.name for row in login_tui_settings.default_entries() if not isinstance(row, str)]
    drive(monkeypatch, "p" + DRAW + _down_to("CONTEXT_SIZE", parameters) + ENTER + DRAW + "32768" + ENTER + DRAW + ESC + DRAW + ESC + DRAW + ESC + DRAW + "q")

    assert cli.main(["auth", "models", "box"]) == 0
    assert logins.load_logins()["box"].model_defaults == {"alpha": {"CONTEXT_SIZE": 32768}}


def test_update_is_offline_and_keeps_the_defaults(monkeypatch):
    logins.save_login(logins.Login("box", provider_base_url="http://old/v1", provider_api_key="old",
                                   defaults={"EFFORT": "low"}))
    monkeypatch.setattr(logins, "test_login_with_metadata", lambda _login: pytest.fail("unexpected fetch"))
    # Enter opens box, u its form.
    form = _fill(_form("u"), "save", url=CLEAR_LINE + "http://new/v1", key=CLEAR_LINE + "new",
                 headers="Authorization=Bearer token")
    drive(monkeypatch, ENTER + DRAW + "u" + DRAW + form + DRAW + ESC + DRAW + "q")

    assert cli.main(["auth", "login"]) == 0
    saved = logins.load_logins()["box"]
    assert (saved.provider_base_url, saved.provider_api_key) == ("http://new/v1", "new")
    assert saved.provider_headers == {"Authorization": "Bearer token"}
    assert saved.defaults == {"EFFORT": "low"}


def test_connection_form_saves_and_prefills_a_key_link(monkeypatch, tmp_path):
    (tmp_path / "keys").write_text("BOX_KEY=sk-from-file")
    link = "file:~/keys:BOX_KEY"
    form = _fill(_form("c"), "save", name="box", url="http://box/v1", key=link)
    frames = drive(monkeypatch, "c" + DRAW + form + DRAW + ESC + DRAW + "q")
    assert cli.main(["auth", "login"]) == 0
    login = logins.load_logins()["box"]
    assert (login.provider_api_key_link, login.provider_api_key) == (link, "sk-from-file")
    assert all("sk-from-file" not in frame for frame in frames)
    monkeypatch.setenv("JS_PARANOID_MODE", "on")
    screen = login_tui.LoginScreen()
    assert link in screen.text(100, 25)
    screen.key("enter")
    assert link in screen.text(100, 25)
    screen.key("u")
    assert link in screen.text(100, 25)
    form = screen.top()
    assert form.field("key").edit.text == link
    form.field("key").edit.set("plain")
    form.submit("save")
    assert logins.load_logins()["box"].provider_api_key_link is None


def test_connection_form_rejects_a_broken_key_link():
    logins.save_login(logins.Login("box", provider_api_key="old"))
    screen = login_tui.LoginScreen()
    screen.key("u")
    form = screen.top()
    form.field("key").edit.set("file:~/missing:BOX_KEY")
    form.submit("save")
    assert screen.top() is form
    assert form.field("key").error
    assert form.fields[form.cursor] is form.field("key")
    assert logins.load_logins()["box"].provider_api_key == "old"


def test_leaving_the_update_form_leaves_the_store_untouched(monkeypatch):
    logins.save_login(logins.Login("box", provider_api_key="old"))
    before = logins.login_path().read_bytes()
    drive(monkeypatch, ENTER + DRAW + "u" + DRAW + CLEAR_LINE + "http://changed" + DRAW + ESC + DRAW + ESC + DRAW + "q")

    assert cli.main(["auth", "login"]) == 0
    assert logins.login_path().read_bytes() == before


def test_a_keyless_custom_endpoint_saves_the_placeholder_key(monkeypatch):
    _fetch(monkeypatch, ["m"])
    form = _fill(_form("c"), "fetch", name="box", url="http://box:8000/v1")
    drive(monkeypatch, "c" + DRAW + form + DRAW
          + ENTER + DRAW + ESC + DRAW + "q")

    monkeypatch.setenv("JS_LOCAL_API_KEY_PLACEHOLDER", "local-token")

    assert cli.main(["auth", "login"]) == 0
    assert logins.load_logins()["box"].provider_api_key == "local-token"


def test_settings_change_and_reset_a_setting_in_the_home_file(monkeypatch):
    # / finds the setting by its label; Enter switches it, and Escape leaves
    # the search with the cursor on it.
    shipped = settings.knob(settings.seed_defaults(), "AUTO_TITLE")
    label = next(entry.label for entry in login_tui_settings.entries() if entry.name == "AUTO_TITLE")
    find = "4" + DRAW + "/" + label + DRAW
    drive(monkeypatch, find + ENTER + DRAW + ESC + DRAW + "q")
    assert cli.main(["auth", "login"]) == 0
    assert settings.knob(_layer(), "AUTO_TITLE") is (not shipped)

    drive(monkeypatch, find + ESC + DRAW + "r" + DRAW + "q")
    assert cli.main(["auth", "login"]) == 0
    assert "AUTO_TITLE" not in str(settings_file.load_document(paths.global_settings_file()))


def test_t_in_the_checklist_tests_a_model_and_shows_its_answer(monkeypatch):
    from types import SimpleNamespace

    from js import login_cli

    logins.save_login(logins.Login("box", provider_base_url="http://box/v1", provider_api_key="k"))
    logins.cache_models("box", ["first", "second"])
    tested: list[str] = []

    def stream_model(**kwargs):
        tested.append(kwargs["model_id"])
        return SimpleNamespace(text="an answer")

    monkeypatch.setattr(login_cli.model_client, "stream_model", stream_model)
    frames = drive(monkeypatch, DOWN + "t" + DRAW + DRAW + ESC + DRAW + ESC + DRAW + ESC + DRAW + "q")

    assert cli.main(["auth", "models", "box"]) == 0
    assert tested == ["second"]
    assert any("an answer" in frame for frame in frames)


def test_the_roles_reset_while_the_fallbacks_of_one_are_open_close_its_list():
    model_roles.set_role(paths.global_settings_file(), "tiny", Entry("box/x", ("box/y",)))
    screen = login_tui.LoginScreen()
    at = list(model_roles.names(None)).index("tiny")
    for key in ("3", *["down"] * at, "f", "4", "/", *"MODEL_ROLES", "c-r", "escape", "3"):
        screen.key(key, key)
    assert not _roles()
    screen.top().body(80, 24)


def test_the_screen_opens_on_a_role_whose_provider_name_cannot_be_and_names_it():
    path = paths.global_settings_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"MODEL_ROLES": {"tiny": {"model": "bad!/x", "fallback": ["worse!/y"]}}}))
    screen = login_tui.LoginScreen()
    assert "bad!" in screen.status[1]
    at = list(model_roles.names(None)).index("tiny")
    for key in ("3", *["down"] * at, "f", "escape", "e", "escape", "enter"):
        screen.key(key, key)
        screen.top().body(80, 24)


def test_a_typed_model_whose_provider_name_cannot_be_is_not_saved(monkeypatch):
    # Saved, it would stop the screen itself from opening again.
    drive(monkeypatch, _role("tiny") + ENTER + DRAW + "bad!/x" + ENTER + DRAW + ENTER + DRAW + ESC + "q" + "q", "q")
    cli.main(["auth", "login"])
    assert not _roles()
    assert cli.main(["auth", "login"]) == 0
