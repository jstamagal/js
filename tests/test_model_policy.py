"""MODEL_POLICY: per-model tool bans and the jail's root view, matched as a
part of the model id. Stock: no rules, and every model's -C jail shows the
`system` view; EXAMPLE is a policy the operator could set."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from turn_driver import config, run

from js import jail, model_policy, setting_values, settings, turn_settings
from js.toolkit import ToolContext
from js.toolkit.policy import ToolsConfig
from js.toolkit.registry import build_default_registry

QWEN = "Qwen/Qwen3.6-35B-A3B"
STOCK = settings.default_value("MODEL_POLICY")
EXAMPLE = model_policy.parse({"qwen": {"ban": ["generate"], "jail_root": "system"}})


def test_the_stock_policy_gates_no_model_and_every_jail_shows_the_system_view():
    assert STOCK == {}
    for model in (QWEN, "claude-opus-5-5", "gpt-6.2-sol"):
        assert model_policy.rules(model, STOCK) == model_policy.Rules()
        assert jail.root_view(ToolContext(model=model)) == "system"


def test_a_policy_bans_generate_and_picks_the_system_view_for_qwen_only():
    for model in (QWEN, "qwen3-coder", "vllm/QWEN-4", "myqwenfinetune"):
        rules = model_policy.rules(model, EXAMPLE)
        assert rules.bans == {"generate"}
        assert rules.jail_root == "system"
    for model in ("claude-opus-5-5", "gpt-6.2-sol", ""):
        assert model_policy.rules(model, EXAMPLE) == model_policy.Rules()


def test_every_matching_key_applies_and_the_first_jail_root_wins():
    policy = {"qwen": {"ban": ["generate"]}, "coder": {"ban": ["Fetch"], "jail_root": "full"},
              "qwen3": {"jail_root": "system"}}

    rules = model_policy.rules("qwen3-coder", policy)

    assert rules.bans == {"generate", "fetch"}
    assert rules.jail_root == "full"


@pytest.mark.parametrize(("setting", "model", "view"), [
    ("auto", QWEN, "system"),
    ("auto", "claude-opus-5-5", "full"),
    ("full", QWEN, "full"),
    ("system", "claude-opus-5-5", "system"),
])
def test_an_explicit_jail_root_beats_the_model_default(setting, model, view):
    assert jail.root_view(ToolContext(model=model, jail_root=setting, model_policy=EXAMPLE)) == view


def test_auto_follows_the_model():
    assert ToolContext().jail_root == "system"
    assert jail.root_view(ToolContext(model=QWEN, jail_root="auto", model_policy=EXAMPLE)) == "system"
    assert jail.root_view(ToolContext(model="gpt-6.2-sol", jail_root="auto", model_policy=EXAMPLE)) == "full"


def test_a_subagent_on_another_model_gets_that_model_s_view():
    parent = ToolContext(model="claude-opus-5-5", jail_root="auto", model_policy=EXAMPLE)
    child = ToolContext(model=parent.model, **turn_settings.inherit(parent))
    assert jail.root_view(child) == "full"
    child.model = QWEN  # its own turn sets the model it runs
    assert jail.root_view(child) == "system"


@pytest.mark.parametrize(("key", "raw"), [
    ("MODEL_POLICY", '{"qwen": {"jail_root": "everything"}}'),
    ("MODEL_POLICY", '{"qwen": {"ban": "generate"}}'),
    ("MODEL_POLICY", '{"qwen": {"tools": []}}'),
    ("MODEL_POLICY", '["qwen"]'),
    ("JAIL_ROOT", "everything"),
    ("JAIL_SYSTEM_DIRS", '["usr"]'),
    ("JAIL_SYSTEM_DIRS", '["/var/lib"]'),
])
def test_bad_values_are_refused(key, raw):
    _value, error = setting_values.coerce_value(settings.SPEC_BY_KEY[key], raw)
    assert error


def _surface(entries):
    return build_default_registry().select(entries, config=ToolsConfig(), warn=False)


def test_a_qwen_turn_is_not_offered_generate_and_a_call_is_refused(tmp_path, monkeypatch):
    turn = run(tmp_path, monkeypatch, _surface(["generate:eager", "shell:eager"]),
               [[("c1", "generate", json.dumps({"prompt": "a cat"}))]], cfg=config(tmp_path, model=QWEN, model_policy=EXAMPLE))

    assert "generate" not in turn.offered[0]
    assert "shell" in turn.offered[0]
    result = turn.results()["c1"]
    assert result.startswith("ERROR") and "MODEL_POLICY" in result


def test_other_models_are_offered_generate(tmp_path, monkeypatch):
    turn = run(tmp_path, monkeypatch, _surface(["generate:eager", "shell:eager"]), [],
               cfg=config(tmp_path, model="claude-opus-5-5", model_policy=EXAMPLE))

    assert "generate" in turn.offered[0]


def test_a_qwen_turn_cannot_load_generate_through_tool_discovery(tmp_path, monkeypatch):
    load = ("c1", "tool_discovery", json.dumps({"load": "native:generate"}))
    search = ("c2", "tool_discovery", json.dumps({"query": "generate image video speech"}))
    turn = run(tmp_path, monkeypatch, _surface(["generate:lazy", "fetch:lazy", "shell:eager"]),
               [[load, search]], cfg=config(tmp_path, model=QWEN, model_policy=EXAMPLE))

    assert turn.results()["c1"].startswith("ERROR")
    assert "native:generate" not in turn.results()["c2"]
    assert all("generate" not in offered for offered in turn.offered)


@pytest.mark.parametrize("command", [
    "js generate --t2i -p 'a cat' -o cat.png",
    "cd /tmp && JS_HOME=/x ~/.local/bin/js --home /x generate --t2i -p cat",
    "true; js generate --tts -p hi",
])
def test_a_qwen_shell_call_running_js_generate_is_refused_before_it_runs(tmp_path, monkeypatch, command):
    marker = tmp_path / "ran"
    turn = run(tmp_path, monkeypatch, _surface(["shell:eager"]),
               [[("c1", "shell", json.dumps({"command": f"touch {marker}; {command}"}))]],
               cfg=config(tmp_path, model=QWEN, model_policy=EXAMPLE))

    assert turn.results()["c1"].startswith("ERROR") and "js generate" in turn.results()["c1"]
    assert not Path(marker).exists()


@pytest.mark.parametrize("command", ["echo js generate", "rg 'js generate' .", "js -p hi"])
def test_text_that_only_mentions_js_generate_is_not_refused(command):
    assert model_policy.command_refusal("shell", {"command": command}, frozenset({"generate"}), QWEN) is None
