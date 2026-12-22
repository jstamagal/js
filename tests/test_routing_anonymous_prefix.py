"""A routed saved-login prefix owns its endpoint and credential tuple."""

from dataclasses import replace

import pytest
from repl_driver import turn_stub
from turn_driver import config, js

from js import cli, routing, run_assembly
from js.config import InvocationSources, from_env
from js.logins import Login, save_login

LOGIN = Login(provider_id="openai", sdk_provider_id="openai",
              provider_base_url="https://api.openai.com/v1", provider_api_key="saved-key",
              provider_headers={"Saved-Header": "saved-value"})
OLD = ("http://127.0.0.1:8080/v1", "anonymous-key", {"Old-Header": "old-value"})


def lookup(provider):
    return LOGIN if provider == "openai" else None


@pytest.mark.parametrize("configured", [None, "anthropic", "openai"])
@pytest.mark.parametrize("use_saved_login", [False, True])
@pytest.mark.parametrize("prefix_overrides", [False, True])
def test_registered_prefix_keeps_complete_authority_tuple(configured, use_saved_login, prefix_overrides):
    route = routing.resolve_model_route(
        "openai/gpt-5", configured_provider_id=configured,
        configured_base_url=OLD[0], configured_api_key=OLD[1], configured_headers=OLD[2],
        env={}, login_lookup=lookup, use_saved_login=use_saved_login,
        prefix_overrides_provider=prefix_overrides,
    )
    assert route.model == "gpt-5"
    assert route.provider_id == "openai"
    expected = OLD if configured == "openai" else (
        LOGIN.provider_base_url, LOGIN.provider_api_key, LOGIN.provider_headers)
    assert (route.base_url, route.api_key, route.headers) == expected


@pytest.mark.parametrize("configured", [None, "openai"])
def test_unrecognized_slashy_gateway_model_does_not_change_authority(configured):
    route = routing.resolve_model_route(
        "unregistered-organization/weights", configured_provider_id=configured,
        configured_base_url=OLD[0], configured_api_key=OLD[1], configured_headers=OLD[2],
        env={}, login_lookup=lookup, explicit_model=True, prefix_overrides_provider=True,
    )
    assert route.model == "unregistered-organization/weights"
    assert route.provider_id == configured
    assert (route.base_url, route.api_key, route.headers) == OLD


def test_a_run_routed_by_prefix_off_an_anonymous_endpoint_carries_the_login(monkeypatch, tmp_path):
    monkeypatch.setattr(routing, "_saved_login", lookup)
    anonymous = replace(config(tmp_path), provider_id=None, provider_base_url=OLD[0],
                        provider_api_key=OLD[1], provider_headers=OLD[2])
    routed = run_assembly.route(anonymous, "openai/gpt-5")
    assert (routed.provider_id, routed.model, routed.provider_base_url, routed.provider_api_key,
            routed.provider_headers) == ("openai", "gpt-5", LOGIN.provider_base_url,
                                         LOGIN.provider_api_key, LOGIN.provider_headers)


def test_prefix_policy_that_keeps_gateway_also_keeps_gateway_tuple():
    route = routing.resolve_model_route(
        "openai/gpt-5", configured_provider_id="anthropic",
        configured_base_url=OLD[0], configured_api_key=OLD[1], configured_headers=OLD[2],
        env={}, login_lookup=lookup, prefix_allowed=lambda *args: False,
    )
    assert route.model == "openai/gpt-5"
    assert route.provider_id == "anthropic"
    assert (route.base_url, route.api_key, route.headers) == OLD


@pytest.mark.parametrize("login_lookup", [lookup, lambda _: None])
def test_key_only_configuration_routes_the_named_provider(login_lookup):
    route = routing.resolve_model_route(
        "openai/gpt-5", unscoped_api_key="per-run-key",
        explicit_model=True, prefix_overrides_provider=True, env={}, login_lookup=login_lookup,
    )
    assert (route.provider_id, route.model, route.api_key) == ("openai", "gpt-5", "per-run-key")


def test_switching_away_from_a_provider_drops_its_key_even_without_a_base_url():
    route = routing.resolve_model_route(
        "openai/gpt-5", configured_provider_id="anthropic", configured_api_key="old-key",
        explicit_model=True, prefix_overrides_provider=True, env={}, login_lookup=lookup,
    )
    assert route.api_key == LOGIN.provider_api_key



def test_invocation_api_key_overrides_saved_key(monkeypatch, tmp_path):
    monkeypatch.setattr(routing, "_saved_login", lookup)
    monkeypatch.setenv("JS_MODEL", "openai/gpt-5")
    monkeypatch.setenv("JS_API_KEY", "per-run-key")

    cfg = from_env(save_session=False, cwd=tmp_path)

    assert (cfg.provider_id, cfg.model, cfg.provider_api_key) == ("openai", "gpt-5", "per-run-key")


def test_implicit_model_does_not_claim_an_unbound_key():
    route = routing.resolve_model_route(
        "openai/gpt-5", unscoped_api_key="unbound-key", env={}, login_lookup=lookup,
    )
    assert route.api_key == LOGIN.provider_api_key

