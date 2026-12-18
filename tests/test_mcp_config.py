from __future__ import annotations

import json
from dataclasses import FrozenInstanceError

import pytest

from js import mcp_config, messages as msgs, setcmd, setting_layers, settings, settings_save
from js.config import InvocationSources, from_env

ENV_SECRET = "MCP_ENV_SENTINEL_DO_NOT_PRINT"
HEADER_SECRET = "MCP_HEADER_SENTINEL_DO_NOT_PRINT"


def _servers(**updates):
    value = {
        "Local Files": {
            "command": "mcp-files",
            "args": ["--safe"],
            "env": {"TOKEN": ENV_SECRET},
        },
        "remote": {
            "url": "https://mcp.example.test/rpc",
            "headers": {"Authorization": f"Bearer {HEADER_SECRET}"},
        },
        "disabled": {"load": "off", "command": "never-start"},
    }
    value.update(updates)
    return value


def test_resolve_both_transports_defaults_off_filtering_and_immutability():
    resolved = mcp_config.resolve({"MCP_SERVERS": _servers()})

    assert [server.name for server in resolved.servers] == ["Local Files", "remote"]
    local, remote = resolved.servers
    assert local.normalized_name == "local_files"
    assert local.transport == "stdio"
    assert local.command == "mcp-files"
    assert local.args == ("--safe",)
    assert local.env["TOKEN"] == ENV_SECRET
    assert remote.transport == "streamable-http"
    assert remote.url == "https://mcp.example.test/rpc"
    assert remote.headers["Authorization"].endswith(HEADER_SECRET)
    with pytest.raises(FrozenInstanceError):
        local.command = "changed"
    with pytest.raises(TypeError):
        local.env["TOKEN"] = "changed"


def test_a_server_loads_eager_lazy_or_off_and_lazy_by_default():
    resolved = mcp_config.resolve({"MCP_SERVERS": {
        "fast": {"command": "a", "load": "eager"},
        "plain": {"command": "b"},
        "later": {"url": "http://127.0.0.1:1/mcp", "load": "lazy"},
        "gone": {"command": "c", "load": "off"},
    }})

    assert [(server.name, server.load) for server in resolved.servers] == [
        ("fast", "eager"), ("plain", "lazy"), ("later", "lazy")]


def test_an_old_enabled_field_names_load():
    live = settings.seed_defaults()
    result = setcmd.set_command(live, 'MCP_SERVERS {"x": {"enabled": false, "command": "cmd"}}')

    assert result.error and '"load": "off"' in result.error


def test_jsrc_env_extra_layering_reaches_active_config(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    project = tmp_path / "project"
    project_js = project / ".js"
    project_js.mkdir(parents=True)
    file_servers = {"file": {"command": "from-file"}}
    env_servers = {"env": {"command": "from-env"}}
    extra_servers = {"extra": {"url": "http://localhost:7777/mcp"}}
    (project_js / "jsrc").write_text(
        f"set MCP_SERVERS {json.dumps(file_servers)}\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("JS_MCP_SERVERS", json.dumps(env_servers))

    env_config = from_env(cwd=project, save_session=False,
                          sources=InvocationSources(ignore_global_config=True))
    cli_config = from_env(
        cwd=project,
        save_session=False,
        sources=InvocationSources(extras=(f"MCP_SERVERS={json.dumps(extra_servers)}",),
                                  ignore_global_config=True),
    )

    assert [server.name for server in env_config.mcp.servers] == ["env"]
    assert [server.name for server in cli_config.mcp.servers] == ["extra"]


def test_mcp_server_secret_is_masked_in_mutation_show_and_transcript_lines():
    live = settings.seed_defaults()
    setcmd.set_command(live, "PARANOID_MODE on")
    raw = json.dumps(_servers())

    changed = setcmd.set_command(live, f"MCP_SERVERS {raw}")
    shown = setcmd.show_lines(live, "MCP_SERVERS")
    transcript = "\n".join([*changed.lines, *shown.lines])

    assert changed.lines == [msgs.SETTING_CHANGED.line(colour=False, key="MCP_SERVERS", value="<set>")]
    assert shown.lines[0] == msgs.SETTING_IS.line(colour=False, key="MCP_SERVERS", value="<set>")
    assert ENV_SECRET not in transcript
    assert HEADER_SECRET not in transcript


def test_save_round_trips_actual_secret_server_configuration(tmp_path):
    live = settings.seed_defaults()
    raw = json.dumps(_servers())
    result = setcmd.set_command(live, f"MCP_SERVERS {raw}")
    assert result.error is None
    path = tmp_path / "settings.json"

    settings_save.save_settings(path, path.with_name("jsrc"), live, keys=["MCP_SERVERS"])
    saved = path.read_text(encoding="utf-8")
    reloaded = setting_layers.collect_settings(config_paths=[path], env={})

    assert ENV_SECRET in saved and HEADER_SECRET in saved
    assert reloaded["MCP_SERVERS"] == _servers()


@pytest.mark.parametrize(
    "value",
    [
        {"x": {}},
        {"x": {"command": "cmd", "url": "https://example.test"}},
        {"x": {"command": 3}},
        {"x": {"command": "cmd", "args": "no"}},
        {"x": {"command": "cmd", "env": {"TOKEN": 3}}},
        {"x": {"url": "ftp://example.test"}},
        {"x": {"url": "https://user:pass@example.test"}},
        {"x": {"url": "https://example.test", "headers": {"X": 3}}},
        {"x": {"load": "sometimes", "command": "cmd"}},
        {"x": {"load": True, "command": "cmd"}},
        # `enabled` is `load` now; an old entry says so rather than being read.
        {"x": {"enabled": False, "command": "cmd"}},
        {"A B": {"command": "one"}, "a_b": {"command": "two"}},
    ],
)
def test_server_validation_failures_do_not_mutate(value):
    live = settings.seed_defaults()
    result = setcmd.set_command(live, f"MCP_SERVERS {json.dumps(value)}")

    assert result.changed is False
    assert result.error
    assert live["MCP_SERVERS"] == {}


def test_duplicate_json_server_names_are_rejected():
    live = settings.seed_defaults()
    result = setcmd.set_command(
        live,
        'MCP_SERVERS {"same":{"command":"one"},"same":{"command":"two"}}',
    )
    assert result.changed is False
    assert result.error


@pytest.mark.parametrize("bad", [0, -5, float("nan"), float("inf"), "30", True])
def test_bad_request_timeout_is_a_config_error(bad):
    with pytest.raises(mcp_config.MCPConfigError):
        mcp_config.resolve({"MCP_SERVERS": {}, "MCP_TIMEOUT": bad})


def test_request_timeout_values_that_resolve():
    for raw, want in ((None, None), (30, 30.0), (0.5, 0.5)):
        assert mcp_config.resolve({"MCP_TIMEOUT": raw}).request_timeout_s == want
