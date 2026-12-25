"""The route of a run is resolved from what each source asks, in order
(`routing.resolve`): what the settings, the agent, a session's stamp, -m, /set
and /model may move, and that a key stays with the endpoint it was set for."""

from __future__ import annotations

import asyncio
import itertools
import json
import os
from dataclasses import replace

import pytest

from js import (
    dotenv,
    endpoint_uri,
    logins,
    memory as M,
    messages as msgs,
    persona,
    repl_agent_commands,
    repl_model_commands,
    repl_settings_commands,
    run_assembly,
    session_catalog,
    setting_layers,
    settings_watch,
)
from js.config import InvocationSources, config_files, from_env
from js.logins import Login, cache_models, save_login
from js.repl import live_state
from js.repl_commands import run_rc_commands
from js.repl_state import ReplState
from js.routing import Ask, ProviderNotLoggedInError, resolve
from js.setting_layers import collect_settings

ALPHA = ("https://alpha.test/v1", "alpha-key")
BETA = ("https://beta.test/v1", "beta-key")


@pytest.fixture(autouse=True)
def home(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.chdir(tmp_path)
    for name in ("JS_MODEL", "JS_PROVIDER", "JS_BASE_URL", "JS_API_KEY", "JS_SESSION", "OPENROUTER_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    for name, (url, key) in {"alpha": ALPHA, "beta": BETA}.items():
        save_login(Login(provider_id=name, sdk_provider_id="openai", provider_base_url=url, provider_api_key=key))
    return tmp_path / "home" / ".js"


def configure(home, **values):
    home.mkdir(parents=True, exist_ok=True)
    (home / "settings.json").write_text(json.dumps(values), encoding="utf-8")


def start(*extras, **kwargs):
    return from_env(save_session=False, sources=InvocationSources(extras=extras), **kwargs)


def route(cfg):
    return cfg.model, cfg.provider_id, cfg.provider_base_url, cfg.provider_api_key


class Chat:
    """A REPL chat on ``cfg`` that takes /set and /model lines."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.state = ReplState(settings=dict(cfg.settings), prompt_spec=None)

    def set(self, line):
        assert repl_settings_commands.cmd_set(line, self.state, self.cfg) is None
        return self

    def model(self, name):
        repl_model_commands.main_model(name, self.state, self.cfg)
        return self

    @property
    def route(self):
        return route(self.state.config_for_turn(self.cfg))


def agent(model):
    return persona.PromptSpec(system="", tool_selectors=(), model=model)


def stamped(cfg, model, provider):
    """What resuming a chat last run on ``model`` gives for a run on ``cfg``."""
    session = cfg.sessions_dir / "kept" / "session.jsonl"
    session.parent.mkdir(parents=True, exist_ok=True)
    M.persist_messages(session, [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "yo"}],
                       stamp=M.stamp_for(model, provider, None))
    return replace(cfg, session_file=session)


@pytest.mark.parametrize("name", ["opus", "family", "short"])
def test_a_chat_stays_on_the_model_its_name_meant_until_it_is_asked_for_again(home, name):
    roles = {"family": "claude-opus >= 5", "short": "opus"}
    configure(home, MODEL=name, MODEL_ROLES={**roles, "default": "alpha/m"})
    cache_models("alpha", ["claude-opus-5-6"])
    cache_models("beta", ["m"])
    chat = Chat(start())
    asked = Chat(start("MODEL=default")).model(name)
    assert chat.route == asked.route == ("claude-opus-5-6", "alpha", *ALPHA)

    cache_models("alpha", ["claude-opus-5-7", "claude-opus-5-6"])
    cache_models("beta", ["claude-opus-5-8"])
    asked.set("MODEL_ROLES " + json.dumps({**roles, "default": "beta/m"}))

    assert chat.route == asked.route == ("claude-opus-5-6", "alpha", *ALPHA)
    assert chat.model(name).route == ("claude-opus-5-7", "alpha", *ALPHA)
    assert asked.set(f"MODEL {name}").route == ("claude-opus-5-7", "alpha", *ALPHA)
    assert Chat(start()).route[0] == "claude-opus-5-8"


@pytest.mark.parametrize("held, lines, there", [
    ({}, ["API_KEY given", 'MODEL_ROLES {"default": "beta/m"}'], (BETA[0], "given")),
    ({"PROVIDER": "alpha"}, ["API_KEY given", 'MODEL_ROLES {"default": "beta/m"}'], BETA)])
def test_a_role_that_changes_takes_the_chat_along_but_no_key_of_a_set_provider(home, held, lines, there):
    configure(home, MODEL="default", MODEL_ROLES={"default": "alpha/m"}, **held)
    chat = Chat(start())
    for line in lines:
        chat.set(line)
    assert chat.route[2:] == there


# -- /set and /set - ----------------------------------------------------------

@pytest.mark.parametrize("line", ["API_KEY typed-key", "BASE_URL https://typed.test/v1", "PROVIDER beta", "MODEL beta/n"])
def test_unset_gives_back_the_route_there_was(home, line):
    configure(home, MODEL="alpha/m")
    chat = Chat(start())
    before = chat.route
    assert chat.set(line).route != before
    assert chat.set("-" + line.split()[0]).route == before == ("m", "alpha", *ALPHA)


def test_unset_provider_takes_its_url_and_key_with_it(home):
    configure(home, MODEL="alpha/m")
    chat = Chat(start())
    chat.set("PROVIDER openai").set("BASE_URL https://proxy.test/v1").set("API_KEY proxy-key")
    assert chat.route == ("m", "openai", "https://proxy.test/v1", "proxy-key")
    assert chat.set("-PROVIDER").route == ("m", "alpha", *ALPHA)
    assert (chat.state.settings["BASE_URL"], chat.state.settings["API_KEY"]) == (None, None)


def test_set_the_provider_in_use_keeps_the_endpoint_of_the_run():
    chat = Chat(start("MODEL=qwen", "PROVIDER=openai-completions", "BASE_URL=http://box.test/v1", "API_KEY=k"))
    assert chat.set("PROVIDER openai-completions").route == ("qwen", "openai-completions", "http://box.test/v1", "k")
    assert chat.set("BASE_URL http://box.test/v1").route == ("qwen", "openai-completions", "http://box.test/v1", "k")


def test_an_empty_value_takes_the_loaded_one_out_until_unset(home):
    configure(home, MODEL="m", PROVIDER="alpha", API_KEY="file-key")
    chat = Chat(start())
    assert chat.set('API_KEY ""').route == ("m", "alpha", *ALPHA)
    assert chat.set("-API_KEY").route == ("m", "alpha", ALPHA[0], "file-key")


# -- a key stays with its endpoint --------------------------------------------

@pytest.mark.parametrize("held", [{"PROVIDER": "alpha"}, {"BASE_URL": "https://proxy.test/v1"}])
def test_a_key_typed_for_an_endpoint_does_not_follow_a_switch(home, held):
    configure(home, MODEL="m", **{"PROVIDER": "alpha", **held})
    for line in ("/model", "MODEL beta/n", "PROVIDER beta"):
        chat = Chat(start())
        before = chat.route
        assert chat.set("API_KEY typed-key").route[3] == "typed-key"
        chat.model("beta/n") if line == "/model" else chat.set(line)
        assert chat.route[1:] == ("beta", *BETA)
        assert chat.state.settings["API_KEY"] is None
        assert before[3] == ALPHA[1]


def test_a_key_typed_on_its_own_follows_a_model_but_not_a_provider(home):
    configure(home, MODEL="alpha/m")
    chat = Chat(start()).set("API_KEY typed-key")
    assert chat.model("beta/n").route == ("n", "beta", BETA[0], "typed-key")
    assert chat.set("PROVIDER alpha").route[1:] == ("alpha", *ALPHA)


@pytest.mark.parametrize("held", [{"PROVIDER": "alpha"}, {"BASE_URL": "http://one.test/v1"}])
def test_a_key_typed_after_m_left_a_configured_endpoint_stays_with_its_provider(home, held):
    configure(home, MODEL="m", **held)
    chat = Chat(run_assembly.route(start(), "beta/n")).set("API_KEY typed-key")
    assert chat.route == ("n", "beta", BETA[0], "typed-key")
    beside = run_assembly.route(chat.state.config_for_turn(chat.cfg), "alpha/m")
    assert route(beside) == ("m", "alpha", *ALPHA)
    assert chat.model("alpha/m").route == ("m", "alpha", *ALPHA)


def test_a_key_set_with_a_url_does_not_follow_another_url(home):
    configure(home, MODEL="m", PROVIDER="openai-completions", BASE_URL="http://one.test/v1", API_KEY="one-key")
    chat = Chat(start())
    assert chat.set("BASE_URL http://two.test/v1").route[2] == "http://two.test/v1"
    assert chat.route[3] != "one-key"


@pytest.mark.parametrize("held", [{"PROVIDER": "openai-completions"}, {"PROVIDER": "alpha"}])
def test_no_other_key_takes_the_place_of_one_that_stayed_behind(home, tmp_path, monkeypatch, held):
    """Not the login's, and not the OPENAI_API_KEY of the shell."""
    monkeypatch.setenv("OPENAI_API_KEY", "shell-key")
    configure(home, MODEL="m", BASE_URL="http://one.test/v1", API_KEY="one-key", ENDPOINT_DEFAULT_KEY="stand-in", **held)
    assert Chat(start()).set("BASE_URL http://two.test/v1").route[2:] == ("http://two.test/v1", "stand-in")
    assert route(start("BASE_URL=http://two.test/v1"))[2:] == ("http://two.test/v1", "stand-in")
    monkeypatch.setenv("JS_BASE_URL", "http://two.test/v1")
    assert route(start())[2:] == ("http://two.test/v1", "stand-in")
    monkeypatch.delenv("JS_BASE_URL")
    (tmp_path / ".js").mkdir()
    (tmp_path / ".js" / "jsrc").write_text("set BASE_URL http://two.test/v1\n", encoding="utf-8")
    assert route(start())[2:] == ("http://two.test/v1", "stand-in")


@pytest.mark.parametrize("line, then", [
    ("API_KEY new-key", ("claude-haiku-5-1", "beta", BETA[0], "new-key")),
    ("MODEL alpha/other", ("other", "alpha", *ALPHA)),
])
def test_only_another_model_takes_the_place_of_a_name_whose_list_is_being_read(home, monkeypatch, line, then):
    configure(home, MODEL="alpha/m")
    chat = Chat(start())

    async def lists(login):
        return (["claude-haiku-5-1"] if login.provider_id == "beta" else ["m"]), {}

    monkeypatch.setattr(logins, "fetch_models_with_metadata", lists)
    waiting = repl_model_commands.main_model("haiku", chat.state, chat.cfg)
    chat.set(line)
    said = asyncio.run(waiting)
    assert chat.route == then
    assert bool(said) == line.startswith("MODEL")


def test_a_typed_key_and_a_typed_url_go_together_in_either_order(home):
    configure(home, MODEL="m", PROVIDER="alpha", BASE_URL="http://one.test/v1", API_KEY="one-key")
    lines = ["API_KEY typed-key", "BASE_URL http://two.test/v1"]
    for order in (lines, lines[::-1]):
        chat = Chat(start())
        for line in order:
            chat.set(line)
        assert chat.route[2:] == ("http://two.test/v1", "typed-key")
        assert chat.set("BASE_URL http://three.test/v1").route[2] == "http://three.test/v1"
        assert chat.route[3] not in ("typed-key", "one-key", ALPHA[1])


@pytest.mark.parametrize("change", [{"PROVIDER": "beta"}, {"BASE_URL": "https://two.test/v1"}])
def test_a_layer_that_names_another_endpoint_leaves_the_key_below(home, tmp_path, change):
    configure(home, MODEL="m", PROVIDER="alpha", BASE_URL="https://one.test/v1", API_KEY="one-key")
    project = tmp_path / ".js"
    project.mkdir()
    (project / "settings.json").write_text(json.dumps(change), encoding="utf-8")
    by_file = start()
    (project / "settings.json").unlink()
    by_flag = start(*(f"{key}={value}" for key, value in change.items()))
    assert "one-key" not in (by_file.provider_api_key, by_flag.provider_api_key)
    assert route(by_file) == route(by_flag)
    if "PROVIDER" in change:
        assert route(by_file) == ("m", "beta", *BETA)


@pytest.mark.parametrize("project", ["jsrc", "settings.json"])
def test_a_repl_starts_on_the_same_endpoint_and_key_as_a_prompt_run(home, tmp_path, project):
    """It runs the config files a second time, and the key of the home's URL
    must not follow the project's URL then either."""
    configure(home, MODEL="m", BASE_URL="http://home.test/v1", API_KEY="home-key")
    (tmp_path / ".js").mkdir()
    (tmp_path / ".js" / project).write_text(
        "set BASE_URL http://project.test/v1\n" if project == "jsrc" else '{"BASE_URL": "http://project.test/v1"}', encoding="utf-8")
    cfg = start()
    state = live_state(cfg, agent(""), messages=[])
    assert run_rc_commands(state, cfg, config_files(tmp_path, InvocationSources())) == []
    assert route(state.config_for_turn(cfg)) == route(cfg) == ("m", None, "http://project.test/v1", "sk-dummy-key")
    assert state.settings["API_KEY"] == "sk-dummy-key"


def test_a_key_on_its_own_goes_to_the_provider_the_model_names(home):
    configure(home, MODEL="alpha/m", API_KEY="general-key")
    chat = Chat(start())
    assert chat.route == ("m", "alpha", ALPHA[0], "general-key")
    assert chat.model("beta/n").route == ("n", "beta", BETA[0], "general-key")
    assert chat.set("MODEL alpha/m").route == ("m", "alpha", ALPHA[0], "general-key")


def test_a_reloaded_key_stays_with_the_configured_provider(home):
    configure(home, MODEL="m", PROVIDER="alpha", API_KEY="one")
    chat = Chat(start())
    chat.model("beta/n")
    chat.state.settings["API_KEY"] = "two"
    reload = settings_watch.Reload(settings=dict(chat.state.settings), keys=("API_KEY",), entries={}, error=None,
                                   asks=[Ask("config", model="m", provider_id="alpha", api_key="two")])
    repl_settings_commands.apply_reload(reload, chat.state, chat.cfg)
    assert chat.route == ("n", "beta", *BETA)
    assert chat.model("alpha/m").route[1:] == ("alpha", ALPHA[0], "two")


# -- who wins ----------------------------------------------------------------

def settled(cfg, spec, model=None, config_pins=True):
    return route(run_assembly.start_route(cfg, spec, run_assembly.resume(cfg, model, None), config_pins=config_pins))


def test_the_flag_beats_the_stamp_and_the_stamp_beats_the_agent(home):
    configure(home, MODEL="alpha/m")
    cfg = start()
    assert settled(cfg, agent("beta/of-agent"), config_pins=False)[0] == "of-agent"
    kept = stamped(cfg, "of-stamp", "beta")
    assert settled(kept, agent("alpha/of-agent"), config_pins=False) == ("of-stamp", "beta", *BETA)
    assert settled(kept, agent("alpha/of-agent"), "alpha/of-flag", False) == ("of-flag", "alpha", *ALPHA)


@pytest.mark.parametrize(("said", "goes_on", "effort"), [(True, "chosen", "low"), (False, "of-new", "high")])
def test_a_chat_another_agent_takes_over_stays_on_its_model_live_as_reopened(home, said, goes_on, effort):
    """`/agent NAME` and `--agent NAME --session X` answer alike: only a chat
    with nothing in it takes NAME's own model and effort."""
    for name in ("old", "new"):
        (home / "etc" / "agents" / name).mkdir(parents=True)
        (home / "etc" / "agents" / name / "01-prompt.md").write_text(name)
        (home / "etc" / "agents" / name / "agent.yaml").write_text(
            f"tools: []\nmodel: beta/of-{name}\nreasoning: high\n")
    file = home / "kept" / "session.jsonl"
    session_catalog.record_session_start(file, cwd=home, agent="old", model="of-old", provider="beta")
    messages = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "yo"}] if said else []
    if said:
        M.persist_messages(file, messages, stamp=M.stamp_for("chosen", "beta", "low"))

    def opened(name, model=None):
        cfg = replace(start(agent_id=name), session_file=file)
        return run_assembly.settle_for(run_assembly.PROMPT, cfg, resumed=run_assembly.resume(cfg, model, None))

    reopened = opened("new").config
    assert (reopened.model, reopened.reasoning_effort) == (goes_on, effort)
    assert opened("new", "alpha/named").config.model == "named"

    old = opened("old")
    chat = Chat(old.config)
    chat.state.messages, chat.state.live_resume = messages, old.resume.layer
    live = repl_agent_commands._settled_as(chat.state, chat.cfg, "new")
    assert (live.config.model, live.resume.layer.get("EFFORT", "high")) == (goes_on, effort)
    chat.model("alpha/typed")
    assert repl_agent_commands._settled_as(chat.state, chat.cfg, "new").config.model == "typed"


