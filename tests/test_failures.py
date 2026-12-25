"""What js does when a model request fails (`js.failures`): one table of what
servers send, each case sent over HTTP by a scripted one."""

from __future__ import annotations

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import ai
import pytest

from js import entry, logins, model_client, model_roles, provider_errors, retry
from js.failures import RETRY, STOP, SWITCH


def _error(message: str, **fields) -> dict:
    return {"error": {"message": message, **fields}}


# Each case: the status, the body (a string goes out as it is), what js does,
# and what it does when the model is a subscription's behind a proxy, if that
# differs. The bodies are from Hermes Agent's tests, the providers' public
# documentation and the source of CLIProxyAPI.
CASES: dict[str, tuple] = {
    # Out of money, whatever the status.
    "anthropic-credit": (400, {"type": "error", **_error(
        "Your credit balance is too low to access the Anthropic API. Please go to Plans & Billing to upgrade or "
        "purchase credits.", type="invalid_request_error")}, SWITCH),
    "openai-quota": (429, _error(
        "You exceeded your current quota, please check your plan and billing details.",
        type="insufficient_quota", code="insufficient_quota"), SWITCH),
    "openrouter-credits": (402, _error(
        "This request requires more credits, or fewer max_tokens. You requested up to 64000 tokens, but can only "
        "afford 1234.", code=402), SWITCH),
    "openrouter-budget": (403, _error("Budget limit exceeded (monthly limit)", code=403), SWITCH),
    # A limit that lasts for hours or days.
    "chatgpt-usage-limit": (429, _error("The usage limit has been reached", type="usage_limit_reached",
                                      plan_type="pro", resets_in_seconds=7200), SWITCH),
    "groq-day": (429, _error(
        "Rate limit reached for model `llama-3.3-70b-versatile` on tokens per day (TPD): Limit 100000, Used 99000, "
        "Requested 1500. Please try again in 7m12s.", type="tokens", code="rate_limit_exceeded"), SWITCH),
    "google-day": (429, [_error(
        "You exceeded your current quota, please check your plan and billing details. Please retry in 3.5s.",
        code=429, status="RESOURCE_EXHAUSTED", details=[{
            "@type": "type.googleapis.com/google.rpc.QuotaFailure",
            "violations": [{"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier"}]}])], SWITCH),
    # A limit that is over in a moment. On a subscription it is a warning.
    "stream-usage-limit": (200, _error("Usage limit reached, try again in 5 minutes"), RETRY, SWITCH),
    "openai-rate": (429, _error(
        "Rate limit reached for gpt-4o on requests per min (RPM): Limit 3, Used 3, Requested 1. Please try again in "
        "20s.", type="requests", code="rate_limit_exceeded"), RETRY, SWITCH),
    "anthropic-rate": (429, {"type": "error", **_error(
        "This request would exceed your account's rate limit. Please try again later.",
        type="rate_limit_error")}, RETRY, SWITCH),
    "google-minute": (429, [_error(
        "You exceeded your current quota, please check your plan and billing details. Quota exceeded for metric: "
        "generate_content_free_tier_requests, limit: 10. Please retry in 3.5s.",
        code=429, status="RESOURCE_EXHAUSTED")], RETRY, SWITCH),
    "openrouter-upstream": (429, _error("Provider returned error", code=429, metadata={
        "raw": "qwen/qwen3-coder is temporarily rate-limited upstream. Please retry shortly.",
        "provider_name": "Chutes"}), RETRY, SWITCH),
    "bare-429": (429, "", RETRY, SWITCH),
    # What CLIProxyAPI answers itself while its logins wait, at a status its owner can set.
    "cpa-cooldown": (429, _error("All credentials for model m are cooling down via provider claude",
                                 code="model_cooldown", reset_seconds=2), RETRY, SWITCH),
    "cpa-cooldown-529": (529, _error("All credentials for model m are cooling down via provider claude",
                                     code="model_cooldown", reset_seconds=2), RETRY, SWITCH),
    "cpa-no-login-limited": (503, _error(
        "auth_unavailable: no auth available (providers=codex, model=m; last upstream error: 429 too many requests)",
        type="server_error", code="internal_server_error"), RETRY, SWITCH),
    "cpa-no-login": (503, _error("auth_unavailable: no auth available (providers=codex, model=m)",
                                 type="server_error", code="internal_server_error"), RETRY),
    # No request of this size ever fits.
    "openai-too-large": (429, _error(
        "Request too large for gpt-4o on tokens per min (TPM): Limit 30000, Requested 40000. The input or output "
        "tokens must be reduced in order to run successfully.", type="tokens", code="rate_limit_exceeded"), SWITCH),
    "window-limit": (400, _error("context window limit exceeded", type="invalid_request_error"), SWITCH),
    # Busy or broken for a moment.
    "anthropic-overloaded": (529, {"type": "error", **_error("Overloaded", type="overloaded_error")}, RETRY),
    "zai-overloaded": (429, _error("The service may be temporarily overloaded, please try again later", code="1305"),
                       RETRY, SWITCH),
    "try-later": (503, _error("Service temporarily unavailable. Please try again in a few moments.",
                              type="server_error"), RETRY),
    "chatgpt-capacity": (400, _error("Selected model is at capacity. Please try a different model."), RETRY),
    "openai-hiccup": (500, _error(
        "An error occurred while processing your request. You can retry your request, or contact us through our help "
        "center.", type="server_error", code="server_error"), RETRY),
    "relayed-reset": (500, _error("read tcp 10.0.0.2:51234->1.2.3.4:443: read: connection reset by peer",
                                  type="server_error"), RETRY),
    "gateway-page": (502, "<html><head><title>502 Bad Gateway</title></head><body>nginx</body></html>", RETRY),
    "stream-overloaded": (200, _error("Overloaded", type="overloaded_error"), RETRY),
    "stream-timeout": (200, _error("m", type="timeout_error"), RETRY),
    "stream-rate-type": (200, _error("m", type="rate_limit_error"), RETRY, SWITCH),
    "stream-rate-code": (200, _error("m", code="rate_limit_exceeded"), RETRY, SWITCH),
    "stream-broken": (200, _error("m", code="server_error"), SWITCH),
    # The connection closed cleanly half way: no error of the server's, and no finish reason.
    "stream-cut": (200, {"choices": [{"index": 0, "delta": {"role": "assistant", "content": "half a"}}]}, RETRY),
    "stream-credit": (200, _error("Your credit balance is too low", type="invalid_request_error"), SWITCH),
    # No second try helps; another model can.
    "openai-broken": (500, _error("The server had an error", type="server_error", code="server_error"), SWITCH),
    "cpa-no-model": (502, _error("unknown provider for model m", type="server_error"), SWITCH),
    "no-model": (404, _error("The model `m` does not exist", code="model_not_found"), SWITCH),
    "bad-key": (401, _error("Incorrect API key provided", code="invalid_api_key"), SWITCH),
    "bad-parameter": (400, _error("Unsupported parameter: 'max_tokens'", code="unsupported_parameter"), SWITCH),
    "content-filter": (400, _error("The response was filtered", code="content_filter"), SWITCH),
    # With no words the status decides.
    **{f"bare-{status}": (status, "", RETRY) for status in (503, 504)},
    **{f"bare-{status}": (status, "", SWITCH) for status in (408, 409, 422)},
    # What js sent is broken for every model.
    "bad-call": (400, _error("invalid tool call arguments", type="invalid_request_error"), STOP),
}


