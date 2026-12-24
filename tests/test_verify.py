"""Verification checks the active configuration directories."""

import pytest

from js import cli, paths
from js.verify import verify


def test_verify_ignores_configuration_inside_home_worktrees(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    nested = paths.home() / "worktrees" / "x" / "jsrc"
    nested.parent.mkdir(parents=True)
    nested.write_text("set PARALLEL_RESULTS_MAX invalid\n")

    errors = verify()

    assert not any(str(nested) in error for error in errors)


@pytest.mark.parametrize("layer", ["home", "project"])
def test_verify_checks_presets_in_configuration_directory(monkeypatch, tmp_path, layer):
    monkeypatch.chdir(tmp_path)
    directory = paths.home() if layer == "home" else tmp_path / ".js"
    directory.mkdir(parents=True)
    preset = directory / "jsrc.broken"
    preset.write_text("set PARALLEL_RESULTS_MAX invalid\n")

    errors = verify()

    assert any(str(preset) in error and "PARALLEL_RESULTS_MAX" in error for error in errors)


@pytest.mark.parametrize("argv", [["--verify"], ["--verify", "defaultagent"]])
def test_verify_reports_a_tools_entry_the_run_would_refuse(monkeypatch, tmp_path, capsys, argv):
    monkeypatch.chdir(tmp_path)
    cli.main([*argv, "--tools", "read"])
    known = capsys.readouterr().err.splitlines()
    assert cli.main([*argv, "--tools", "nomatch*"]) == 1
    refused = set(capsys.readouterr().err.splitlines()) - set(known)
    assert any("nomatch*" in line for line in refused)