def test_a_stamp_that_cannot_route_leaves_the_configured_model(home):
    configure(home, MODEL="alpha/m")
    kept = stamped(start(), "claude", "anthropic")
    resumed = run_assembly.resume(kept, None, None)
    assert resumed.unreachable == "anthropic/claude"
    assert settled(kept, agent("beta/of-agent"), config_pins=False) == ("m", "alpha", *ALPHA)


def test_a_general_key_still_goes_where_a_resumed_chats_subagent_does(home):
    configure(home, MODEL="alpha/m", API_KEY="general-key")
    cfg = stamped(start(), "x", "beta")
    cfg = run_assembly.start_route(cfg, agent(""), run_assembly.resume(cfg, None, None), config_pins=True)
    assert route(cfg) == ("x", "beta", *BETA)
    assert route(run_assembly.route(cfg, "openrouter/y"))[1::2] == ("openrouter", "general-key")


def test_a_resumed_model_id_is_the_endpoints_own(home):
    configure(home, MODEL="alpha/m")
    kept = stamped(start(), "beta/nested", "alpha")
    assert settled(kept, agent("")) == ("beta/nested", "alpha", *ALPHA)


@pytest.mark.parametrize("env", [{"JS_MODEL": "alpha/env"}, {"JS_BASE_URL": "http://env@box.test/v1"}])
def test_a_model_from_the_environment_beats_the_agent(monkeypatch, env):
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    assert settled(start(), agent("beta/of-agent"), config_pins=False)[0] == "env"


