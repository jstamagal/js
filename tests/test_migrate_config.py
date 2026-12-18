"""`js --migrate-config`: the settings lines of each jsrc moved into the
settings.json beside it, a copy kept first; a legacy config.toml into the
home's settings.json; and the old setting names a jsrc line is renamed from."""

from __future__ import annotations

import json

import pytest

from js import fset, migrate_config, paths, setting_layers, settings, settings_file

# The owner's kind of jsrc: settings, a nested JSON value, a commented-out
# line, an fset line and boot commands.
_JSRC = """set SUBAGENT_WORKERS_MAX 16
set MCP_SERVERS {"cua": {"load": "off", "command": "/bin/cua", "args": ["mcp"]}}
set MCP_TIMEOUT 300
# set JAIL_BIND ["~/.gitconfig", "~/.cache:rw"]
set JAIL_BIND ["~/.gitconfig", "~/.cache/uv:rw"]
set JAIL_ENV {"HF_TOKEN": "HF_READ_ONLY_TOKEN"}
set SUBAGENT_INHERIT_MODEL on
fset theme crush
alias hi echo hi
on session_start exec true
"""


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(paths, "home", lambda: home)
    monkeypatch.chdir(tmp_path)
    return home


def _loaded(files):
    found = settings.seed_defaults()
    with fset.held():
        warnings = setting_layers.load_config_files(files, found)
        entries = fset.overrides()
    return found, entries, warnings


def test_migrate_moves_the_settings_lines_and_keeps_the_boot_commands(home):
    jsrc = home / "jsrc"
    jsrc.write_text(_JSRC, encoding="utf-8")
    before = _loaded([jsrc])

    assert migrate_config.run_migrate_config() == 0

    target = home / "settings.json"
    assert jsrc.read_text(encoding="utf-8") == "alias hi echo hi\non session_start exec true\n"
    assert _loaded([target, jsrc]) == before
    written = json.loads(target.read_text(encoding="utf-8"))
    assert written["mcp"]["servers"]["MCP_SERVERS"] == {"cua": {"load": "off", "command": "/bin/cua", "args": ["mcp"]}}
    assert written["subagents"]["limits"]["SUBAGENT_WORKERS_MAX"] == 16
    assert written["subagents"]["model"]["SUBAGENT_INHERIT_MODEL"] is True
    assert written["jail"]["paths"]["JAIL_BIND"] == ["~/.gitconfig", "~/.cache/uv:rw"]
    assert written["jail"]["paths"]["_JAIL_BIND_commented_out"] == ["~/.gitconfig", "~/.cache:rw"]
    assert written["look"]["theme"]["THEME"] == "crush"
    assert written["subagents"]["limits"]["_SUBAGENT_WORKERS_MAX"] == settings.SPEC_BY_KEY["SUBAGENT_WORKERS_MAX"].doc
    [copy] = (home / "var" / "lib" / "migrate").glob("*/jsrc")
    assert copy.read_text(encoding="utf-8") == _JSRC


def test_comments_above_a_moved_line_go_with_it_and_other_comments_stay(home):
    jsrc = home / "jsrc"
    jsrc.write_text("# my boot commands\nalias hi echo hi\n\n# set the timeout high:\n#   the server is slow\n"
                    "#set MCP_TIMEOUT 15\n# the stock read cap\n#set READ_LINES_MAX " + str(settings.default_value("READ_LINES_MAX"))
                    + "\n# more workers\nset SUBAGENT_WORKERS_MAX 16\n# set things right, says prose\non session_end exec true\n",
                    encoding="utf-8")
    assert migrate_config.run_migrate_config() == 0
    assert jsrc.read_text(encoding="utf-8") == (
        "# my boot commands\nalias hi echo hi\n\n# set things right, says prose\non session_end exec true\n")
    written = json.loads((home / "settings.json").read_text(encoding="utf-8"))
    servers = written["mcp"]["servers"]
    assert servers["_MCP_TIMEOUT_commented_out"] == 15 and "MCP_TIMEOUT" not in servers
    assert servers["_MCP_TIMEOUT_note"] == "set the timeout high: the server is slow"
    assert written["subagents"]["limits"]["_SUBAGENT_WORKERS_MAX_note"] == "more workers"
    assert "READ_LINES_MAX" not in json.dumps(written)


def test_a_second_migrate_has_nothing_to_move(home, capsys):
    (home / "jsrc").write_text(_JSRC, encoding="utf-8")
    assert migrate_config.run_migrate_config() == 0
    capsys.readouterr()
    assert migrate_config.run_migrate_config() == 0
    assert "Nothing to move" in capsys.readouterr().out


def test_a_jsrc_of_only_settings_keeps_a_line_saying_what_it_is_for(home):
    jsrc = home / "jsrc"
    jsrc.write_text("set MCP_TIMEOUT 300\n", encoding="utf-8")
    assert migrate_config.run_migrate_config() == 0
    assert jsrc.read_text(encoding="utf-8").startswith("# Commands js runs as it starts")
    assert _loaded([home / "settings.json", jsrc])[0]["MCP_TIMEOUT"] == 300


