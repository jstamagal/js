"""PARANOID_MODE where js reads it outside a turn: js --login and install."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from js import login_cli, logins, providers, setting_layers


def _no_provider_env(monkeypatch, provider_id):
    provider = providers.provider_for_login(provider_id)
    for name in provider.api_key_env + provider.base_url_env + provider.model_env:
        monkeypatch.delenv(name, raising=False)


def _at_a_terminal(monkeypatch) -> None:
    import sys

    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)


def test_login_test_request_carries_extra_headers_and_the_scrub_header(monkeypatch, tmp_path: Path):
    from login_screen import DRAW, ESC, drive

    from js import cli

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("JS_EXTRA_HEADERS", "X-Pool: fofa")
    monkeypatch.delenv("JS_PARANOID_MODE", raising=False)
    _no_provider_env(monkeypatch, "opencode-go")
    sent = {}

    def fake_stream_model(**kwargs):
        sent.update(kwargs)
        return SimpleNamespace(text="2")

    # js --login opencode-go opens the saved login's details; t sends the
    # test request to its model.
    logins.save_login(logins.Login(provider_id="opencode-go", provider_api_key="sk",
                                   provider_headers={"X-Saved": "1"}))
    logins.cache_models("opencode-go", ["m"])
    monkeypatch.setattr(login_cli.model_client, "stream_model", fake_stream_model)
    _at_a_terminal(monkeypatch)
    drive(monkeypatch, "t" + DRAW + DRAW + ESC + DRAW + ESC + DRAW + "q")
    assert cli.main(["--login", "opencode-go"]) == 0
    assert sent["model_id"] == "m"
    assert sent["provider_headers"] == {"X-Saved": "1", "X-Pool": "fofa", "X-JS-Scrub": "on"}


def _login_key_as_shown(monkeypatch, *argv: str) -> str:
    """The key in OPENAI_API_KEY as `js ARGV` shows it where the openai
    login's form offers that key; the form is left there."""
    import re

    from login_screen import DRAW, ESC, drive

    from js import cli, messages as msgs

    _no_provider_env(monkeypatch, "openai")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-1234567890abcd")
    before = msgs.LOGIN_FIELD_ENV_KEY.text(name="OPENAI_API_KEY", key="\0").split("\0")[0]
    _at_a_terminal(monkeypatch)
    frames = drive(monkeypatch, DRAW + ESC + DRAW + "q")
    assert cli.main(list(argv)) == 0
    shown = {match.group(1) for frame in frames for match in re.finditer(re.escape(before) + r"(\S+)", frame)}
    [key] = shown
    return key


def test_project_jsrc_paranoid_mode_masks_login_keys(monkeypatch, tmp_path: Path):
    monkeypatch.delenv("JS_PARANOID_MODE", raising=False)
    project = tmp_path / "project"
    (project / ".js").mkdir(parents=True)
    (project / ".git").mkdir()
    (project / ".js" / "jsrc").write_text("set PARANOID_MODE on\n")
    monkeypatch.chdir(project)
    assert _login_key_as_shown(monkeypatch, "--login", "openai") != "sk-1234567890abcd"


SENTINEL = "SENTINEL-SECRET-4417"
SECRET_SAMPLES = {
    "API_KEY": SENTINEL,
    "EXTRA_HEADERS": f"Authorization: Bearer {SENTINEL}",
    "EXTRA_PARAMS": json.dumps({"api_key": SENTINEL}),
    "MCP_SERVERS": json.dumps({"x": {"command": "srv", "env": {"TOKEN": SENTINEL}}}),
    "ENDPOINT_DEFAULT_KEY": SENTINEL,
    "SERPER_API_KEY": SENTINEL,
    "TAVILY_API_KEY": SENTINEL,
    "EXA_API_KEY": SENTINEL,
    "CONTEXT7_API_KEY": SENTINEL,
    "TYPESAFE_API_KEY": SENTINEL,
}