class _Server(ThreadingHTTPServer):
    """Answers a request for the model named like a case with that case, for
    `ok` with a reply and for `hangup` with nothing. ``asked`` is what came in."""

    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.asked: list[str] = []
        self.url = f"http://127.0.0.1:{self.server_port}/v1"


class _Handler(BaseHTTPRequestHandler):
    server: _Server

    def log_message(self, *_args) -> None:
        pass

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        model = body["model"].rpartition("/")[2].removeprefix("claude-")
        self.server.asked.append(body["model"])
        if model == "hangup":
            self.close_connection = True
            return
        if self.path.endswith("/images/generations") and model == "ok":
            return self._send(200, json.dumps({"data": [{"b64_json": PNG}]}))
        if model == "ok":
            return self._stream({"choices": [{"index": 0, "delta": {"role": "assistant", "content": "fine"}}]},
                                {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
                                {"choices": [], "usage": {"prompt_tokens": 9, "completion_tokens": 5, "total_tokens": 14}})
        status, sent, *_ = CASES[model]
        if status == 200:
            return self._stream(sent)
        self._send(status, sent if isinstance(sent, str) else json.dumps(sent))

    def _stream(self, *events: dict) -> None:
        self._send(200, "".join(f"data: {json.dumps(event)}\n\n" for event in events) + "data: [DONE]\n\n",
                   "text/event-stream")

    def _send(self, status: int, text: str, kind: str = "application/json") -> None:
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(text.encode())))
        self.end_headers()
        self.wfile.write(text.encode())