def test_an_empty_js_model_names_no_model(monkeypatch):
    monkeypatch.setenv("JS_MODEL", "")
    assert settled(start(), agent("beta/of-agent"))[0] == "of-agent"


# -- prefixes ----------------------------------------------------------------

def test_a_gateway_id_goes_whole_to_the_pinned_provider(home):
    configure(home, MODEL="anthropic/claude", PROVIDER="alpha")
    cfg = start()
    assert route(cfg) == ("anthropic/claude", "alpha", *ALPHA)
    assert route(run_assembly.route(cfg, "openai/gpt")) == ("openai/gpt", "alpha", *ALPHA)


def test_a_gateway_id_goes_whole_to_the_provider_m_named_when_one_is_pinned(home, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "router-key")
    configure(home, MODEL="m", PROVIDER="alpha")
    cfg = run_assembly.route(start(), "beta/n")
    assert route(run_assembly.route(cfg, "openrouter/x")) == ("openrouter/x", "beta", *BETA)
    assert Chat(cfg).model("openrouter/x").route == ("openrouter/x", "beta", *BETA)


def test_a_logged_in_prefix_beats_the_pinned_provider(home):
    configure(home, MODEL="beta/n", PROVIDER="alpha")
    assert route(start()) == ("n", "beta", *BETA)