def test_every_secret_setting_is_masked_everywhere_settings_are_shown(tmp_path):
    from dataclasses import replace

    from test_config_compaction_layers import _compact_test_cfg

    from js import compaction_flight, setcmd, settings

    secret_keys = {spec.key for spec in settings.REGISTRY if spec.secret}
    assert set(SECRET_SAMPLES) == secret_keys  # a new secret setting needs a sample here

    for key, raw in SECRET_SAMPLES.items():
        store = settings.seed_defaults()
        setcmd.set_command(store, "PARANOID_MODE on")
        changed = setcmd.set_command(store, f"{key} {raw}")
        assert changed.error is None, (key, changed.error)
        printed = [*changed.lines, *setcmd.show_lines(store, key).lines, *setcmd.show_lines(store).lines,
                   *setcmd.show_lines_effective(store).lines]
        assert not any(SENTINEL in line for line in printed), key

        cfg = replace(_compact_test_cfg(tmp_path / key, {"COMPACTION_LOG_DIR": str(tmp_path / key / "f")}),
                      paranoid_mode="on")
        cfg.settings.update(store)
        flight = compaction_flight.CompactionFlight(
            cfg, "sys", [], trigger="test", forced=True, focus="", preserve_from=0, details={},
            directory=compaction_flight.flight_log_dir(cfg))
        flight.close()
        assert SENTINEL not in flight.path.read_text(), key


def test_an_extra_on_the_login_command_line_masks_the_login_screens(monkeypatch, tmp_path: Path):
    from js import config

    monkeypatch.delenv("JS_PARANOID_MODE", raising=False)
    monkeypatch.chdir(tmp_path)
    try:
        shown = _login_key_as_shown(monkeypatch, "--extra", "PARANOID_MODE=on", "--login=openai")
    finally:
        config.set_invocation(config.InvocationSources())
    assert shown != "sk-1234567890abcd"


BAD_SECRET_VALUES = {
    "API_KEY": None,  # any string is a valid key
    "EXTRA_HEADERS": f"Authorization {SENTINEL}",
    "EXTRA_HEADERS escaped": json.dumps(f"X-Ok: 1\n{SENTINEL}"),
    "EXTRA_PARAMS": f"[{SENTINEL}",
    "MCP_SERVERS": f"{{{SENTINEL}",
    "ENDPOINT_DEFAULT_KEY": None,  # any string is a valid key
    "SERPER_API_KEY": None,
    "TAVILY_API_KEY": None,
    "EXA_API_KEY": None,
    "CONTEXT7_API_KEY": None,
    "TYPESAFE_API_KEY": None,
}


def test_an_invalid_value_for_a_secret_setting_is_never_echoed(monkeypatch, capsys):
    from js import setcmd, settings

    secret_keys = {spec.key for spec in settings.REGISTRY if spec.secret}
    assert {name.split()[0] for name in BAD_SECRET_VALUES} == secret_keys  # a new secret setting needs one here
    for name, bad in BAD_SECRET_VALUES.items():
        key = name.split()[0]
        if bad is None:
            continue
        for mode in ("off", "on"):
            store = settings.seed_defaults()
            setcmd.set_command(store, f"PARANOID_MODE {mode}")
            result = setcmd.set_command(store, f"{key} {bad}")
            assert result.error and SENTINEL not in result.error, (key, mode, result.error)
        with pytest.raises(ValueError) as caught:
            setting_layers.parse_extra_arg(f"{key}={bad}")
        assert SENTINEL not in str(caught.value), key
        capsys.readouterr()
        setting_layers.apply_env_overrides({}, {f"JS_{key}": bad})
        warned = capsys.readouterr().err
        assert warned and SENTINEL not in warned, key