PNG = ("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")


@pytest.fixture
def server():
    server = _Server()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()


async def _ask(server, model: str) -> BaseException:
    """The error a request for ``model`` ends in, on a login not limited before."""
    model_roles.limited.clear()
    with pytest.raises(Exception) as caught:
        await model_client.stream_model_async(
            model_id=model, provider_id="cliproxyapi", provider_base_url=server.url, provider_api_key="k",
            messages=[ai.user_message("hi")], tools=None, max_output_tokens=None, reasoning_effort=None,
            on_text=lambda _text: None, stream_limits=retry.StreamLimits())
    return provider_errors.judged(caught.value)


def test_what_the_server_says_decides(server):
    """Direct, and for a Claude model behind a proxy, which runs on a login."""
    async def every():
        return {name: [(await _ask(server, model)).verdict.answer for model in (name, f"claude-{name}")]
                for name in [*CASES, "hangup"]}

    wanted = {name: [answer, *(behind or [answer])] for name, (_status, _body, answer, *behind) in CASES.items()}
    assert asyncio.run(every()) == {**wanted, "hangup": [RETRY, RETRY]}


def test_a_limited_login_is_asked_by_no_other_role(server):
    limited = asyncio.run(_ask(server, "claude-anthropic-rate"))
    with pytest.raises(type(limited)):
        model_client.stream_model(
            model_id="claude-ok", provider_id="cliproxyapi", provider_base_url=server.url, provider_api_key="k",
            messages=[ai.user_message("hi")], tools=None, max_output_tokens=None, reasoning_effort=None,
            on_text=lambda _text: None)
    assert server.asked == ["claude-anthropic-rate"]


def test_a_reply_waits_for_a_stream_handlers_command(server):
    """Which takes longer than the provider may stay silent."""
    drawn = []

    async def handler(text: str) -> None:
        await asyncio.sleep(0.4)
        drawn.append(text)

    result = asyncio.run(model_client.stream_model_async(
        model_id="ok", provider_id="cliproxyapi", provider_base_url=server.url, provider_api_key="k",
        messages=[ai.user_message("hi")], tools=None, max_output_tokens=None, reasoning_effort=None,
        on_text=handler, stream_limits=retry.StreamLimits(idle=0.2)))
    assert (result.text, drawn) == ("fine", ["fine"])


@pytest.fixture
def roles(server, monkeypatch, no_main_model):
    """Sets a role's models, on the logins `box`, `spare` and the proxy `gate`."""
    from js import settings

    for name in ("box", "spare", "gate"):
        logins.save_login(logins.Login(name, sdk_provider_id="cliproxyapi" if name == "gate" else "openai-completions",
                                       provider_base_url=server.url, provider_api_key="k"))
    monkeypatch.setenv("JS_RETRY_BACKOFF_START", "0")

    def set_role(role: str, main: str, *fallback: str) -> None:
        had = settings.package_settings()["MODEL_ROLES"]
        monkeypatch.setitem(settings.package_settings(), "MODEL_ROLES",
                            {**had, role: {"model": main, "fallback": list(fallback)}})
        model_roles.forget(role)

    return set_role


@pytest.mark.parametrize(("entries", "asked", "made"), [
    # Out of money: on to the next at once.
    (["box/anthropic-credit", "spare/ok"], ["anthropic-credit", "ok"], True),
    # A limited login is asked once and for no other model of it.
    (["gate/claude-anthropic-rate", "gate/claude-ok", "spare/ok"], ["claude-anthropic-rate", "ok"], True),
    (["gate/claude-anthropic-rate", "box/anthropic-credit", "gate/claude-ok"],
     ["claude-anthropic-rate", "anthropic-credit"], False),
    # The next model would be sent the same broken request.
    (["box/bad-call", "spare/ok"], ["bad-call"], False),
])
def test_a_media_role_goes_on_like_a_chats(server, roles, monkeypatch, tmp_path, capsys, entries, asked, made):
    monkeypatch.chdir(tmp_path)
    roles("pic", *entries)
    monkeypatch.setenv("JS_IMAGE_MODEL", "pic")
    assert (entry.main(["generate", "--t2i", "-p", "cat", "-o", "x.png"]) == 0) is made
    assert server.asked == asked
    assert (tmp_path / "x.png").exists() is made
    err = capsys.readouterr().err
    assert all(err.count(f"{entry}: ") <= 1 for entry in entries), err
