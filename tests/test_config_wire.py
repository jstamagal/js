"""A Config crosses to a child process (`js.config_wire`) and comes back
field for field, the fields equality skips included."""

import dataclasses
import json
import os
from pathlib import Path
from types import MappingProxyType

import pytest

from js import config, config_wire, repl_settings_commands
from js.repl_state import ReplState
from js.routing import Ask


def same(left, right, where="cfg"):
    """``left`` equals ``right`` with the same type at every depth: a tuple
    that came back a list, or a Path a str, is a different config."""
    assert type(left) is type(right), f"{where}: {type(left).__name__} != {type(right).__name__}"
    if isinstance(left, (dict, MappingProxyType)):
        assert list(left) == list(right), where
        for key in left:
            same(left[key], right[key], f"{where}[{key!r}]")
    elif isinstance(left, (list, tuple)):
        assert len(left) == len(right), where
        for index, (a, b) in enumerate(zip(left, right)):
            same(a, b, f"{where}[{index}]")
    elif dataclasses.is_dataclass(left):
        for item in dataclasses.fields(left):
            same(getattr(left, item.name), getattr(right, item.name), f"{where}.{item.name}")
    else:
        assert left == right, where


@pytest.fixture
def turn_cfg(monkeypatch, tmp_path):
    """The Config a REPL turn runs on: read from the environment, with a
    `/set` in its live layer and its model routed through a configured
    endpoint that sends its own headers."""
    project = tmp_path / "project"
    project.mkdir()
    (project / ".git").mkdir()
    servers = {"probe": {"command": "probe-server", "args": ["--quiet"], "env": {"PROBE_TOKEN": "t"}}}
    monkeypatch.setenv("JS_MODEL", "offline")
    monkeypatch.setenv("JS_MCP_SERVERS", json.dumps(servers))
    cfg = config.from_env(save_session=False, cwd=project)
    state = ReplState(settings=dict(cfg.settings), asked=(Ask(
        "config", model="routed-model", provider_id="llama.cpp", base_url="http://127.0.0.1:9/v1",
        headers={"X-Route": "wire"}),))
    assert repl_settings_commands.cmd_set("TEMPERATURE 0.25", state, cfg) is None
    return state.config_for_turn(cfg)


def test_a_turn_config_survives_the_wire(turn_cfg):
    assert turn_cfg.session_file == Path(os.devnull)
    assert turn_cfg.layer_set == {"TEMPERATURE": 0.25}
    assert (turn_cfg.model, turn_cfg.provider_headers) == ("routed-model", {"X-Route": "wire"})
    assert turn_cfg.prompt_roots and all(isinstance(root, Path) for root in turn_cfg.prompt_roots)
    assert turn_cfg.mcp.servers[0].env == {"PROBE_TOKEN": "t"}

    sent = json.loads(json.dumps(config_wire.encode(turn_cfg)))
    back = config_wire.decode(sent)

    assert back == turn_cfg
    for item in dataclasses.fields(config.Config):
        same(getattr(back, item.name), getattr(turn_cfg, item.name), item.name)


def test_a_config_without_mcp_servers_comes_back_without(turn_cfg):
    dropped = dataclasses.replace(turn_cfg, mcp=None)

    assert config_wire.decode(json.loads(json.dumps(config_wire.encode(dropped)))).mcp is None


def test_a_dict_that_looks_like_a_tag_stays_a_dict():
    value = {"settings": {"$path": "/not/a/path"}, "steps": [("a", Path("/b")), {1: "one"}]}

    back = config_wire.decode_value(json.loads(json.dumps(config_wire.encode_value(value))))

    same(back, value)


def test_a_value_json_cannot_carry_is_refused_by_where_it_sits(turn_cfg):
    bad = dataclasses.replace(turn_cfg, settings={**turn_cfg.settings, "MODEL_POLICY": {"rule": object()}})

    with pytest.raises(TypeError, match=r"settings\.MODEL_POLICY\.rule: a object"):
        config_wire.encode(bad)
