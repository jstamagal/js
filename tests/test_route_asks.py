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
    commit_cli,
    config,
    dotenv,
    endpoint_uri,
    login_defaults,
    logins,
    memory as M,
    messages as msgs,
    persona,
    repl_agent_commands,
    repl_model_commands,
    repl_settings_commands,
    run_assembly,
    session_catalog,
    settings_watch,
)
from js.config import InvocationSources, OpenChat, config_files, from_env
from js.logins import Login, cache_models, save_login
from js.repl import live_state
from js.repl_commands import run_rc_commands
from js.repl_state import ReplState
from js.routing import Ask, ProviderNotLoggedInError, asks_of, resolve
from js.setting_layers import RouteLayer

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

    def typed(self, *extras):
        """What a run typed in the chat with ``extras`` has for its sources."""
        turn = self.state.config_for_turn(self.cfg)
        chat = OpenChat(asks=asks_of(turn), settings=turn.settings, layer=login_defaults.chat_layer(turn))
        return InvocationSources(extras=extras, chat=chat)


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
        assert before[3] == (ALPHA[1] if "PROVIDER" in held else endpoint_uri.DUMMY_KEY)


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


@pytest.mark.parametrize("line", ["BASE_URL=http://two.test/v1", "PROVIDER=beta", "MODEL=beta/m"])
@pytest.mark.parametrize("held", ["environment", "settings file", "command line", "/set"])
def test_the_key_of_a_chat_does_not_go_to_the_server_a_run_typed_in_it_names(home, monkeypatch, held, line):
    configure(home, MODEL="m", BASE_URL="http://one.test/v1", **({"API_KEY": "the-key"} if held == "settings file" else {}))
    if held == "environment":
        monkeypatch.setenv("JS_API_KEY", "the-key")
    chat = Chat(start(*(["API_KEY=the-key"] if held == "command line" else [])))
    if held == "/set":
        chat.set("API_KEY the-key")
    assert route(from_env(save_session=False, sources=chat.typed()))[2:] == ("http://one.test/v1", "the-key")
    _, _, url, key = route(from_env(save_session=False, sources=chat.typed(line)))
    assert url != "http://one.test/v1"
    assert key != "the-key"


@pytest.mark.parametrize("extras, model", [((), "n"), (("MODEL=n",), None)])
def test_a_model_named_for_a_typed_commit_is_the_chats_providers(home, extras, model):
    configure(home, MODEL="beta/m", MODEL_ROLES={"smol": "alpha/s"})
    chat = Chat(start())
    assert route(from_env(save_session=False, sources=commit_cli._on_commit_role(chat.typed(), None)))[:2] == ("s", "alpha")
    cfg = from_env(save_session=False, sources=commit_cli._on_commit_role(chat.typed(*extras), model))
    assert route(cfg if model is None else config.asked(cfg, Ask("given", model=model)))[:2] == ("n", "beta")


