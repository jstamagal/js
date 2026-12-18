"""/save writes only what the operator changed in the session: no provider,
endpoint, key or default the environment, a login or js itself put in. Nothing
but /save writes the user's settings.json."""

from __future__ import annotations

import json
import os

from repl_driver import record_turns, type_into_js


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
    assert json.loads(saved.read_text(encoding="utf-8"))["tools"]["web"]["FETCH_TIMEOUT"] == 77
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


def test_what_the_operator_wrote_is_left_as_it_is(monkeypatch, tmp_path):
    saved, project = _home(monkeypatch, tmp_path)
    saved.parent.mkdir(parents=True)
    saved.write_text('{"_comment": "mine", "mine": {"READ_LINES_MAX": 33}}\n', encoding="utf-8")

    _type(monkeypatch, project, ["/set FETCH_TIMEOUT 77", "/save"])

    written = json.loads(saved.read_text(encoding="utf-8"))
    assert written["_comment"] == "mine" and written["mine"] == {"READ_LINES_MAX": 33}
    assert _set(saved) == {"READ_LINES_MAX": 33, "FETCH_TIMEOUT": 77}
    assert sorted(path.name for path in saved.parent.glob("settings*")) == ["settings.json"]


def test_save_moves_the_settings_lines_of_the_jsrc_first(monkeypatch, tmp_path):
    saved, project = _home(monkeypatch, tmp_path)
    jsrc = saved.with_name("jsrc")
    jsrc.parent.mkdir(parents=True)
    jsrc.write_text("set READ_LINES_MAX 33\nset FETCH_TIMEOUT 5\nalias hi echo hi\n", encoding="utf-8")

    _type(monkeypatch, project, ["/set FETCH_TIMEOUT 77", "/save"])

    assert _set(saved) == {"READ_LINES_MAX": 33, "FETCH_TIMEOUT": 77}
    assert jsrc.read_text(encoding="utf-8") == "alias hi echo hi\n"
    [copy] = (saved.parent / "var" / "lib" / "migrate").glob("*/jsrc")
    assert copy.read_text(encoding="utf-8") == "set READ_LINES_MAX 33\nset FETCH_TIMEOUT 5\nalias hi echo hi\n"


def test_save_with_any_word_but_server_writes_nothing(monkeypatch, tmp_path):
    """`/save foo.rc` is a usage error, not a save into the settings file."""
    saved, project = _home(monkeypatch, tmp_path)

    _type(monkeypatch, project, ["/set FETCH_TIMEOUT 77", "/save mine.rc"])

    assert not saved.exists()