@pytest.mark.parametrize("env", [{}, {"ANTHROPIC_API_KEY": "vendor-key"}])
def test_a_prefix_with_no_login_is_refused_by_name(home, monkeypatch, env):
    configure(home, MODEL="alpha/m")
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    with pytest.raises(ProviderNotLoggedInError, match="anthropic"):
        run_assembly.route(start(), "anthropic/claude")


def test_openrouters_own_key_routes_its_prefix_unless_a_provider_is_pinned():
    env = {"OPENROUTER_API_KEY": "or-key"}
    asked = Ask("flag", model="openrouter/a/b")
    assert (resolve([asked], env).provider_id, resolve([asked], env).api_key) == ("openrouter", "or-key")
    assert resolve([Ask("config", provider_id="alpha"), asked], env).provider_id == "alpha"


@pytest.mark.parametrize("held", [{"PROVIDER": "alpha"}, {"API_KEY": "general-key"}])
def test_a_role_needs_its_own_providers_login(home, held):
    """A title is not asked of the chat's endpoint under another vendor's
    model id, nor is the chat's key sent to that vendor."""
    configure(home, MODEL="alpha/m", MODEL_ROLES={"title": "anthropic/small"}, **held)
    def target():
        return resolve((*start().asks, Ask("title", model="title", strict=True, beside=True)))

    assert target().pick.passed == (("anthropic/small", msgs.ROLE_ENTRY_NO_LOGIN),)
    configure(home, MODEL="alpha/m", MODEL_ROLES={"title": "beta/small"}, **held)
    target = target()
    assert (target.model, target.provider_id, target.base_url, target.api_key) == ("small", "beta", *BETA)