def test_each_project_jsrc_moves_into_its_own_settings_file(home, tmp_path, monkeypatch):
    project = tmp_path / "project"
    (project / ".git").mkdir(parents=True)
    layer = project / ".js"
    layer.mkdir()
    monkeypatch.chdir(project)
    (layer / "jsrc").write_text("set MCP_TIMEOUT 9\n", encoding="utf-8")
    (layer / "jsrc.local").write_text("set MCP_TIMEOUT 11\n", encoding="utf-8")
    assert migrate_config.run_migrate_config() == 0
    assert settings_file.read(layer / "settings.json").settings == {"MCP_TIMEOUT": 9.0}
    assert settings_file.read(layer / "settings.local.json").settings == {"MCP_TIMEOUT": 11.0}


def test_a_settings_file_js_cannot_use_is_not_written_over(home, capsys):
    (home / "jsrc").write_text("set MCP_TIMEOUT 300\n", encoding="utf-8")
    (home / "settings.json").write_text("{ not json", encoding="utf-8")
    assert migrate_config.run_migrate_config() == 1
    assert (home / "settings.json").read_text(encoding="utf-8") == "{ not json"
    assert (home / "jsrc").read_text(encoding="utf-8") == "set MCP_TIMEOUT 300\n"
    assert "not JSON" in capsys.readouterr().err


def test_a_legacy_config_toml_becomes_the_home_settings_file(home):
    (home / "config.toml").write_text('[model]\nid = "cpa/x"\n', encoding="utf-8")
    assert migrate_config.run_migrate_config() == 0
    assert settings_file.read(home / "settings.json").settings == {"MODEL": "cpa/x"}


# --- a jsrc file is rewritten ---

def _jsrc(text: str):
    from js.rename import rename_old_names

    return rename_old_names(text)


@pytest.mark.parametrize("old, new", [
    ("SET history.cwd_first on", "SET HISTORY_ORDER cwd"),
    ("alias hc set history.cwd_first off", "alias hc set HISTORY_ORDER last"),
    ("set provider.extra.thinking.type enabled", "set EXTRA_PARAMS.thinking.type enabled"),
    ("set history.cwd_first 'off'", "set HISTORY_ORDER 'last'"),
    ("set compact.context_window_overrides.openai/gpt-6 128000", "set CONTEXT_SIZE_PER_MODEL.openai/gpt-6 128000"),
    ("#   example:  set model.id cpa/x", "#   example:  set MODEL cpa/x"),
])
def test_a_jsrc_line_changes_only_its_setting_name(old, new):
    assert _jsrc(old) == (new, [])


@pytest.mark.parametrize("line, new", [
    ("set history.file /tmp/history.file", "set HISTORY_FILE /tmp/history.file"),
    ("set API_KEY sk-JS_TEMP=x", "set API_KEY sk-JS_TEMP=x"),
    ('set provider.extra {"meta":"JS_AGENT"}', 'set EXTRA_PARAMS {"meta":"JS_AGENT"}'),
])
def test_a_value_holding_an_old_name_is_kept_and_reported(line, new):
    assert _jsrc(line) == (new, [(1, "")])


def test_a_deleted_setting_is_commented_out_and_reported():
    assert _jsrc("set compact.context_window 4096") == ("#set compact.context_window 4096", [(1, " (setting deleted)")])
    assert _jsrc("on turn_start set limits.max_bash_output_ceiling 9")[1] == [(1, " (setting deleted)")]


# --- any other file is only reported on ---


def test_no_old_env_name_is_an_env_name_js_reads_now():
    from js import settings
    from js.rename import RENAMED_ENV

    current = {settings.canonical_env_name(spec.key) for spec in settings.REGISTRY}
    assert sorted(current & set(RENAMED_ENV)) == []


# ---------------------------------------------------------------------------
# A jsrc js loads is never rewritten
# ---------------------------------------------------------------------------

def _load(path):
    from js import settings

    loaded = settings.seed_defaults()
    return loaded, setting_layers.load_config_files([path], loaded)


def test_a_new_names_jsrc_that_mentions_an_old_name_is_left_as_it_is(tmp_path):
    from js import settings

    rc = tmp_path / "rc"
    rc.mkdir()
    jsrc = rc / "jsrc"
    text = 'set SHELL_ENV_KEEP PATH,JS_TEMP\nset BANNER "was model.id"\nalias m echo agent=forge\n'
    jsrc.write_text(text, encoding="utf-8")

    loaded, _warnings = _load(jsrc)

    assert jsrc.read_bytes() == text.encode("utf-8")
    assert list(rc.iterdir()) == [jsrc]
    assert settings.knob(loaded, "BANNER") == "was model.id"
