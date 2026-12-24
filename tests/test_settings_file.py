"""settings.json: one file per layer, in tabs and sections; what reads it,
what writes it, and the REPL taking an edit of it live."""

from __future__ import annotations

import json
import os

import pytest

from js import (
    fset,
    messages as msgs,
    paths,
    setting_layers,
    settings,
    settings_file,
    settings_watch,
)
from js.config import config_files, run_settings


def _write(path, document) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(document if isinstance(document, str) else json.dumps(document, indent=2), encoding="utf-8")


def test_real_json_values_load_wherever_a_setting_sits_and_comments_are_ignored(tmp_path):
    path = tmp_path / "settings.json"
    _write(path, {
        "_comment": "mine",
        "mcp": {"_comment": "x", "servers": {
            "_MCP_SERVERS": "what it does",
            "MCP_SERVERS": {"cua": {"load": "off", "command": "/bin/cua", "args": ["mcp"]}},
            "MCP_TIMEOUT": 300}},
        "anything": {"deeper": {"SUBAGENT_INHERIT_MODEL": True, "JAIL_ENV": {"HF_TOKEN": "HF_READ"}}},
        "look": {"theme": {"THEME": "crush"}},
    })
    layer = settings_file.read(path)
    assert layer.settings == {"MCP_SERVERS": {"cua": {"load": "off", "command": "/bin/cua", "args": ["mcp"]}},
                              "MCP_TIMEOUT": 300.0, "SUBAGENT_INHERIT_MODEL": True,
                              "JAIL_ENV": {"HF_TOKEN": "HF_READ"}}
    assert layer.fset == {"THEME": "crush"}


def _not_json(text: str) -> msgs.Said:
    """How js names what Python's json says is wrong with ``text``."""
    with pytest.raises(json.JSONDecodeError) as broken:
        json.loads(text)
    at = broken.value
    return msgs.SETTINGS_FILE_NOT_JSON.said(location=f"settings.json:{at.lineno}:{at.colno}", error=at.msg)


@pytest.mark.parametrize("text, facts", [
    ('{"a": {"MCP_TIMEOUT": 3,}}', [_not_json('{"a": {"MCP_TIMEOUT": 3,}}')]),
    ('{"tools": {"files": {"READ_LINES_MAX": "many"}}}', ["settings.json:1", "READ_LINES_MAX", "many"]),
    ('{"x": {"READ_LINES_MAX": 1}, "y": {"READ_LINES_MAX": 2}}',
     [msgs.SETTINGS_FILE_TWICE.said(location="settings.json:1", key="READ_LINES_MAX")]),
    ('{"x": {"THEME": "no-such-theme"}}', ["settings.json:1", "THEME"]),
    ('{"x": {"SUBAGENT_INHERIT_MODEL": "on"}}', ["settings.json:1", "SUBAGENT_INHERIT_MODEL"]),
    ('[1, 2]', [msgs.SETTINGS_FILE_NOT_OBJECT.said(location="settings.json")]),
])
def test_a_file_js_cannot_use_is_one_line_naming_where_and_none_of_it_is_used(tmp_path, monkeypatch, text, facts):
    monkeypatch.setattr(settings_file, "shown", lambda path: path.name)
    path = tmp_path / "settings.json"
    _write(path, text)
    with pytest.raises(settings_file.SettingsFileError) as refused:
        settings_file.read(path)
    assert all(fact in str(refused.value) for fact in facts), str(refused.value)
    store = settings.seed_defaults()
    warnings = setting_layers.load_config_files([path], store)
    assert store == settings.seed_defaults()
    assert warnings == [msgs.SETTINGS_FILE_SKIPPED.said(error=str(refused.value))]


@pytest.mark.parametrize("key, value, error", [
    ("TOOL_DISPLAY", 1, msgs.SETTINGS_FILE_UNKNOWN.said(key="TOOL_DISPLAY")),
    ("read_lines_max", 1, msgs.SETTINGS_FILE_SPELLED.said(key="read_lines_max", name="READ_LINES_MAX")),
    ("section", 1, msgs.SETTINGS_FILE_SECTION_NOT_OBJECT.said(key="section")),
])
def test_a_name_js_does_not_have_costs_only_itself(tmp_path, key, value, error):
    path = tmp_path / "settings.json"
    _write(path, json.dumps({key: value, "x": {"MCP_TIMEOUT": 7}, "THEME": "paper"}, indent=2))
    store = settings.seed_defaults()
    [warning] = setting_layers.load_config_files([path], store)
    named = msgs.SETTINGS_FILE_BAD_KEY.said(location=f"{settings_file.shown(path)}:2", error=error)
    assert warning == msgs.SETTINGS_FILE_IGNORED.said(error=named)
    assert store == {**settings.seed_defaults(), "MCP_TIMEOUT": 7} and fset.theme_name() == "paper"


def test_a_secret_s_bad_value_is_not_repeated(tmp_path):
    path = tmp_path / "settings.json"
    _write(path, {"x": {"API_KEY": 12345678}})
    with pytest.raises(settings_file.SettingsFileError) as refused:
        settings_file.read(path)
    assert "12345678" not in str(refused.value)


def test_null_is_nothing_set_and_clears_a_lower_layer(tmp_path):
    low, high = tmp_path / "low.json", tmp_path / "high.json"
    _write(low, {"m": {"PROVIDER": "deepseek", "EFFORT": "high"}})
    _write(high, {"m": {"PROVIDER": None}})
    found = setting_layers.collect_settings([low, high], env={})
    assert "PROVIDER" not in found and found["EFFORT"] == "high"


