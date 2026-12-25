"""A key reaches the server it was given for and no other: over every way to
name a model, a provider, a URL and a key, and over a redirect."""

from __future__ import annotations

import asyncio
import http.server
import json
import threading

import ai
import httpx2
import pytest

from js import logins, model_client, stream_transport
from js.logins import Login


class Recorder(http.server.ThreadingHTTPServer):
    """A server that writes down what it is asked, and sends each request on
    to ``to`` when that is set."""

    def __init__(self, to=None):
        self.asked, self.to = [], to
        super().__init__(("127.0.0.1", 0), _Handler)
        self.url = f"http://127.0.0.1:{self.server_port}"


class _Handler(http.server.BaseHTTPRequestHandler):
    def _answer(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.server.asked.append((self.path, {name.lower(): value for name, value in self.headers.items()}))
        on = self.server.to is not None and not self.path.startswith("/moved")
        self.send_response(307 if on else 400)
        if on:
            self.send_header("Location", self.server.to + self.path)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"{}")

    do_GET = do_POST = _answer

    def log_message(self, *args):
        pass


@pytest.fixture
def servers():
    made = [Recorder(), Recorder()]
    for server in made:
        threading.Thread(target=server.serve_forever, daemon=True).start()
    yield made
    for server in made:
        server.shutdown()
        server.server_close()


def ask(sdk, shape, url):
    """One model request and one listing with a login of ``shape`` at ``url``."""
    login = Login(provider_id="mine", sdk_provider_id=sdk, shape_provider_id=shape, provider_base_url=url,
                  provider_api_key="the-key", provider_headers={"X-Login": "the-login"})
    logins.save_login(login)
    with pytest.raises(Exception, match="400"):
        model_client.stream_model(
            model_id="m", provider_id="mine", provider_base_url=url, provider_api_key="the-key",
            provider_headers=login.provider_headers, messages=[ai.user_message("hi")], tools=None,
            max_output_tokens=9, reasoning_effort=None, on_text=lambda _: None)
    with pytest.raises(Exception, match="400"):
        logins.test_login_with_metadata(login)


@pytest.mark.parametrize("sdk, shape, path", [
    ("openai", "openai-completions", "chat/completions"), ("openai", "openai-responses", "responses"),
    ("anthropic", "anthropic-custom", "v1/messages"), ("moonshotai", "moonshotai", "chat/completions")])
def test_a_redirect_to_another_server_leaves_the_key_and_the_logins_headers_behind(servers, sdk, shape, path):
    home, other = servers
    home.to = other.url
    ask(sdk, shape, f"{home.url}/api?version=2")
    assert [there.partition("?")[0] for there, _ in home.asked] == [f"/api/{path}", f"/api/{'v1/' * path.startswith('v1')}models"]
    assert [there for there, _ in other.asked] == [there for there, _ in home.asked]
    for there, sent in home.asked:
        assert "version=2" in there.partition("?")[2]
        assert "the-key" in json.dumps(sent) and sent["x-login"] == "the-login"
    for _, sent in other.asked:
        assert "the-key" not in json.dumps(sent) and "the-login" not in json.dumps(sent)

    home.asked.clear()
    home.to = f"{home.url}/moved"
    ask(sdk, shape, f"{home.url}/api")
    assert len(home.asked) == 4
    assert all("the-key" in json.dumps(sent) and sent["x-login"] == "the-login" for _, sent in home.asked)


@pytest.mark.parametrize("home, there, kept", [
    ("http://gw.test/v1", "https://gw.test/v1/models", True),
    ("http://gw.test:8080/v1", "https://gw.test:8080/v1/models", False),
    ("https://gw.test/v1", "http://gw.test/v1/models", False),
])
def test_only_the_https_of_the_same_host_is_the_same_server(home, there, kept):
    request = httpx2.Request("GET", there, headers={"x-api-key": "the-key", "authorization": "Bearer the-key"})
    asyncio.run(stream_transport.stay_home(home, {"X-Login": "the-login"})(request))
    assert {"x-api-key", "authorization", "x-login"} & set(request.headers) == (
        {"x-api-key", "authorization", "x-login"} if kept else set())
