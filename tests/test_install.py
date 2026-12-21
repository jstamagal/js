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
    env_file.write_text("EXA_API_KEY=from-file\nSERPER_API_KEY=\n", encoding="utf-8")

    missing = install.missing_keys({"TAVILY_API_KEY": "from-env"}, env_file)

    assert _names(missing) == ["TYPESAFE_API_KEY", "SERPER_API_KEY", "CONTEXT7_API_KEY"]


def test_answers_are_saved_mode_600_and_enter_skips():
    env_file = paths.global_env_file()
    ask = _answers("ts-key", "", "  exa-key  ", "", "")

    saved = install.ask_keys({}, env_file, ask)

    assert saved == ["TYPESAFE_API_KEY", "EXA_API_KEY"]
    assert len(ask.asked) == len(install.KEYS)
    assert dotenv.parse(env_file.read_text(encoding="utf-8")) == {
        "TYPESAFE_API_KEY": "ts-key", "EXA_API_KEY": "exa-key"}
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600


def test_a_rerun_asks_only_for_the_keys_still_missing():
    env_file = paths.global_env_file()
    install.ask_keys({}, env_file, _answers("ts-key", "", "exa-key", "", ""))
    ask = _answers("tavily-key", "", "")

    install.ask_keys({}, env_file, ask)

    named = [[name for name, _use in install.KEYS if name in prompt] for prompt in ask.asked]
    assert named == [["TAVILY_API_KEY"], ["SERPER_API_KEY"], ["CONTEXT7_API_KEY"]]
    assert _names(install.missing_keys({}, env_file)) == ["SERPER_API_KEY", "CONTEXT7_API_KEY"]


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
    env_file.write_text("OTHER=1", encoding="utf-8")
    env_file.chmod(0o644)

    install.save_key(env_file, "EXA_API_KEY", "a b#c")

    assert dotenv.parse(env_file.read_text(encoding="utf-8")) == {"OTHER": "1", "EXA_API_KEY": "a b#c"}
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


def test_model_setup_accepts_supplied_answer_words():
    _write_jsrc("set MODEL mimo/mimo-v3\n")
    install.ask_model({}, _answers("new"), add_provider=lambda: _login("mimo", ["mimo-v3"]),
                      answers={"new": "add"})
    assert install.default_model({}) == ("mimo/mimo-v3", True)


def test_the_login_flow_runs_until_the_default_routes_and_the_jsrc_is_left_alone():
    text = "# mine\nset MODEL mimo/mimo-v3\nset NET_DISPLAY 2\nalias x /help\n"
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

    assert install.main([], environ={"TAVILY_API_KEY": "x"}) == 0

    out = capsys.readouterr().out
    assert "TYPESAFE_API_KEY" in out and "TAVILY_API_KEY" not in out
    assert not paths.global_config_file().exists()
    assert not paths.global_env_file().exists()


def test_install_yes_saves_keys_from_the_environment_and_asks_nothing(monkeypatch):
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("sys.stdout.isatty", lambda: True)
    monkeypatch.setattr(install, "getpass", pytest.fail)
    monkeypatch.setattr(install, "input", pytest.fail, raising=False)

    assert install.main([], environ={"JS_INSTALL_YES": "1", "TAVILY_API_KEY": "tv-1"}) == 0
    assert install.main([], environ={"JS_INSTALL_YES": "1", "TAVILY_API_KEY": "tv-1"}) == 0

    saved = paths.global_env_file().read_text(encoding="utf-8")
    assert dotenv.parse(saved) == {"TAVILY_API_KEY": "tv-1"}
    assert saved.count("TAVILY_API_KEY") == 1
    assert stat.S_IMODE(paths.global_env_file().stat().st_mode) == 0o600


def test_installer_accepts_key_catalogue_and_notice_sink(tmp_path, capsys):
    notices = []
    env_file = tmp_path / "environment"
    saved = install.ask_keys({}, env_file, _answers("value"),
                             keys=(("ASSEMBLY_KEY", "service"),),
                             say=lambda *args, **kwargs: notices.append((args, kwargs)))
    assert saved == ["ASSEMBLY_KEY"]
    assert dotenv.parse(env_file.read_text()) == {"ASSEMBLY_KEY": "value"}
    assert notices and capsys.readouterr().out == ""