@pytest.mark.parametrize("line, then", [
    ("API_KEY new-key", ("claude-haiku-5-1", "beta", *BETA)),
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


def test_a_typed_key_is_for_the_url_in_use_when_it_was_typed(home):
    configure(home, MODEL="m", PROVIDER="alpha", BASE_URL="http://one.test/v1", API_KEY="one-key")
    lines = ["BASE_URL http://two.test/v1", "API_KEY typed-key"]
    for order, key in (lines, "typed-key"), (lines[::-1], endpoint_uri.DUMMY_KEY):
        chat = Chat(start())
        for line in order:
            chat.set(line)
        assert chat.route[2:] == ("http://two.test/v1", key)
        assert chat.set("BASE_URL http://three.test/v1").route[2:] == ("http://three.test/v1", endpoint_uri.DUMMY_KEY)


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


def test_a_key_on_its_own_goes_to_the_provider_the_model_beside_it_names(home):
    configure(home, MODEL="alpha/m", API_KEY="general-key")
    chat = Chat(start())
    assert chat.route == ("m", "alpha", ALPHA[0], "general-key")
    assert chat.model("beta/n").route == ("n", "beta", *BETA)
    assert chat.set("MODEL alpha/m").route == ("m", "alpha", ALPHA[0], "general-key")


def test_a_reloaded_key_stays_with_the_configured_provider(home):
    configure(home, MODEL="m", PROVIDER="alpha", API_KEY="one")
    chat = Chat(start())
    chat.model("beta/n")
    chat.state.settings["API_KEY"] = "two"
    reload = settings_watch.Reload(settings=dict(chat.state.settings), keys=("API_KEY",), entries={}, error=None,
                                   layers=[RouteLayer("config", {"MODEL": "m", "PROVIDER": "alpha", "API_KEY": "two"})])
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


@pytest.mark.parametrize(("ran_on", "old", "new", "goes_on"), [
    ("chosen", "beta/of-old", "beta/of-new", "of-new"),  # the agent brings its own
    ("chosen", "beta/of-old", None, "chosen"),           # a model picked for the chat stays with it
    ("of-old", "beta/of-old", None, None),               # the one the old agent brought goes with it
    ("claude-opus-5-5", "opus", None, None),             # also by a name that means a newer one now
])
def test_a_chat_another_agent_takes_over_runs_that_agents_model_live_as_reopened(home, ran_on, old, new, goes_on):
    """`/agent NAME` and `--agent NAME --session X` answer alike."""
    cache_models("beta", ["claude-opus-5-5", "claude-opus-5-9"])
    for name, model in (("old", old), ("new", new)):
        (home / "etc" / "agents" / name).mkdir(parents=True)
        (home / "etc" / "agents" / name / "01-prompt.md").write_text(name)
        (home / "etc" / "agents" / name / "agent.yaml").write_text("tools: []\n" + (f"model: {model}\n" if model else ""))
    goes_on = goes_on or start().model
    kept = stamped(start(agent_id="old"), ran_on, "beta")
    session_catalog.record_session_start(kept.session_file, cwd=home, agent="old", model=ran_on, provider="beta")

    reopened = replace(start(agent_id="new"), session_file=kept.session_file)
    settled = run_assembly.settle_for(run_assembly.REPL, reopened, resumed=run_assembly.resume(reopened, None, None))
    assert settled.config.model == goes_on
    if goes_on == start().model:  # a model this run pins was no pin when the old agent ran
        pinned = replace(start("MODEL=alpha/pinned", agent_id="new"), session_file=kept.session_file)
        resumed = run_assembly.resume(pinned, None, None)
        assert run_assembly.settle_for(run_assembly.REPL, pinned, resumed=resumed).config.model == "pinned"

    opened = run_assembly.settle_for(run_assembly.REPL, kept, resumed=run_assembly.resume(kept, None, None))
    chat = Chat(opened.config)
    assert repl_agent_commands._settled_as(chat.state, chat.cfg, "new").config.model == goes_on
    chat.model("alpha/typed")
    assert repl_agent_commands._settled_as(chat.state, chat.cfg, "new").config.model == "typed"


def test_a_stamp_that_cannot_route_leaves_the_configured_model(home):
    configure(home, MODEL="alpha/m")
    kept = stamped(start(), "claude", "anthropic")
    resumed = run_assembly.resume(kept, None, None)
    assert resumed.unreachable == "anthropic/claude"
    assert settled(kept, agent("beta/of-agent"), config_pins=False) == ("m", "alpha", *ALPHA)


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
        return resolve((*start().asks, Ask("title", model="title", strict=True)))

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


def test_a_layer_can_clear_the_url_and_the_key_below(home, tmp_path):
    configure(home, MODEL="alpha/m", BASE_URL="http://box.test/v1", API_KEY="k", PROVIDER="alpha")
    (tmp_path / ".js").mkdir()
    for cleared, there in (({"API_KEY": None}, ("http://box.test/v1", endpoint_uri.DUMMY_KEY)), ({"BASE_URL": None}, ALPHA)):
        (tmp_path / ".js" / "settings.json").write_text(json.dumps(cleared))
        assert route(start())[2:] == there


@pytest.mark.parametrize("model", ["qwen", "alpha/qwen"])
def test_the_env_endpoint_takes_the_general_key_of_the_files(home, monkeypatch, model):
    configure(home, API_KEY="general-key")
    monkeypatch.setenv("JS_BASE_URL", f"http://{model}@box.test/v1")
    cfg = start()
    assert (cfg.model, cfg.provider_base_url, cfg.provider_api_key) == (model, "http://box.test/v1", "general-key")


# -- JS_BASE_URL in the -u form ------------------------------------------------

@pytest.mark.parametrize("held, key", [({"API_KEY": "real-key"}, "real-key"), ({}, "my-default"),
                                       ({"API_KEY": "real-key", "PROVIDER": "alpha"}, "my-default")])
def test_the_env_endpoint_takes_a_key_set_for_nowhere_else(home, monkeypatch, held, key):
    configure(home, ENDPOINT_DEFAULT_KEY="my-default", **held)
    monkeypatch.setenv("JS_BASE_URL", "http://qwen@box.test/v1")
    assert route(start())[2:] == ("http://box.test/v1", key)


# -- the record --------------------------------------------------------------

@pytest.mark.parametrize("line", ["MODEL beta/n", "PROVIDER beta"])
def test_a_typed_switch_is_recorded_before_the_next_turn(home, line):
    configure(home, MODEL="alpha/m")
    cfg = stamped(start(), "m", "alpha")
    Chat(cfg).set(line)
    assert session_catalog.last_stamp(cfg.session_file)["provider"] == "beta"


# -- every way in pairs --------------------------------------------------------

LAYERS = ("home", "project", "jsrc", "preset", ".env", "environment", "flags", "chat")
KINDS = {"MODEL": "{login}/m", "PROVIDER": "{login}", "BASE_URL": "https://url{n}.test/v1", "API_KEY": "given-{n}"}
WAYS = [(layer, kind) for layer in LAYERS for kind in KINDS] + [
    ("flags", "-m"), ("flags", "-u"), ("environment", "-u"), (".env", "-u"), ("chat", "/model")]


def led(home, project, ways):
    """The URL and key of a chat's next turn when ``ways`` set, one by one,
    what they stand for, over a home on alpha."""
    asked = {layer: {} for layer in LAYERS}
    asked["home"]["MODEL"] = "alpha/m"
    for n, (layer, kind) in enumerate(ways):
        word = {"-u": "http://m@url{n}.test/v1", "-m": KINDS["MODEL"], "/model": KINDS["MODEL"]}.get(kind) or KINDS[kind]
        asked[layer]["BASE_URL" if kind == "-u" and layer != "flags" else kind] = word.format(n=n, login=("alpha", "beta")[n])
    (home / "settings.json").write_text(json.dumps(asked["home"]), encoding="utf-8")
    (project / ".js" / "settings.json").write_text(json.dumps(asked["project"]), encoding="utf-8")
    for path, layer in ((project / ".js" / "jsrc", "jsrc"), (home / "jsrc.pre", "preset")):
        path.write_text("".join(f"set {key} {value}\n" for key, value in asked[layer].items()), encoding="utf-8")
    (project / ".env").write_text("".join(f"JS_{key}={value}\n" for key, value in asked[".env"].items()), encoding="utf-8")
    flags, kept = asked["flags"], dict(os.environ)
    model, url = flags.pop("-m", None), flags.pop("-u", None)
    try:
        os.environ.update({f"JS_{key}": value for key, value in asked["environment"].items()})
        dotenv.load(project)
        extras = [f"{key}={value}" for key, value in flags.items()]
        extras = endpoint_uri.parse(url).under(extras) if url else extras
        chat = Chat(run_assembly.route(from_env(save_session=False, sources=InvocationSources(
            extras=tuple(extras), presets=("pre",), explicit_endpoint=bool(url))), model))
        for key, value in asked["chat"].items():
            chat.model(value) if key == "/model" else chat.set(f"{key} {value}")
        return chat.route[2:]
    finally:
        os.environ.clear()
        os.environ.update(kept)


def test_no_pair_of_ways_takes_a_key_to_a_server_it_was_not_given_for(home, tmp_path):
    project = tmp_path / "home" / "project"
    (project / ".js").mkdir(parents=True)
    os.chdir(project)
    alone = {way: led(home, project, [way]) for way in WAYS}
    wrong = []
    for low, high in itertools.product(WAYS, repeat=2):
        if LAYERS.index(low[0]) > LAYERS.index(high[0]) or low == high:
            continue
        url, key = led(home, project, [low, high])
        of_its_own = {ALPHA[1]: ALPHA[0], BETA[1]: BETA[0]}
        if low[0] != high[0] or low[0] == "chat":
            # A key set below, or typed before, is for the server there was then.
            of_its_own["given-0"] = alone[low][0]
        if of_its_own.get(key, url) != url:
            wrong.append((low, high, url, key))
    assert wrong == []
