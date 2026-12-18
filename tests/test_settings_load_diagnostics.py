"""Explicit load failures are diagnostics, unlike absent optional roots."""

from js import cli, setting_layers, settings


def test_explicit_missing_load_reports_source_and_target_and_root_continues(tmp_path):
    source = tmp_path / "jsrc.local"
    source.write_text("load nosuch.rc\nset MODEL after-missing\n", encoding="utf-8")
    live = settings.seed_defaults()
    warnings = setting_layers.load_config_files([source], live)
    assert len(warnings) == 1
    assert str(source) in warnings[0]
    assert str(tmp_path / "nosuch.rc") in warnings[0]
    assert live["MODEL"] == "after-missing"


def test_nested_load_failure_reports_chain_once_and_preserves_stop_semantics(tmp_path):
    source, child = tmp_path / "jsrc", tmp_path / "child.rc"
    source.write_text("load child.rc\nset FETCH_TIMEOUT 17\n", encoding="utf-8")
    child.write_text("load missing.rc\nset MODEL must-not-apply\n", encoding="utf-8")
    live = settings.seed_defaults()
    warnings = setting_layers.load_config_files([source], live)
    assert len(warnings) == 1
    assert all(str(path) in warnings[0] for path in [source, child, tmp_path / "missing.rc"])
    assert live["MODEL"] != "must-not-apply"
    assert live["FETCH_TIMEOUT"] == 17


def test_loaded_bad_setting_reports_once_and_root_continues(tmp_path):
    source, child = tmp_path / "jsrc", tmp_path / "child.rc"
    source.write_text("load child.rc\nset FETCH_TIMEOUT 19\n", encoding="utf-8")
    child.write_text("set NOT_A_SETTING value\nset MODEL must-not-apply\n", encoding="utf-8")
    live = settings.seed_defaults()
    warnings = setting_layers.load_config_files([source], live)
    assert len(warnings) == 1
    assert str(child) in warnings[0]
    assert live["MODEL"] != "must-not-apply"
    assert live["FETCH_TIMEOUT"] == 19


def test_load_cycle_reports_source_and_target(tmp_path):
    source = tmp_path / "jsrc"
    source.write_text("load jsrc\n", encoding="utf-8")
    warnings = setting_layers.load_config_files([source], settings.seed_defaults())
    assert len(warnings) == 1
    assert str(source) in warnings[0]


def test_load_depth_failure_reports_once_and_root_continues(monkeypatch, tmp_path):
    from js import setcmd

    monkeypatch.setattr(setcmd, "MAX_LOAD_DEPTH", 2)
    source, child, third = (tmp_path / name for name in ["jsrc", "child.rc", "third.rc"])
    source.write_text("load child.rc\nset FETCH_TIMEOUT 23\n", encoding="utf-8")
    child.write_text("load third.rc\n", encoding="utf-8")
    third.write_text("set MODEL must-not-apply\n", encoding="utf-8")
    live = settings.seed_defaults()
    warnings = setting_layers.load_config_files([source], live)
    assert len(warnings) == 1
    assert str(source) in warnings[0] and str(child) in warnings[0]
    assert live["MODEL"] != "must-not-apply"
    assert live["FETCH_TIMEOUT"] == 23


def test_missing_optional_root_remains_silent_and_noncreating(tmp_path):
    source = tmp_path / "absent" / "jsrc.local"
    assert setting_layers.load_config_files([source], settings.seed_defaults()) == []
    assert not source.parent.exists()


def test_verify_cli_names_explicit_project_load_failure(monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)
    source = tmp_path / ".js" / "jsrc.local"
    source.parent.mkdir()
    source.write_text("load nonexistent-explicit.rc\n", encoding="utf-8")
    assert cli.main(["--verify"]) != 0
    captured = capsys.readouterr()
    output = captured.out + captured.err
    assert str(source) in output
    assert "nonexistent-explicit.rc" in output
