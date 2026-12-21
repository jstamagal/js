"""js.mcp_install: an install hook adds its MCP server to the home settings
file once, and never replaces one the operator already has."""

from __future__ import annotations

import json

from js import mcp_install, paths, settings_file


def _servers(path):
    return json.loads(path.read_text())["mcp"]["servers"]["MCP_SERVERS"]


def test_a_new_server_is_added_and_a_rerun_leaves_it(tmp_path):
    path = tmp_path / "settings.json"
    assert mcp_install.add_server(path, "sculta", {"command": "/t/sculta-mcp", "load": "lazy"})
    assert not mcp_install.add_server(path, "sculta", {"command": "/other"})
    assert _servers(path) == {"sculta": {"command": "/t/sculta-mcp", "load": "lazy"}}
    settings_file.read(path)  # still a settings file js loads


def test_the_operators_own_entry_and_other_servers_are_kept(tmp_path):
    path = tmp_path / "settings.json"
    settings_file.update(path, {"MCP_SERVERS": {"sculta": {"command": "/mine"}, "x": {"command": "/x"}}})
    assert not mcp_install.add_server(path, "sculta", {"command": "/theirs"})
    assert mcp_install.add_server(path, "github", {"command": "/gh-mcp", "args": ["stdio"], "load": "off"})
    assert _servers(path) == {"sculta": {"command": "/mine"}, "x": {"command": "/x"},
                              "github": {"command": "/gh-mcp", "args": ["stdio"], "load": "off"}}


def test_an_invalid_server_is_refused_and_nothing_is_written(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(paths, "home", lambda: tmp_path)
    assert mcp_install.main(["bad", '{"load": "sometimes"}']) == 1
    assert "bad" in capsys.readouterr().err
    assert not (tmp_path / "settings.json").exists()