@pytest.mark.parametrize("model_source", ["env", "extra", "flag"])
@pytest.mark.parametrize("key_source", ["jsrc", "env", "extra"])
@pytest.mark.parametrize("endpoint", ["unpinned", "anonymous", "pinned"])
def test_startup_key_scope(monkeypatch, tmp_path, model_source, key_source, endpoint):
    save_login(LOGIN)
    save_login(Login(provider_id="anthropic", sdk_provider_id="anthropic",
                     provider_base_url="https://anthropic.test", provider_api_key="saved-anthropic"))
    jsrc = tmp_path / ".js" / "jsrc"
    jsrc.parent.mkdir(exist_ok=True)
    settings = ["set MODEL anthropic/claude-default", "set API_KEY generic-jsrc-key"]
    if endpoint == "pinned":
        settings.append("set PROVIDER anthropic")
    if endpoint != "unpinned":
        settings.append("set BASE_URL https://previous.test/v1")
    jsrc.write_text("\n".join(settings) + "\n")

    extras = []
    if key_source != "jsrc":
        monkeypatch.setenv("JS_API_KEY", "environment-key")
    if key_source == "extra":
        extras.append("API_KEY=extra-key")

    target = "openai/gpt-5"
    if model_source == "env":
        monkeypatch.setenv("JS_MODEL", target)
    if model_source == "extra":
        extras.append(f"MODEL={target}")

    cfg = from_env(save_session=False, cwd=tmp_path, sources=InvocationSources(extras=tuple(extras)))
    if model_source == "flag":
        cfg = run_assembly.route(cfg, target)

    expected = {"jsrc": "generic-jsrc-key", "env": "environment-key", "extra": "extra-key"}
    assert (cfg.provider_id, cfg.model, cfg.provider_base_url) == (
        "openai", "gpt-5", LOGIN.provider_base_url)
    assert cfg.provider_api_key == (expected[key_source] if endpoint == "unpinned" else "saved-key")

@pytest.mark.parametrize("base_url", ["https://proxy-a.test/v1", "https://proxy-b.test/v1"])
def test_explicit_proxy_uses_generic_key_for_model_changes(monkeypatch, tmp_path, base_url):
    monkeypatch.setenv("JS_PROVIDER", "omp")
    monkeypatch.setenv("JS_BASE_URL", base_url)
    monkeypatch.setenv("JS_API_KEY", "example-only")
    monkeypatch.setenv("JS_MODEL", "model-one")

    cfg = from_env(save_session=False, cwd=tmp_path)
    changed = run_assembly.route(cfg, "model-two")

    assert (cfg.model, changed.model) == ("model-one", "model-two")
    for selection in (cfg, changed):
        assert (selection.provider_id, selection.provider_base_url, selection.provider_api_key) == (
            "omp", base_url, "example-only")


@pytest.mark.parametrize("saved_target", [False, True])
def test_cli_model_flag_preserves_the_generic_key_at_the_turn_boundary(monkeypatch, tmp_path, saved_target):
    monkeypatch.chdir(tmp_path)
    if saved_target:
        save_login(LOGIN)
    save_login(Login(provider_id="anthropic", sdk_provider_id="anthropic",
                     provider_base_url="https://anthropic.test", provider_api_key="saved-anthropic"))
    monkeypatch.setenv("JS_MODEL", "anthropic/claude-default")
    monkeypatch.setenv("JS_API_KEY", "per-run-key")
    sent = []

    def capture_turn(cfg, system, messages, telemetry, **kwargs):
        sent.append((kwargs["provider_id_override"], kwargs["provider_api_key_override"]))
        messages.append({"role": "assistant", "content": "ok"})

    monkeypatch.setattr(cli.runtime, "run_turn_async", turn_stub(capture_turn))
    assert js(monkeypatch, "-m", "openai/gpt-5", "-p", "hi", "--no-save") == 0
    assert sent == [("openai", "per-run-key")]

def test_provider_environment_key_does_not_follow_model_switch(monkeypatch, tmp_path):
    save_login(LOGIN)
    monkeypatch.setenv("JS_MODEL", "openrouter/test-model")
    monkeypatch.setenv("OPENROUTER_API_KEY", "openrouter-only")

    cfg = from_env(save_session=False, cwd=tmp_path)
    switched = run_assembly.route(cfg, "openai/gpt-5")

    assert (cfg.provider_id, cfg.provider_api_key) == ("openrouter", "openrouter-only")
    assert (switched.provider_id, switched.provider_api_key) == ("openai", LOGIN.provider_api_key)


@pytest.mark.parametrize("generic", [False, True])
def test_agent_model_switch_uses_only_a_generic_override(monkeypatch, tmp_path, generic):
    from js import persona

    save_login(LOGIN)
    save_login(Login(provider_id="anthropic", sdk_provider_id="anthropic",
                     provider_base_url="https://anthropic.test", provider_api_key="saved-anthropic"))
    if generic:
        monkeypatch.setenv("JS_API_KEY", "generic-key")
    (tmp_path / ".js" / "jsrc").write_text("set MODEL anthropic/claude-default\n")
    cfg = from_env(save_session=False, cwd=tmp_path)

    manifest = tmp_path / "agent.yaml"
    manifest.write_text("model: openai/gpt-5\ntools: []\n")
    spec = persona.load_agent_manifest(manifest)
    selected = persona.apply_agent_model(cfg, spec, None, config_pins=False)

    assert (selected.provider_id, selected.model, selected.provider_api_key) == (
        "openai", "gpt-5", "generic-key" if generic else "saved-key")


