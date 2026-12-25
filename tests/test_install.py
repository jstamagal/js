"""What `just install` asks (js.install): the keys missing from the
environment and ~/.js/.env, and a default model when the one js starts with
has no provider to run on. Every test runs in the tmp HOME the conftest
installs; answers are scripted."""

from __future__ import annotations

import stat

import pytest

from js import dotenv, install, logins, paths


def _answers(*replies):
    """An ask that returns `replies` in order and records each prompt."""
    asked: list[str] = []
    pending = list(replies)

    def ask(prompt):
        asked.append(prompt)
        return pending.pop(0)

    ask.asked = asked
    return ask


def _key_answers(**answers):
    """An ask that gives each key a prompt names its answer, Enter for the
    others, and records each prompt."""
    asked: list[str] = []

    def ask(prompt):
        asked.append(prompt)
        return next((answer for name, answer in answers.items() if name in prompt), "")

    ask.asked = asked
    return ask


def _names(missing):
    return [name for name, _use in missing]


def _write_jsrc(text: str) -> None:
    path = paths.global_config_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _login(provider_id: str, models: list[str]) -> None:
    logins.save_login(logins.Login(provider_id=provider_id, provider_api_key="k"))
    logins.cache_models(provider_id, models)


# --- keys -------------------------------------------------------------------------


def test_a_key_in_the_environment_or_the_env_file_is_not_missing():
    env_file = paths.global_env_file()
    env_file.parent.mkdir(parents=True, exist_ok=True)
    env_file.write_text("SERPER_API_KEY=from-file\nCONTEXT7_API_KEY=\n", encoding="utf-8")

    missing = install.missing_keys({"TYPESAFE_API_KEY": "from-env"}, env_file)

    assert _names(missing) == ["CONTEXT7_API_KEY"]


def test_answers_are_saved_mode_600_and_enter_skips():
    env_file = paths.global_env_file()
    ask = _key_answers(TYPESAFE_API_KEY="ts-key", CONTEXT7_API_KEY="  c7-key  ")

    saved = install.ask_keys({}, env_file, ask)

    assert sorted(saved) == ["CONTEXT7_API_KEY", "TYPESAFE_API_KEY"]
    assert len(ask.asked) == len(install.KEYS)
    assert dotenv.parse(env_file.read_text(encoding="utf-8")) == {
        "TYPESAFE_API_KEY": "ts-key", "CONTEXT7_API_KEY": "c7-key"}
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600


def test_a_rerun_asks_only_for_the_keys_still_missing():
    env_file = paths.global_env_file()
    install.ask_keys({}, env_file, _key_answers(TYPESAFE_API_KEY="ts-key"))
    ask = _key_answers(SERPER_API_KEY="serper-key")

    install.ask_keys({}, env_file, ask)

    named = [[name for name, _use in install.KEYS if name in prompt] for prompt in ask.asked]
    assert sorted(named) == [["CONTEXT7_API_KEY"], ["SERPER_API_KEY"]]
    assert _names(install.missing_keys({}, env_file)) == ["CONTEXT7_API_KEY"]


def test_a_closed_terminal_stops_the_questions():
    ask = _answers(None)
    with pytest.raises(install.Cancelled):
        install.ask_keys({}, paths.global_env_file(), ask)
    assert len(ask.asked) == 1