def test_login_test_request_carries_extra_headers_and_the_scrub_header_without_a_screen(monkeypatch, tmp_path: Path):
    from js import cli, model_client

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("JS_EXTRA_HEADERS", "X-Pool: fofa")
    monkeypatch.delenv("JS_PARANOID_MODE", raising=False)
    _no_provider_env(monkeypatch, "opencode-go")
    sent = {}

    def fake_stream_model(**kwargs):
        sent.update(kwargs)
        return SimpleNamespace(text="2")

    # A saved login's headers carry over when it logs in again; --test sends
    # its one request to the model the login picks.
    logins.save_login(logins.Login(provider_id="opencode-go", provider_api_key="sk",
                                   provider_headers={"X-Saved": "1"}))
    monkeypatch.setattr(logins, "test_login_with_metadata", lambda login: (["m"], {}))
    monkeypatch.setattr(model_client, "stream_model", fake_stream_model)
    assert cli.main(["--login", "opencode-go", "--test", "--non-interactive"]) == 0
    assert sent["model_id"] == "m"
    assert sent["provider_headers"] == {"X-Saved": "1", "X-Pool": "fofa", "X-JS-Scrub": "on"}


def _flag_login_key_as_shown(monkeypatch, capsys, *argv: str) -> str:
    """The key in OPENAI_API_KEY as `js ARGV` shows it when the openai login
    takes it with --api-key-env."""
    from js import cli

    _no_provider_env(monkeypatch, "openai")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-1234567890abcd")
    capsys.readouterr()
    assert cli.main([*argv, "--api-key-env", "OPENAI_API_KEY", "--no-fetch", "--json"]) == 0
    return json.loads(capsys.readouterr().out.strip().splitlines()[-1])["api_key"]


def test_project_jsrc_paranoid_mode_masks_login_keys_without_a_screen(monkeypatch, capsys, tmp_path: Path):
    monkeypatch.delenv("JS_PARANOID_MODE", raising=False)
    project = tmp_path / "project"
    (project / ".js").mkdir(parents=True)
    (project / ".git").mkdir()
    (project / ".js" / "jsrc").write_text("set PARANOID_MODE on\n")
    monkeypatch.chdir(project)
    assert _flag_login_key_as_shown(monkeypatch, capsys, "--login", "openai") != "sk-1234567890abcd"


SENTINEL = "SENTINEL-SECRET-4417"
SECRET_SAMPLES = {
    "API_KEY": SENTINEL,
    "EXTRA_HEADERS": f"Authorization: Bearer {SENTINEL}",
    "EXTRA_PARAMS": json.dumps({"api_key": SENTINEL}),
    "MCP_SERVERS": json.dumps({"x": {"command": "srv", "env": {"TOKEN": SENTINEL}}}),
    "ENDPOINT_DEFAULT_KEY": SENTINEL,
    "SERPER_API_KEY": SENTINEL,
    "TAVILY_API_KEY": SENTINEL,
    "EXA_API_KEY": SENTINEL,
    "CONTEXT7_API_KEY": SENTINEL,
    "TYPESAFE_API_KEY": SENTINEL,
}


def test_an_extra_on_the_login_command_line_masks_a_flag_login(monkeypatch, capsys, tmp_path: Path):
    from js import config

    monkeypatch.delenv("JS_PARANOID_MODE", raising=False)
    monkeypatch.chdir(tmp_path)
    try:
        shown = _flag_login_key_as_shown(monkeypatch, capsys, "--extra", "PARANOID_MODE=on", "--login=openai")
    finally:
        config.set_invocation(config.InvocationSources())
    assert shown != "sk-1234567890abcd"


BAD_SECRET_VALUES = {
    "API_KEY": None,  # any string is a valid key
    "EXTRA_HEADERS": f"Authorization {SENTINEL}",
    "EXTRA_HEADERS escaped": json.dumps(f"X-Ok: 1\n{SENTINEL}"),
    "EXTRA_PARAMS": f"[{SENTINEL}",
    "MCP_SERVERS": f"{{{SENTINEL}",
    "ENDPOINT_DEFAULT_KEY": None,  # any string is a valid key
    "SERPER_API_KEY": None,
    "TAVILY_API_KEY": None,
    "EXA_API_KEY": None,
    "CONTEXT7_API_KEY": None,
    "TYPESAFE_API_KEY": None,
}
