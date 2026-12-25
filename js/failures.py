"""What js does about a failed model request, by the server's own words: send
it again (RETRY), go on to the role's next model (SWITCH), or STOP.

Its one caller is `provider_errors.judge`, for the errors of the SDK and of the
media endpoints; every retry and every move to the next model reads its verdict.

The phrase lists come from Hermes Agent, agent/error_classifier.py; those that
js added say so. Its licence:

MIT License

Copyright (c) 2025 Nous Research

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
"""

from __future__ import annotations

from urllib.parse import urlsplit

RETRY, SWITCH, STOP = "retry", "switch", "stop"

# Out of money.
_BILLING = (
    "insufficient credits", "insufficient_quota", "insufficient balance", "credit balance",
    "credits exhausted", "credits have been exhausted", "requires available credits",
    "account balance is too low", "no usable credits", "top up your credits", "payment required",
    "billing hard limit", "hard billing limit", "account is deactivated", "plan does not include",
    "out of extra usage", "out of funds", "run out of funds", "balance_depleted", "insufficient funds",
    "can only afford", "budget limit", "spending limit", "spend_limit", "key limit exceeded",
    "requires a subscription", "upgrade for access", "not available on the free tier",
    "billing_not_active", "payment_required", "insufficient_credits", "no_usable_credits",
    "member_spend_cap_exceeded", "terminal_quota_exhausted", "credit_balance_exhausted",
    "organization_usage_limit_exceeded",
)
# A limit that lasts for hours or days.
_LONG_WINDOW = (
    "daily token", "monthly token",  # js: "Daily tokens limit reached", beside the "token limit" of a long chat
    "tokens per day", "requests per day", "daily limit", "daily quota", "weekly usage limit", "weekly limit",
    "reached your session usage limit", "usage_limit_reached",
    "perday",  # js: Gemini's quotaId, beside a "retry in 3s" that is not true
)
# The model is not there, or takes no request like this one. A proxy says so
# with a 502 too.
_NOT_THIS_MODEL = (
    "is not a valid model", "invalid model", "model not found", "model_not_found", "does not exist",
    "no such model", "unknown model", "unsupported model", "no endpoints found",
    "unknown parameter", "unsupported parameter", "unrecognized request argument",
    "unknown_parameter", "unsupported_parameter",
    "unknown provider for model",  # js: CLIProxyAPI
    "must be reduced in order to run",  # js: OpenAI, a request over its whole per-minute limit
    "certificate verify failed", "certificate_verify_failed", "self-signed certificate", "certificate has expired",
)
_OVERLOADED = (
    "overloaded", "server overload", "server_overload", "at capacity", "over capacity",
    "upstream model provider is temporarily unavailable",
)
_RATE_LIMIT = (
    "rate limit", "rate_limit", "rate-limited", "too many requests", "throttled", "requests per minute",
    "tokens per minute", "resource exhausted",
    "resource_exhausted", "rate increased too quickly", "throttling", "too many concurrent requests",
    "servicequotaexceededexception",
    "model_cooldown",  # js: CLIProxyAPI, at whatever status its owner set
)
# Goes again, but names no limit: a 503 says it of a server that is down.
_LATER = ("try again in", "please retry after")
# A limit of either length: a moment's when the text says when it ends.
_QUOTA = ("usage limit", "quota", "limit exceeded")
_ENDS_SOON = (
    "try again", "retry", "resets at", "reset in", "resets in", "reset after", "available in",
    "wait", "requests remaining", "periodic", "window", "per minute", "per second",
)
# Something broke on the way; read only on a 5xx or with no status.
_BROKE_OFF = (
    "server disconnected", "peer closed connection", "connection reset", "connection was closed",
    "network connection lost", "unexpected eof", "incomplete chunked read", "response ended prematurely",
    "timed out", "deadline exceeded", "connection refused", "no route to host", "network is unreachable",
    "temporary failure in name resolution", "upstream connect error", "fetch failed",
    "i/o timeout", "you can retry your request", "stream closed before",  # js: Go, OpenAI, CLIProxyAPI
    "without a finish event",  # js: the SDK, of a reply whose connection closed cleanly half way
)
# The chat itself is broken: the next model would be sent the same.
_BROKEN_REQUEST = (
    "invalid tool call arguments", "invalid tool_call arguments", "invalid tool_calls arguments",
    "invalid function call arguments", "invalid function_call arguments",
    "tool call arguments are invalid", "tool_call arguments are invalid",
    "function call arguments are invalid", "function_call arguments are invalid",
    "at least one message is required", "no user query found",
)
# Rate limited, a gateway that could not reach the server, Anthropic's overloaded.
_RETRY_STATUSES = frozenset({429, 502, 503, 504, 529})