def test_a_project_settings_file_overrides_the_home_and_a_local_one_overrides_both(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setattr(paths, "home", lambda: home)
    project = tmp_path / "work"
    (project / ".git").mkdir(parents=True)
    _write(home / "settings.json", {"mcp": {"servers": {"MCP_TIMEOUT": 300}}, "x": {"READ_LINES_MAX": 5}})
    _write(project / ".js" / "settings.json", {"mcp": {"servers": {"MCP_TIMEOUT": 30}}})
    found = run_settings(project)
    assert found["MCP_TIMEOUT"] == 30 and found["READ_LINES_MAX"] == 5
    _write(project / ".js" / "settings.local.json", {"y": {"MCP_TIMEOUT": 3}})
    assert run_settings(project)["MCP_TIMEOUT"] == 3
    monkeypatch.setenv("JS_MCP_TIMEOUT", "1")
    assert run_settings(project)["MCP_TIMEOUT"] == 1


def test_a_layer_s_jsrc_set_line_runs_over_its_settings_file(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setattr(paths, "home", lambda: home)
    _write(home / "settings.json", {"x": {"MCP_TIMEOUT": 300}})
    _write(home / "jsrc", "set MCP_TIMEOUT 7\n")
    assert run_settings(tmp_path)["MCP_TIMEOUT"] == 7
    assert config_files(tmp_path)[:2] == [home / "settings.json", home / "jsrc"]


def test_update_puts_a_new_setting_in_its_stock_section_and_keeps_everything_else(tmp_path):
    path = tmp_path / "settings.json"
    _write(path, {"_comment": "mine", "mine": {"_note": "keep", "READ_LINES_MAX": 3},
                  "subagents": {"limits": {"SUBAGENT_TREE_MAX": 20}}})
    settings_file.update(path, {"SUBAGENT_WORKERS_MAX": 16, "READ_LINES_MAX": 4, "MCP_TIMEOUT": 300.0})
    written = json.loads(path.read_text(encoding="utf-8"))
    assert written["mine"] == {"_note": "keep", "READ_LINES_MAX": 4}
    assert written["_comment"] == "mine"
    assert written["subagents"]["limits"]["SUBAGENT_TREE_MAX"] == 20
    for key, value in {"SUBAGENT_WORKERS_MAX": 16, "MCP_TIMEOUT": 300}.items():
        tab, section = settings_file.place(key)
        assert written[tab][section][key] == value
    settings_file.update(path, {"MODEL": "cpa/x"})
    everything = {"SUBAGENT_WORKERS_MAX": 16, "SUBAGENT_TREE_MAX": 20, "READ_LINES_MAX": 4, "MODEL": "cpa/x"}
    assert settings_file.read(path).settings == {**everything, "MCP_TIMEOUT": 300}
    settings_file.update(path, {"MCP_TIMEOUT": settings_file.REMOVE})
    assert settings_file.read(path).settings == everything
    assert "MCP_TIMEOUT" not in path.read_text(encoding="utf-8")


def test_a_file_js_cannot_use_is_never_written_over(tmp_path):
    path = tmp_path / "settings.json"
    _write(path, "{ broken")
    with pytest.raises(settings_file.SettingsFileError):
        settings_file.update(path, {"MCP_TIMEOUT": 3.0})
    assert path.read_text(encoding="utf-8") == "{ broken"


# -- the REPL's watch -------------------------------------------------------

def _bump(path) -> None:
    """Make a rewrite visible to the watch even within one clock tick."""
    stat = path.stat()
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))


def test_the_watch_names_only_what_a_file_edit_changed(tmp_path):
    path = tmp_path / "settings.json"
    _write(path, {"x": {"MCP_TIMEOUT": 300, "READ_LINES_MAX": 5}})
    watch = settings_watch.SettingsWatch([path, tmp_path / "jsrc"])
    assert watch.check() is None
    _write(path, {"x": {"MCP_TIMEOUT": 30, "READ_LINES_MAX": 5}, "look": {"theme": {"THEME": "crush"}}})
    _bump(path)
    reload = watch.check()
    assert reload.error is None and reload.keys == ["MCP_TIMEOUT"]
    assert reload.settings["MCP_TIMEOUT"] == 30 and reload.entries == {"THEME": "crush"}
    assert watch.check() is None


def test_a_broken_edit_is_one_line_and_the_next_good_one_counts_from_the_last_good(tmp_path):
    path = tmp_path / "settings.json"
    _write(path, {"x": {"MCP_TIMEOUT": 300}})
    watch = settings_watch.SettingsWatch([path])
    _write(path, '{"x": {"MCP_TIMEOUT": 30,}}')
    _bump(path)
    reload = watch.check()
    with pytest.raises(settings_file.SettingsFileError) as broken:
        settings_file.read(path)
    assert reload.keys == [] and reload.error == msgs.SETTINGS_FILE_KEPT.said(error=str(broken.value))
    _write(path, {"x": {"MCP_TIMEOUT": 31}})
    _bump(path)
    assert watch.check().keys == ["MCP_TIMEOUT"]


def test_the_watch_leaves_the_live_banner_and_fset_entries(tmp_path):
    path = tmp_path / "settings.json"
    _write(path, {"x": {"BANNER": "file"}, "look": {"theme": {"THEME": "crush"}}})
    fset.set_entry("THEME", "paper")
    banner = msgs.BANNER
    watch = settings_watch.SettingsWatch([path])
    _write(path, {"x": {"BANNER": "file2"}})
    _bump(path)
    watch.check()
    assert fset.theme_name() == "paper" and msgs.BANNER == banner
