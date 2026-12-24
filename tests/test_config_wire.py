"""What a run was started with crosses to a child process (`js.config_wire`)
and comes back with its types."""

import json
from dataclasses import asdict
from pathlib import Path

import pytest

from js import cli_options, config, config_wire


def _crossed(value):
    return config_wire.decode_value(json.loads(json.dumps(config_wire.encode_value(value))))


@pytest.mark.parametrize("given", [
    cli_options.RunOptions(no_mcp=True, tools="read,shell", append_system_prompt=("one", "two"), agent="coder"),
    config.InvocationSources(extras=("TEMPERATURE 0.25",), presets=("fast", "cheap"), ignore_local_config=True),
])
def test_what_a_run_was_started_with_survives_the_wire(given):
    # A tuple that came back a list would be a different value.
    assert type(given)(**_crossed(asdict(given))) == given


def test_live_settings_survive_the_wire():
    live = {"JAIL_BIND": ["~/.gitconfig", "~/.cache/uv:rw"], "JAIL_ENV": {"A": "1", "B": None}, "steps": [("a", 1.5), {}]}

    assert _crossed(live) == live


@pytest.mark.parametrize(("value", "message"), [
    ({"MODEL_POLICY": {"rule": object()}}, r"live\.MODEL_POLICY\.rule: a object"),
    ({"roots": [Path("/a")]}, r"live\.roots\[0\]: a PosixPath"),
    ({"$tuple": ["taken for a tuple"]}, r"live: a dict"),
])
def test_a_value_json_cannot_carry_is_refused_by_where_it_sits(value, message):
    with pytest.raises(TypeError, match=message):
        config_wire.encode_value(value, "live")