@pytest.mark.parametrize("layer", ["file", "env", "flag"])
def test_a_layer_that_repeats_the_url_keeps_it_for_its_own_provider(home, tmp_path, monkeypatch, layer):
    """The same URL under another wire: the URL is this layer's own, and so is
    a key that happens to equal the one below."""
    configure(home, MODEL="m", PROVIDER="llama.cpp", BASE_URL="http://box.test/v1", API_KEY="k")
    named = {"PROVIDER": "openai-completions", "BASE_URL": "http://box.test/v1", "API_KEY": "k"}
    if layer == "file":
        project = tmp_path / "work" / ".js"
        project.mkdir(parents=True)
        (project / "settings.json").write_text(json.dumps(named))
        monkeypatch.chdir(tmp_path / "work")
    elif layer == "env":
        for key, value in named.items():
            monkeypatch.setenv(f"JS_{key}", value)
    cfg = start(*(f"{key}={value}" for key, value in named.items() if layer == "flag"))
    assert (cfg.provider_id, cfg.provider_base_url, cfg.provider_api_key) == tuple(named.values())


def test_a_layer_can_clear_the_url_and_the_key_below(tmp_path):
    low, high = tmp_path / "low.json", tmp_path / "high.json"
    low.write_text(json.dumps({"BASE_URL": "http://box.test/v1", "API_KEY": "k", "EFFORT": "high"}))
    for cleared, kept in (({"API_KEY": None}, {"BASE_URL": "http://box.test/v1"}), ({"BASE_URL": None}, {})):
        high.write_text(json.dumps(cleared))
        found = collect_settings([low, high], env={})
        assert {key: found[key] for key in ("BASE_URL", "API_KEY") if key in found} == kept


