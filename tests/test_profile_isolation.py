"""The shared profile fixture must also protect subprocess and HOME-only tests."""

import os
import subprocess
import sys

from js import paths


def test_default_paths_follow_a_replaced_home(monkeypatch, tmp_path):
    home = tmp_path / "another-home"
    monkeypatch.setenv("HOME", str(home))
    assert paths.home() == home / ".js"
    assert paths.global_config_file() == home / ".js" / "jsrc"
    assert paths.sessions_root() == home / ".js" / "var" / "sessions"
    assert "JS_SESSION" not in os.environ


def test_subprocess_inherits_isolated_profile(tmp_path):
    result = subprocess.run(
        [sys.executable, "-c", "from js.paths import sessions_root; print(sessions_root())"],
        capture_output=True, text=True, check=True, timeout=10,
    )
    assert result.stdout.strip() == str(tmp_path / ".js" / "var" / "sessions")


def test_xdg_variables_do_not_move_the_home(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "explicit-data"))
    assert paths.sessions_root() == tmp_path / ".js" / "var" / "sessions"
