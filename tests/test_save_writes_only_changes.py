"""/save writes only what the operator changed in the session: no provider,
endpoint, key or default the environment, a login or js itself put in. Nothing
but /save writes the user's settings.json."""

from __future__ import annotations

import json
import os

import pytest
from repl_driver import record_turns, type_into_js

from js import fset, messages as msgs, settings_file
from js.logins import Login, save_login


def _home(monkeypatch, tmp_path):
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(home / ".local" / "share"))
    for name in [name for name in os.environ if name.startswith("JS_")]:
        monkeypatch.delenv(name)
    project = tmp_path / "project"
    project.mkdir()
    return home / ".js" / "settings.json", project


def _set(path) -> dict:
    """The settings a settings file sets, by name, its comments left out."""
    found: dict = {}

    def walk(section: dict) -> None:
        for key, value in section.items():
            if key.startswith("_"):
                continue
            if key == key.lower() and isinstance(value, dict):
                walk(value)
            else:
                found[key] = value

    walk(json.loads(path.read_text(encoding="utf-8")))
    return found


def _type(monkeypatch, project, lines) -> None:
    """Type `lines` into js started in `project`; none of them is a turn."""
    monkeypatch.chdir(project)
    turns = record_turns(monkeypatch)
    assert type_into_js(monkeypatch, lines) == 0
    assert turns == []


def test_save_writes_only_the_setting_changed_this_session(monkeypatch, tmp_path):
    saved, project = _home(monkeypatch, tmp_path)
    monkeypatch.setenv("JS_BASE_URL", "http://env.test/v1")
    monkeypatch.setenv("JS_API_KEY", "env-key")

    _type(monkeypatch, project, ["/set FETCH_TIMEOUT 77", "/save"])

    assert _set(saved) == {"FETCH_TIMEOUT": 77}
    assert not saved.with_name("jsrc").exists()


def test_save_with_nothing_changed_writes_no_settings_file(monkeypatch, tmp_path):
    saved, project = _home(monkeypatch, tmp_path)
    monkeypatch.setenv("JS_BASE_URL", "http://env.test/v1")

    _type(monkeypatch, project, ["/save"])

    assert not saved.exists()


def test_a_second_save_adds_only_what_changed_after_the_first(monkeypatch, tmp_path):
    saved, project = _home(monkeypatch, tmp_path)

    _type(monkeypatch, project, ["/set FETCH_TIMEOUT 77", "/save", "/set READ_LINES_MAX 5", "/save"])

    assert _set(saved) == {"READ_LINES_MAX": 5, "FETCH_TIMEOUT": 77}


@pytest.mark.parametrize(("typed", "kept"), [
    ([], None),
    (["/set FETCH_TIMEOUT 77", "/set EFFORT high"], {"FETCH_TIMEOUT": 77, "EFFORT": "high"}),
])
def test_save_after_a_change_of_agent_leaves_out_what_the_agent_brought(monkeypatch, tmp_path, typed, kept):
    saved, project = _home(monkeypatch, tmp_path)
    save_login(Login(provider_id="beta", sdk_provider_id="anthropic", provider_base_url="https://beta.test",
                     provider_api_key="k"))
    coder = saved.parent / "etc" / "agents" / "coder"
    coder.mkdir(parents=True)
    (coder / "01-prompt.md").write_text("CODER\n", encoding="utf-8")
    (coder / "agent.yaml").write_text("tools: []\nmodel: beta/of-coder\nreasoning: low\nmax_tokens: 3000\n",
                                      encoding="utf-8")

    _type(monkeypatch, project, [*typed, "/agent coder", "/save"])

    assert (_set(saved) if saved.exists() else None) == kept


@pytest.mark.parametrize("chosen", ["beta/b", "beta/start"])
def test_save_after_set_and_model_writes_the_model_the_chat_is_on(monkeypatch, tmp_path, chosen):
    saved, project = _home(monkeypatch, tmp_path)
    saved.parent.mkdir(parents=True)
    saved.write_text('{"MODEL": "beta/start"}\n', encoding="utf-8")
    save_login(Login(provider_id="beta", sdk_provider_id="anthropic", provider_base_url="https://beta.test",
                     provider_api_key="k"))

    _type(monkeypatch, project, ["/set MODEL beta/a", f"/model {chosen}", "/save"])

    assert _set(saved) == {"MODEL": chosen}


def test_what_the_operator_wrote_is_left_as_it_is(monkeypatch, tmp_path):
    saved, project = _home(monkeypatch, tmp_path)
    saved.parent.mkdir(parents=True)
    saved.write_text('{"_comment": "mine", "mine": {"READ_LINES_MAX": 33}}\n', encoding="utf-8")

    _type(monkeypatch, project, ["/set FETCH_TIMEOUT 77", "/save"])

    written = json.loads(saved.read_text(encoding="utf-8"))
    assert written["_comment"] == "mine" and written["mine"] == {"READ_LINES_MAX": 33}
    assert _set(saved) == {"READ_LINES_MAX": 33, "FETCH_TIMEOUT": 77}
    assert sorted(path.name for path in saved.parent.glob("settings*")) == ["settings.json"]


def test_save_leaves_the_jsrc_and_names_what_its_lines_set_back(monkeypatch, tmp_path, capsys):
    saved, project = _home(monkeypatch, tmp_path)
    jsrc = saved.with_name("jsrc")
    jsrc.parent.mkdir(parents=True)
    text = "set FETCH_TIMEOUT 5\nalias hi echo hi\n"
    jsrc.write_text(text, encoding="utf-8")

    _type(monkeypatch, project, ["/set FETCH_TIMEOUT 77", "/save"])

    assert _set(saved) == {"FETCH_TIMEOUT": 77}
    assert jsrc.read_text(encoding="utf-8") == text
    out = capsys.readouterr()
    assert msgs.SAVE_SET_BACK.words(key="FETCH_TIMEOUT", path=settings_file.shown(jsrc)) in fset.plain(out.out + out.err)


def test_save_with_any_word_but_server_writes_nothing(monkeypatch, tmp_path):
    """`/save foo.rc` is a usage error, not a save into the settings file."""
    saved, project = _home(monkeypatch, tmp_path)

    _type(monkeypatch, project, ["/set FETCH_TIMEOUT 77", "/save mine.rc"])

    assert not saved.exists()