def test_a_run_goes_where_a_layer_that_clears_the_url_or_the_key_leads(home, tmp_path):
    configure(home, MODEL="alpha/m", BASE_URL="http://box.test/v1", API_KEY="k", PROVIDER="alpha")
    (tmp_path / ".js").mkdir()
    for cleared, there in (({"API_KEY": None}, ("http://box.test/v1", ALPHA[1])), ({"BASE_URL": None}, ALPHA)):
        (tmp_path / ".js" / "settings.json").write_text(json.dumps(cleared))
        assert route(start())[2:] == there


@pytest.mark.parametrize("model", ["qwen", "alpha/qwen"])
def test_the_env_endpoint_takes_the_general_key_of_the_files(home, monkeypatch, model):
    configure(home, API_KEY="general-key")
    monkeypatch.setenv("JS_BASE_URL", f"http://{model}@box.test/v1")
    cfg = start()
    assert (cfg.model, cfg.provider_base_url, cfg.provider_api_key) == (model, "http://box.test/v1", "general-key")


# -- JS_BASE_URL in the -u form ------------------------------------------------

def test_the_env_endpoint_takes_the_users_key(monkeypatch):
    env = {"JS_BASE_URL": "http://qwen@box.test/v1"}
    held = {"API_KEY": "real-key", "ENDPOINT_DEFAULT_KEY": "my-default"}
    assert setting_layers.apply_env_overrides(dict(held), env)["API_KEY"] == "real-key"
    assert setting_layers.apply_env_overrides({**held, "API_KEY": None}, env)["API_KEY"] == "my-default"
    # A key set with a provider or a URL is that endpoint's.
    assert setting_layers.apply_env_overrides({**held, "PROVIDER": "alpha"}, env)["API_KEY"] == "my-default"


@pytest.mark.parametrize("held, key", [({"API_KEY": "real-key"}, "real-key"), ({}, "my-default"),
                                       ({"API_KEY": "real-key", "PROVIDER": "alpha"}, "my-default")])
def test_the_env_endpoint_takes_a_key_set_for_nowhere_else(home, monkeypatch, held, key):
    configure(home, ENDPOINT_DEFAULT_KEY="my-default", **held)
    monkeypatch.setenv("JS_BASE_URL", "http://alpha/qwen@box.test/v1")
    cfg = start()
    assert (cfg.model, cfg.provider_base_url, cfg.provider_api_key) == ("alpha/qwen", "http://box.test/v1", key)


# -- the record --------------------------------------------------------------

@pytest.mark.parametrize("line", ["MODEL beta/n", "PROVIDER beta"])
def test_a_typed_switch_is_recorded_before_the_next_turn(home, line):
    configure(home, MODEL="alpha/m")
    cfg = stamped(start(), "m", "alpha")
    Chat(cfg).set(line)
    assert session_catalog.last_stamp(cfg.session_file)["provider"] == "beta"


# -- every way in pairs --------------------------------------------------------

LAYERS = ("home", "project", "jsrc", "preset", ".env", "environment", "flags", "chat")
KINDS = {"MODEL": "{login}/m", "PROVIDER": "{login}", "BASE_URL": "https://url{n}.test/v1", "API_KEY": "given-{n}",
         "MODEL_ROLES": '{{"default": "{login}/m"}}'}
WAYS = [(layer, kind) for layer in LAYERS for kind in KINDS] + [
    ("flags", "-m"), ("flags", "-u"), ("environment", "-u"), (".env", "-u"), ("chat", "/model")]

SERVERS = {"PROVIDER", "BASE_URL", "-u"}


def led(home, project, ways, *, empty=False):
    """The URL and key of a chat's next turn when each of ``ways`` sets what
    it stands for, over a home on alpha, or an ``empty`` one."""
    asked = {layer: {} for layer in LAYERS}
    if any(kind == "MODEL_ROLES" for _n, _layer, kind in ways):
        asked["home"] = {"MODEL": "default", "MODEL_ROLES": '{"default": "alpha/m"}'}
    elif not empty:
        asked["home"]["MODEL"] = "alpha/m"
    for n, layer, kind in ways:
        word = {"-u": "http://m@url{n}.test/v1", "-m": KINDS["MODEL"], "/model": KINDS["MODEL"]}.get(kind) or KINDS[kind]
        asked[layer]["BASE_URL" if kind == "-u" and layer != "flags" else kind] = word.format(n=n, login=("alpha", "beta")[n])
    for path, layer in ((home, "home"), (project / ".js", "project")):
        values = {key: json.loads(value) if key == "MODEL_ROLES" else value for key, value in asked[layer].items()}
        (path / "settings.json").write_text(json.dumps(values), encoding="utf-8")
    for path, layer in ((project / ".js" / "jsrc", "jsrc"), (home / "jsrc.pre", "preset")):
        path.write_text("".join(f"set {key} {value}\n" for key, value in asked[layer].items()), encoding="utf-8")
    (project / ".env").write_text("".join(f"JS_{key}={value}\n" for key, value in asked[".env"].items()), encoding="utf-8")
    flags, kept = asked["flags"], dict(os.environ)
    model, url = flags.pop("-m", None), flags.pop("-u", None)
    try:
        os.environ.update({f"JS_{key}": value for key, value in asked["environment"].items()})
        dotenv.load(project)
        extras = [f"{key}={value}" for key, value in flags.items()]
        extras = endpoint_uri.as_extras(url, os.environ, extras) if url else extras
        chat = Chat(run_assembly.route(from_env(save_session=False, sources=InvocationSources(
            extras=tuple(extras), presets=("pre",), explicit_endpoint=bool(url))), model))
        for key, value in asked["chat"].items():
            chat.model(value) if key == "/model" else chat.set(f"{key} {value}")
        return chat.route[2:]
    finally:
        os.environ.clear()
        os.environ.update(kept)