@pytest.mark.parametrize("generic", [False, True])
def test_repl_model_switch_uses_only_a_generic_override(monkeypatch, tmp_path, generic):
    from js import persona, repl, repl_model_commands

    save_login(LOGIN)
    save_login(Login(provider_id="anthropic", sdk_provider_id="anthropic",
                     provider_base_url="https://anthropic.test", provider_api_key="saved-anthropic"))
    if generic:
        monkeypatch.setenv("JS_API_KEY", "generic-key")
    monkeypatch.setenv("JS_MODEL", "anthropic/claude-default")
    cfg = from_env(save_session=False, cwd=tmp_path)
    state = repl.live_state(cfg, persona.PromptSpec(system="", tool_selectors=()), messages=[])

    repl_model_commands.COMMANDS["model"].run("openai/gpt-5", state, cfg)

    selected = state.config_for_turn(cfg)
    assert (selected.provider_id, selected.model, selected.provider_api_key) == (
        "openai", "gpt-5", "generic-key" if generic else "saved-key")


def test_repl_prefixed_model_change_keeps_configured_proxy_credentials(monkeypatch, tmp_path):
    from js import persona, repl, repl_model_commands

    save_login(Login(provider_id="cliproxyapi", sdk_provider_id="openai",
                     provider_base_url="https://saved-proxy.test/v1", provider_api_key="saved-proxy-key"))
    monkeypatch.setenv("JS_PROVIDER", "cliproxyapi")
    monkeypatch.setenv("JS_BASE_URL", "https://chosen-proxy.test/v1")
    monkeypatch.setenv("JS_API_KEY", "generic-key")
    monkeypatch.setenv("JS_MODEL", "model-one")
    cfg = from_env(save_session=False, cwd=tmp_path)
    state = repl.live_state(cfg, persona.PromptSpec(system="", tool_selectors=()), messages=[])

    repl_model_commands.COMMANDS["model"].run("cliproxyapi/model-two", state, cfg)

    selected = state.config_for_turn(cfg)
    assert (selected.provider_id, selected.model, selected.provider_base_url, selected.provider_api_key) == (
        "cliproxyapi", "model-two", "https://chosen-proxy.test/v1", "generic-key")


@pytest.mark.parametrize("live_endpoint", [False, True])
def test_set_key_after_route_selection(monkeypatch, tmp_path, live_endpoint):
    from js import persona, repl, repl_model_commands, repl_settings_commands

    save_login(LOGIN)
    save_login(Login(provider_id="anthropic", sdk_provider_id="anthropic",
                     provider_base_url="https://anthropic.test", provider_api_key="saved-anthropic"))
    monkeypatch.setenv("JS_MODEL", "anthropic/claude-default")
    cfg = from_env(save_session=False, cwd=tmp_path)
    state = repl.live_state(cfg, persona.PromptSpec(system="", tool_selectors=()), messages=[])
    if live_endpoint:
        repl_settings_commands.COMMANDS["set"].run("BASE_URL https://proxy.test", state, cfg)
    repl_settings_commands.COMMANDS["set"].run("API_KEY synthetic-client-key", state, cfg)
    assert state.config_for_turn(cfg).provider_api_key == "synthetic-client-key"
    repl_model_commands.COMMANDS["model"].run("openai/gpt-5", state, cfg)
    assert state.config_for_turn(cfg).provider_api_key == ("saved-key" if live_endpoint else "synthetic-client-key")


@pytest.mark.parametrize("switch_provider", [False, True])
def test_model_picker_preserves_credential_scope(monkeypatch, tmp_path, switch_provider):
    from js import persona, repl, repl_model_commands

    save_login(LOGIN)
    monkeypatch.setenv("JS_MODEL", "anthropic/claude-default")
    monkeypatch.setenv("JS_API_KEY", "synthetic-shared")
    cfg = from_env(save_session=False, cwd=tmp_path)
    state = repl.live_state(cfg, persona.PromptSpec(system="", tool_selectors=()), messages=[])
    selected = {"provider_id": "openai" if switch_provider else state.provider_id,
                "provider_base_url": LOGIN.provider_base_url if switch_provider else state.provider_base_url,
                "provider_api_key": LOGIN.provider_api_key if switch_provider else state.provider_api_key,
                "model": "pick"}
    monkeypatch.setattr(repl_model_commands.picker, "pick_model", lambda **kwargs: selected)
    repl_model_commands.COMMANDS["model"].run("", state, cfg)
    repl_model_commands.COMMANDS["model"].run("next", state, cfg)
    assert state.config_for_turn(cfg).provider_api_key == selected["provider_api_key"]
    assert state.has_unscoped_api_key is (not switch_provider)
