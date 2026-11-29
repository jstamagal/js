"""A routed saved-login prefix owns its endpoint and credential tuple."""

from dataclasses import replace

import pytest
from turn_driver import config

from js import routing, run_assembly
from js.config import from_env
from js.logins import Login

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
        "openai/gpt-5", configured_api_key="per-run-key",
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
        "openai/gpt-5", configured_api_key="unbound-key", env={}, login_lookup=lookup,
    )
    assert route.api_key == LOGIN.provider_api_key
