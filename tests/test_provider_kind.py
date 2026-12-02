"""A login is another key to a known provider under its own name.

Two opencode-go keys live as `go01` and `go02`. Renaming a login, or adding it
on the provider's own endpoint under another name, must not turn it into an
anonymous OpenAI-compatible box: it still gets the provider's headers and
request behavior, with its own URL and key.
"""

from __future__ import annotations

import asyncio
import json

import ai
import httpx2
import pytest

from js import logins, model_client, providers, routing
from js.logins import Login

_GO = "https://opencode.ai/zen/go/v1"


@pytest.fixture
def store(monkeypatch, tmp_path):
    monkeypatch.setattr(logins, "_CONFIG_DIR_OVERRIDE", tmp_path / "login-store")
    monkeypatch.delenv("OPENCODE_GO_API_KEY", raising=False)
    return tmp_path


def _chat_reply():
    chunk = {"id": "c1", "object": "chat.completion.chunk", "created": 0, "model": "m",
             "choices": [{"index": 0, "delta": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}]}
    return httpx2.Response(200, headers={"content-type": "text/event-stream"},
                           content=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n")


def _sent_headers(monkeypatch, provider: str, base: str, cache_key: str | None) -> httpx2.Headers:
    seen: list[httpx2.Headers] = []

    def respond(request):
        seen.append(request.headers)
        return _chat_reply()

    async def drive():
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as client:
            monkeypatch.setattr(model_client, "_shared_http_client", lambda _sdk: client)
            await model_client.stream_model_async(
                model_id="deepseek-v4.1-flash", provider_id=provider, provider_base_url=base,
                provider_api_key="fixture", messages=[ai.user_message("hi")], tools=None,
                max_output_tokens=None, reasoning_effort=None, on_text=lambda _c: None,
                cache_key=cache_key,
            )

    asyncio.run(drive())
    assert len(seen) == 1
    return seen[0]


def test_a_login_named_otherwise_on_the_opencode_go_endpoint_sends_the_session(monkeypatch, store):
    logins.save_login(Login(provider_id="go02", sdk_provider_id="openai",
                            provider_base_url=_GO, provider_api_key="k2"))

    headers = _sent_headers(monkeypatch, "go02", _GO, "js-agent-s1")

    assert headers["x-opencode-session"] == "js-agent-s1"
    assert headers["user-agent"].startswith("js")


def test_a_renamed_opencode_go_login_off_its_endpoint_still_sends_the_session(monkeypatch, store):
    logins.save_login(Login(provider_id="go01", sdk_provider_id="openai", shape_provider_id="opencode-go",
                            provider_base_url="https://proxy.test/v1", provider_api_key="k1"))

    headers = _sent_headers(monkeypatch, "go01", "https://proxy.test/v1", None)

    assert headers["x-opencode-session"]


def test_the_new_opencode_go_base_url_sends_the_session(monkeypatch, store):
    base = "https://opencode.ai/inference/go/v1"
    logins.save_login(Login(provider_id="go03", sdk_provider_id="openai",
                            provider_base_url=base, provider_api_key="k3"))

    assert _sent_headers(monkeypatch, "go03", base, "s")["x-opencode-session"] == "s"


def test_another_openai_compatible_login_gets_no_opencode_headers(monkeypatch, store):
    logins.save_login(Login(provider_id="box", sdk_provider_id="openai",
                            provider_base_url="https://box.test/v1", provider_api_key="k"))

    headers = _sent_headers(monkeypatch, "box", "https://box.test/v1", "s")

    assert "x-opencode-session" not in headers
    assert not headers["user-agent"].startswith("js")


@pytest.mark.parametrize("login", [
    Login(provider_id="go01", sdk_provider_id="openai", shape_provider_id="opencode-go",
          provider_base_url=_GO, provider_api_key="k1"),
    Login(provider_id="go02", sdk_provider_id="openai", provider_base_url=_GO, provider_api_key="k2"),
])
def test_a_second_key_is_the_provider_under_its_own_name(store, login):
    logins.save_login(login)

    renamed = providers.get_provider(login.provider_id)
    builtin = providers.get_provider("opencode-go")

    assert renamed.id == login.provider_id
    assert renamed.kind_id == "opencode-go"
    assert (renamed.transport, renamed.models_list_validates_auth) == (
        builtin.transport, builtin.models_list_validates_auth)
    # Still a saved login on the wire: its history replays `reasoning_content`.
    assert routing.resolve_wire(login.provider_id, base_url=_GO).reasoning_content


def test_two_keys_never_borrow_each_others_or_the_environments(monkeypatch, store):
    monkeypatch.setenv("OPENCODE_GO_API_KEY", "from-env")
    logins.save_login(Login(provider_id="go01", sdk_provider_id="openai", shape_provider_id="opencode-go",
                            provider_base_url=_GO, provider_api_key="k1"))
    logins.save_login(Login(provider_id="go02", sdk_provider_id="openai",
                            provider_base_url=_GO, provider_api_key="k2"))

    for name, key in (("go01", "k1"), ("go02", "k2")):
        provider = providers.get_provider(name)
        assert providers.provider_api_key(provider, None) == key


def test_an_unknown_endpoint_stays_a_plain_custom_login(store):
    logins.save_login(Login(provider_id="box", sdk_provider_id="openai",
                            provider_base_url="https://box.test/v1", provider_api_key="k"))

    box = providers.get_provider("box")

    assert box.kind is None and box.kind_id == "box"
    assert box.transport == "custom_openai"


def test_a_second_key_looks_up_its_providers_catalog_models(store):
    from js import model_metadata

    logins.save_login(Login(provider_id="go02", sdk_provider_id="openai",
                            provider_base_url=_GO, provider_api_key="k2"))

    assert "opencode-go" in model_metadata._provider_candidates("go02")