def test_a_key_goes_with_any_model_until_a_server_is_set_and_then_to_that_one_only(home, tmp_path):
    project = tmp_path / "home" / "project"
    (project / ".js").mkdir(parents=True)
    os.chdir(project)
    alone = {way: led(home, project, [(0, *way)]) for way in WAYS}
    wrong = []
    for low, high in itertools.product(WAYS, repeat=2):
        if LAYERS.index(low[0]) > LAYERS.index(high[0]) or low == high:
            continue
        url, key = led(home, project, [(0, *low), (1, *high)])
        if not {low[1], high[1]} & SERVERS:
            if low[1] == "API_KEY" != high[1] and key != "given-0":
                wrong.append((low, high, url, key))
            continue
        of_its_own = {ALPHA[1]: ALPHA[0], BETA[1]: BETA[0]}
        if low[0] == high[0] and {low[1], high[1]} == {"PROVIDER", "BASE_URL"}:  # that login through that URL
            of_its_own = {ALPHA[1]: url, BETA[1]: url}
        if low[0] != high[0] or low[0] == "chat":
            # A key set below, or typed before, is for the server there was then.
            of_its_own["given-0"] = alone[low][0]
        elif named := {"PROVIDER": BETA[0], "BASE_URL": "https://url1.test/v1"}.get(high[1]):
            of_its_own["given-0"] = named
        if low[1] == "API_KEY" and (high == ("chat", "BASE_URL") or high[1] == "-u"):
            if key != "given-0":
                wrong.append((low, high, url, key))
            of_its_own["given-0"] = url
        if of_its_own.get(key, url) != url:
            wrong.append((low, high, url, key))
    assert wrong == []


def test_a_key_set_where_a_server_is_set_is_for_that_server_whatever_the_other_layers_name(home, tmp_path):
    project = tmp_path / "home" / "project"
    (project / ".js").mkdir(parents=True)
    os.chdir(project)
    names = [(layer, kind) for layer in LAYERS for kind in ("MODEL", "PROVIDER", "BASE_URL")] + [("flags", "-m")]
    there = {"PROVIDER": BETA[0], "BASE_URL": "https://url1.test/v1"}
    wrong = []
    for low, high in itertools.product(names, repeat=2):
        if LAYERS.index(low[0]) >= LAYERS.index(high[0]):
            continue
        url, (key, beside) = there.get(high[1], BETA[0]), ((n, layer, "API_KEY") for n, (layer, _) in enumerate((low, high)))
        below, above = (0, *low), (1, *high)
        general = low[1] in ("MODEL", "-m") and high == ("chat", "BASE_URL")  # which goes along to the first URL typed
        if {low[1], high[1]} & SERVERS and not general and led(home, project, [below, key, above])[1] == "given-0":
            wrong.append((low, high, "the key of the layer below"))
        of_below = low[1] in SERVERS and high[1] not in SERVERS and high[0] != "chat"
        if led(home, project, [below, key, above, beside]) != (BETA if of_below else (url, "given-1")):
            wrong.append((low, high, "not its own key"))
        if high[1] != "PROVIDER" and led(home, project, [key, above, beside], empty=True) != (url, "given-1"):
            wrong.append((low, high, "a key that waited"))
    assert wrong == []


def test_a_provider_the_settings_do_not_lead_to_does_not_move_an_open_chat(home, tmp_path):
    (tmp_path / ".js").mkdir()
    (tmp_path / ".js" / "settings.json").write_text(json.dumps({"MODEL": "alpha/m", "API_KEY": "alphas"}))
    configure(home)
    chat = Chat(start())
    watch = settings_watch.SettingsWatch(config_files(tmp_path, InvocationSources()))
    configure(home, PROVIDER="beta")
    repl_settings_commands.apply_reload(watch.check(), chat.state, chat.cfg)
    assert chat.route == route(start()) == ("m", "alpha", *ALPHA)