def _says(words: str, phrases: tuple[str, ...]) -> bool:
    return any(phrase in words for phrase in phrases)


def used_up(words: str) -> bool:
    """Whether ``words`` say that money or a limit of hours or days is spent."""
    return _says(words, _BILLING + _LONG_WINDOW)


def decide(status: int | None, words: str, *, no_answer: bool = False) -> str:
    """RETRY, SWITCH or STOP for a request that failed with the HTTP ``status``
    (None: the server gave none) and ``words``, the server's message, code and
    type in lower case. The words come before the status. ``no_answer``: the
    request never got one."""
    if used_up(words) or _says(words, _NOT_THIS_MODEL):
        return SWITCH
    if _says(words, _OVERLOADED + _RATE_LIMIT + _LATER):
        return RETRY
    if _says(words, _QUOTA):
        return RETRY if _says(words, _ENDS_SOON) else SWITCH
    if _says(words, _BROKEN_REQUEST):
        return STOP
    if (status is None or status >= 500) and _says(words, _BROKE_OFF):
        return RETRY
    return RETRY if no_answer or status in _RETRY_STATUSES else SWITCH


def refuses_request(status: int | None, words: str) -> bool:
    """Whether a failure that is not to retry is about the request itself, its
    size or its shape, and not about who asks or how much. llama.cpp answers a
    chat its template does not take with a 500."""
    return status in (None, 400, 413, 422, 500) and not _says(
        words, _BILLING + _LONG_WINDOW + _NOT_THIS_MODEL + _RATE_LIMIT + _QUOTA)


def is_limit(status: int | None, words: str) -> bool:
    """Whether the failure is the provider limiting whoever asks."""
    return status == 429 or not _says(words, _OVERLOADED) and (
        _says(words, _RATE_LIMIT + _LONG_WINDOW) or _says(words, _QUOTA) and _says(words, _LATER))


# The makers whose models a subscription login serves, by how their names
# start, and the hosts such a login goes to.
_SUBSCRIBED = {"claude": "Claude", "gpt": "Codex", "codex": "Codex", "gemini": "Antigravity"}
_SUBSCRIPTION_HOSTS = {"chatgpt.com": "Codex", "cloudcode-pa.googleapis.com": "Antigravity",
                       "daily-cloudcode-pa.googleapis.com": "Antigravity"}


def subscription(provider_id: str | None, base_url: str | None, model: str) -> tuple[str, str] | None:
    """The subscription login (Codex, Antigravity, Claude) a request for
    ``model`` runs on, by name and server; None when it is paid by the token.
    Behind a proxy or any server of the user's own, the model says which: js
    cannot see whether such a server has a login or a key."""
    from . import model_matching, routing

    host = urlsplit(base_url or "").hostname or ""
    if host in _SUBSCRIPTION_HOSTS:
        return _SUBSCRIPTION_HOSTS[host], host
    if not routing.resolve_wire(provider_id, base_url=base_url).reasoning_content:
        return None
    family = model_matching.family_version(model)[0]
    if family.startswith("gpt-oss"):
        return None
    name = _SUBSCRIBED.get(family.partition("-")[0])
    return None if name is None else (name, base_url or "")