def test_ctrl_c_at_a_key_prompt_ends_the_install_without_the_model_question(monkeypatch):
    """One Ctrl-C stops `just install`; it used to fall through to ask_model."""
    monkeypatch.setattr(install.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(install.sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(install, "_asker", lambda _read: _answers(None))
    monkeypatch.setattr(install, "ask_model", lambda *a, **k: pytest.fail("asked for a model after Ctrl-C"))
    assert install.main([], environ={}) == 130


def test_a_key_joins_an_existing_env_file_and_tightens_its_mode():
    env_file = paths.global_env_file()
    env_file.parent.mkdir(parents=True, exist_ok=True)
    env_file.write_bytes(b"OTHER=1\nLATIN=caf\xe9")
    env_file.chmod(0o644)

    install.ask_keys({}, env_file, _key_answers(CONTEXT7_API_KEY="a b#c"))

    assert env_file.read_bytes() == b'OTHER=1\nLATIN=caf\xe9\nCONTEXT7_API_KEY="a b#c"\n'
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600


# --- the default model -------------------------------------------------------------


def test_a_model_whose_provider_has_a_saved_login_routes():
    _write_jsrc("set MODEL deepseek/deepseek-v4-flash\n")
    assert install.default_model({}) == ("deepseek/deepseek-v4-flash", False)
    _login("deepseek", ["deepseek-v4-flash"])
    assert install.default_model({}) == ("deepseek/deepseek-v4-flash", True)


@pytest.mark.parametrize("model", ["@cf/model", "bad!provider/model"])
def test_invalid_provider_model_is_unrouted_and_can_be_skipped(model):
    text = f"set MODEL {model}\n"
    _write_jsrc(text)

    assert install.default_model({}) == (model, False)
    ask = _answers("")
    assert install.ask_model({}, ask, add_provider=pytest.fail) is None
    assert len(ask.asked) == 1
    assert paths.global_config_file().read_text(encoding="utf-8") == text


def test_a_routed_default_model_asks_nothing():
    _write_jsrc("set MODEL deepseek/deepseek-v4-flash\n")
    _login("deepseek", ["deepseek-v4-flash"])
    ask = _answers()

    assert install.ask_model({}, ask, add_provider=pytest.fail) is None
    assert ask.asked == []


def test_the_login_flow_runs_until_the_default_routes_and_the_jsrc_is_left_alone():
    text = "# mine\nset MODEL mimo/mimo-v3\nset DEBUG off\nalias x /help\n"
    _write_jsrc(text)
    _login("deepseek", ["deepseek-flash"])
    ask = _answers("a")

    install.ask_model({}, ask, add_provider=lambda: _login("mimo", ["mimo-v3"]))

    assert len(ask.asked) == 1
    assert install.default_model({}) == ("mimo/mimo-v3", True)
    assert paths.global_config_file().read_text(encoding="utf-8") == text


def test_enter_skips_and_leaves_the_jsrc_alone():
    text = "set MODEL mimo/mimo-v3\n"
    _write_jsrc(text)

    assert install.ask_model({}, _answers(""), add_provider=pytest.fail) is None
    assert paths.global_config_file().read_text(encoding="utf-8") == text


# --- without a terminal -------------------------------------------------------------


def test_without_a_terminal_it_names_what_is_missing_and_asks_nothing(monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    monkeypatch.setattr(install, "getpass", pytest.fail)

    assert install.main([], environ={"SERPER_API_KEY": "x"}) == 0

    out = capsys.readouterr().out
    assert "TYPESAFE_API_KEY" in out and "SERPER_API_KEY" not in out
    assert not paths.global_config_file().exists()
    assert not paths.global_env_file().exists()


def test_install_yes_saves_keys_from_the_environment_and_asks_nothing(monkeypatch):
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("sys.stdout.isatty", lambda: True)
    monkeypatch.setattr(install, "getpass", pytest.fail)
    monkeypatch.setattr(install, "input", pytest.fail, raising=False)

    assert install.main([], environ={"JS_INSTALL_YES": "1", "SERPER_API_KEY": "sp-1"}) == 0
    assert install.main([], environ={"JS_INSTALL_YES": "1", "SERPER_API_KEY": "sp-1"}) == 0

    saved = paths.global_env_file().read_text(encoding="utf-8")
    assert dotenv.parse(saved) == {"SERPER_API_KEY": "sp-1"}
    assert saved.count("SERPER_API_KEY") == 1
    assert stat.S_IMODE(paths.global_env_file().stat().st_mode) == 0o600


def test_a_home_js_cannot_read_does_not_stop_the_install(capsys):
    paths.global_env_file().mkdir(parents=True)  # unreadable to root too
    _write_jsrc("fset THEME nosuch\n")

    assert install.main([], environ={"JS_INSTALL_YES": "1", "SERPER_API_KEY": "sp-1"}) == 0

    out = capsys.readouterr().out
    assert str(paths.global_env_file()) in out and "nosuch" in out