@pytest.mark.parametrize("held", ["environment", "settings file", "command line"])
def test_a_key_set_with_no_server_goes_along_to_the_first_url_typed(home, monkeypatch, held):
    configure(home, MODEL="alpha/m", **({"API_KEY": "the-key"} if held == "settings file" else {}))
    if held == "environment":
        monkeypatch.setenv("JS_API_KEY", "the-key")
    chat = Chat(start(*(["API_KEY=the-key"] if held == "command line" else [])))
    assert chat.set("BASE_URL http://one.test/v1").route[2:] == ("http://one.test/v1", "the-key")
    assert chat.set("BASE_URL http://two.test/v1").route[3] != "the-key"


def test_an_address_set_with_no_key_anywhere_gets_none(home, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "shell-key")
    configure(home, MODEL="m", BASE_URL="http://one.test/v1")
    assert route(start())[2:] == ("http://one.test/v1", None)


@pytest.mark.parametrize("url, sent", [
    ("http://127.0.0.1:81/v1/", True), ("http://127.0.0.1:81", True), ("http://localhost:81/v1", True),
    ("http://127.0.0.1:82/v1", False), ("https://127.0.0.1:81/v1", False), ("http://127.0.0.1:81@box.test/v1", False),
    ("http://box.test:81\\@127.0.0.1:81/v1", False), ("http://127.0.0.1.box.test:81/v1", False)])
def test_a_logins_key_goes_to_its_server_however_the_address_is_written(home, url, sent):
    save_login(Login(provider_id="gamma", sdk_provider_id="openai", provider_base_url="http://127.0.0.1:81/v1",
                     provider_api_key="gamma-key", provider_headers={"x-login": "gamma"}))
    configure(home, MODEL="m", PROVIDER="gamma")
    cfg = start(f"BASE_URL={url}")
    assert (cfg.provider_api_key == "gamma-key", bool(cfg.provider_headers)) == (sent, sent)


@pytest.mark.parametrize("shell, said, handed", [
    ({}, ["PROVIDER=alpha"], True), ({}, ["MODEL=alpha/m"], True), ({}, [], True),
    ({"JS_MODEL": "alpha/n"}, ["MODEL=alpha/m"], True), ({"JS_MODEL": "beta/m"}, ["MODEL=alpha/m"], True),
    ({"JS_BASE_URL": "http://m@box.test/v1"}, [], True), ({"JS_BASE_URL": "http://m@box.test/v1"}, ["PROVIDER=alpha"], False),
    ({"JS_PROVIDER": "beta"}, ["PROVIDER=alpha"], False),
    ({"JS_BASE_URL": BETA[0]}, [f"BASE_URL={ALPHA[0]}"], False)])
def test_a_js_started_from_js_has_the_key_of_the_dotenv_with_its_server_only(home, tmp_path, monkeypatch, shell, said, handed):
    configure(home, MODEL="alpha/m")
    (tmp_path / ".env").write_text("".join(f"JS_{line}\n" for line in (*said, "API_KEY=given")), encoding="utf-8")
    for name, value in shell.items():
        monkeypatch.setenv(name, value)
    dotenv.load(tmp_path)
    here = route(start())[2:]
    assert here[1] == "given" if handed else "given" not in here
    (tmp_path / ".env").unlink()
    dotenv.load(tmp_path)
    assert route(start())[2:] == here
    monkeypatch.setenv("JS_API_KEY", "given")
    assert route(start())[3] == "given"


def test_a_key_typed_beside_u_goes_to_that_address_and_no_other(home, monkeypatch):
    configure(home, MODEL="alpha/m", API_KEY="alphas")

    def on(url):
        return Chat(from_env(save_session=False, sources=InvocationSources(
            extras=endpoint_uri.as_extras(url, os.environ), explicit_endpoint=True)))

    assert on("http://m@box.test/v1").route[2:] == ("http://box.test/v1", "alphas")
    configure(home, MODEL="m", PROVIDER="alpha", API_KEY="alphas")
    assert on("http://m@box.test/v1").route[2:] == ("http://box.test/v1", endpoint_uri.DUMMY_KEY)
    monkeypatch.setenv("JS_API_KEY", "typed")
    chat = on("http://m@box.test/v1")
    assert chat.route[2:] == ("http://box.test/v1", "typed")
    assert chat.model("alpha/m").route[2:] == (ALPHA[0], "alphas")
    monkeypatch.setenv("JS_BASE_URL", "http://other.test/v1")
    assert on("http://m@box.test/v1").route[2:] == ("http://box.test/v1", "typed")
    monkeypatch.setenv("JS_MODE", "repl")  # started by js, with the key and address of its .env
    assert on("http://m@box.test/v1").route[2:] == ("http://box.test/v1", endpoint_uri.DUMMY_KEY)


