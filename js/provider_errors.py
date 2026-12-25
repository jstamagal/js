"""A provider's failures, named: the errors a model call raises, the status and message each carries, what js does about each (`judge`), and the rejections a resend can work around."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import ai
import httpx2

from . import messages as msgs, model_roles, providers, routing
from .text_bytes import elide

if TYPE_CHECKING:
    from .retry import StreamLimits


class FriendlyProviderError(routing.ProviderNotLoggedInError):
    """Provider-boundary failure already formatted for one-line user display."""


class RequestTimeoutError(ai.ProviderTimeoutError):
    """A model request ran out one of js's clocks (`retry.StreamLimits`);
    `setting` names the setting that set it, and its text says so."""

    setting = ""
    text = ""
    resend = True

    def __init__(self, seconds: float, *, provider: str | None = None) -> None:
        super().__init__(self.text.format(seconds=seconds), provider=provider, is_retryable=self.resend)
        self.seconds = seconds


class StreamIdleError(RequestTimeoutError):
    """A model request went `seconds` without a response byte after its first
    and was aborted. Retryable: the runtime sends the request again under its
    retry budget."""

    setting = "STREAM_IDLE_TIMEOUT"
    text = msgs.STREAM_IDLE_NO_BYTES


class FirstByteTimeoutError(RequestTimeoutError):
    """A model request went `seconds` from being sent without its first
    response byte. Not retried: a resend starts the prefill over."""

    setting = "FIRST_BYTE_TIMEOUT"
    text = msgs.FIRST_BYTE_NONE
    resend = False


class ConnectTimeoutError(RequestTimeoutError):
    """A model request's TCP or TLS handshake took longer than `seconds`.
    Retryable: no response came."""

    setting = "CONNECT_TIMEOUT"
    text = msgs.CONNECT_TIMED_OUT


# The SDK finish reason for a reply that hit its output-token cap: OpenAI chat
# "length" and Anthropic "max_tokens" both arrive as this.
OUTPUT_CAP_FINISH = "length"


def _detail(exc: BaseException) -> str:
    text = " ".join(str(exc).split())
    return elide(text, 220) if text else exc.__class__.__name__


def friendly_provider_error(
    exc: BaseException,
    *,
    provider_id: str | None,
) -> FriendlyProviderError | None:
    # The login asked, not the SDK its requests go out by.
    provider = provider_id or getattr(exc, "provider", None) or "default"
    detail = _detail(exc)

    if isinstance(exc, TypeError) and "Could not resolve authentication method" in str(exc):
        return FriendlyProviderError(msgs.PROVIDER_NO_AUTH_METHOD.said(provider=provider))

    if isinstance(exc, ValueError) and str(exc).startswith("unknown provider id:"):
        unknown = str(exc).partition(":")[2].strip()
        if unknown.startswith(("'", '"')) and len(unknown) >= 2:
            provider = unknown[1:-1]
        return FriendlyProviderError(msgs.PROVIDER_UNKNOWN.said(provider=provider))

    if isinstance(exc, ai.ProviderAuthenticationError):
        said = verdict(exc)
        return FriendlyProviderError(msgs.PROVIDER_AUTH_FAILED.said(
            model=said.model if said is not None else provider, status=error_status(exc) or 401,
            detail=error_message(exc), provider=provider))

    if isinstance(exc, ai.ProviderNotConfiguredError):
        return FriendlyProviderError(msgs.PROVIDER_NOT_CONFIGURED.said(provider=provider, detail=detail))

    # Keep request failures intact: runtime and summary recovery consume the
    # SDK type, retryability and structured overflow fields. The SDK diagnostic
    # is also more useful here than suggesting login for an oversized request.
    return None


# The HTTP status each error type of Anthropic's and each error code of
# OpenAI's Responses stands for. A stream that already answered 200 reports a
# failure as an `error` event, and the SDK raises it with the stream's status,
# 200, or ai with no status at all. A proxy relays an upstream failure the same way.
_EVENT_STATUS = {
    "invalid_request_error": 400,
    "authentication_error": 401,
    "billing_error": 402,
    "permission_error": 403,
    "not_found_error": 404,
    "request_too_large": 413,
    "rate_limit_error": 429,
    "api_error": 500,
    "timeout_error": 504,
    "overloaded_error": 529,
    "rate_limit_exceeded": 429,
    "server_error": 500,
    "internal_error": 500,
    "model_error": 500,
}


def _error_detail(exc: BaseException) -> dict:
    """The provider's error object in ``exc``'s body: the `error` member of an
    Anthropic body, or the body itself (the OpenAI SDKs keep the inner object).
    Gemini's OpenAI wire sends it in a list, and a failed Responses reply has
    it in its `response`."""
    body = getattr(exc, "body", None)
    if isinstance(body, list) and body:
        body = body[0]
    if isinstance(body, dict) and isinstance(body.get("response"), dict):
        body = body["response"]
    if not isinstance(body, dict):
        return {}
    inner = body.get("error")
    return inner if isinstance(inner, dict) else body


def error_status(exc: BaseException) -> int | None:
    """The HTTP status ``exc`` stands for: its response's, or for an error
    event in a stream that answered 200 (raised with that 200 or with no
    status), the status of the event's type or code."""
    status = _status_code(exc)
    if status is not None and status >= 400:
        return status
    detail = _error_detail(exc)
    names = (detail.get("type"), detail.get("code"), getattr(exc, "code", None), getattr(exc, "type", None))
    return next((_EVENT_STATUS[name] for name in names if isinstance(name, str) and name in _EVENT_STATUS), status)


def _message_in(said: Any) -> str:
    """The message in an error body or a part of one, "" for none: what the
    server behind a router wrote (OpenRouter's `metadata.raw`) before the
    router's own, a JSON text's, a web page's title."""
    if isinstance(said, list):
        return next(filter(None, map(_message_in, said)), "")
    if isinstance(said, dict):
        metadata = said.get("metadata")
        inside = [metadata.get("raw") if isinstance(metadata, dict) else None,
                  *(said.get(key) for key in ("response", "error", "message", "detail"))]
        return next(filter(None, map(_message_in, inside)), "")
    if not isinstance(said, str):
        return ""
    if said.lstrip().startswith(("{", "[")):
        try:
            return _message_in(json.loads(said)) or said
        except (ValueError, RecursionError):
            return said
    page = re.search(r"<title>(.*?)</title>", said, re.IGNORECASE | re.DOTALL)
    return page[1] if page else said


def error_message(exc: BaseException) -> str:
    """The provider's own message in ``exc``, as one line with no full stop:
    its body's, else its error code, else the error's text, else what the
    status is called."""
    message = _message_in(getattr(exc, "body", None)) or getattr(exc, "code", None) or _message_in(str(exc))
    status = str(error_status(exc) or "")
    line = " ".join(str(message).split()).removeprefix(f"{status} ").rstrip(".")
    if line == f"Error code: {status}":
        from http import HTTPStatus

        line = next((known.phrase for known in HTTPStatus if known == int(status)), line)
    return line or type(exc).__name__


@dataclass
class Verdict:
    """What js does about a failed model request: `failures.RETRY`, SWITCH or
    STOP. ``model`` is the one that was asked, `provider/model`; ``login`` the
    subscription whose provider limited it (`failures.subscription`), which is
    asked nothing more; ``stopped`` why it was not sent again though it could
    have been."""

    answer: str
    model: str = ""
    login: tuple[str, str] | None = None
    stopped: msgs.Said | None = None


def verdict(exc: BaseException) -> Verdict | None:
    """What `judge` said of ``exc``; None for an error no model request raised."""
    return getattr(exc, "verdict", None)


def judged(exc: BaseException) -> BaseException:
    """The failed model request ``exc`` tells of, or ``exc`` itself."""
    return next((err for err in error_chain(exc) if verdict(err) is not None), exc)


def _words(exc: BaseException, status: int | None) -> str:
    """What the server said of ``exc``, message, code and type in lower case;
    with no ``status``, the errors behind it too."""
    detail = _error_detail(exc)
    return " ".join(str(said) for said in (
        error_message(exc), getattr(exc, "code", None), getattr(exc, "type", None),
        *(detail.get(key) for key in ("message", "code", "type", "status", "details")),
        *(error_chain(exc)[1:] if status is None else ())) if said).lower()


def refuses_request(exc: BaseException) -> bool:
    """Whether another request, shorter or of another shape, could do where
    ``exc`` refused one."""
    from . import failures

    status = error_status(exc)
    return is_context_overflow_error(exc) or not exc.is_retryable and failures.refuses_request(status, _words(exc, status))


def refuse_limited(provider_id: str | None, base_url: str | None, model_id: str) -> None:
    """Raise, for a request to a login in `model_roles.limited`, what its
    provider answered the last one."""
    from . import failures

    said = model_roles.limited.get(failures.subscription(provider_id, base_url, model_id))
    if said is not None:
        exc = ai.ProviderRateLimitError(said, provider=provider_id, http_context=ai.errors.HTTPErrorContext(status_code=429))
        judge(exc, provider_id=provider_id, base_url=base_url, model_id=model_id)
        raise exc


def judge(exc: BaseException, *, provider_id: str | None, base_url: str | None, model_id: str) -> None:
    """Decide what js does about ``exc``, a failed request for ``model_id``, and
    leave it on the error as `verdict` and, for what sends again, as
    `is_retryable`. js's own clocks know themselves; a request that never got
    an answer goes again; for the rest the server's words decide
    (`failures.decide`). A subscription login that is limited is not asked
    again (`refuse_limited`): its provider bans the account of who goes on asking."""
    from . import failures

    login = None
    if isinstance(exc, (RequestTimeoutError, httpx2.TransportError)):
        # A raw transport error comes from a media endpoint, which may have
        # made and charged what a lost connection did not bring.
        again = (exc.resend if isinstance(exc, RequestTimeoutError)
                 else isinstance(exc, (httpx2.ConnectError, httpx2.ConnectTimeout)))
        answer = failures.RETRY if again else failures.SWITCH
    else:
        status = error_status(exc)
        if status is not None and status < 400:  # an error inside a stream that began well
            status = None
        words = _words(exc, status)
        # A request too long for the model stays too long.
        answer = failures.SWITCH if is_context_overflow_error(exc) else failures.decide(
            status, words, no_answer=status is None and isinstance(exc, ai.ProviderConnectionError))
        if failures.is_limit(status, words):
            login = failures.subscription(provider_id, base_url, model_id)
            if login is not None:
                model_roles.limited[login] = error_message(exc)
                if answer == failures.RETRY:
                    answer = failures.SWITCH
    exc.verdict = Verdict(answer, providers.qualified_model_id(provider_id, model_id), login)
    exc.is_retryable = answer == failures.RETRY


def error_chain(exc: BaseException) -> list[BaseException]:
    """``exc`` and the errors behind it, nearest first."""
    chain: list[BaseException] = []
    current: BaseException | None = exc
    while current is not None and all(current is not seen for seen in chain):
        chain.append(current)
        current = current.__cause__ or current.__context__
    return chain


_NO_MODEL = re.compile(r"unknown|not found|not exist|no such|not a valid|not supported", re.IGNORECASE)


def _refuses_model(exc: BaseException, model_id: str) -> bool:
    """Whether ``exc`` is a provider saying it has no model ``model_id``.
    OpenRouter says so with a 400, CLIProxyAPI with a 400 or a 502."""
    if isinstance(exc, ai.ProviderModelNotFoundError):
        return True
    said = error_message(exc)
    return error_status(exc) in (400, 404, 502) and model_id in said and _NO_MODEL.search(said) is not None


def request_failure(exc: BaseException, *, provider: str | None, limits: StreamLimits,
                    model_id: str = "") -> BaseException:
    """The error a failed model request leaves this module as. A handshake past
    CONNECT_TIMEOUT is a ConnectTimeoutError. The provider SDKs wrap transport
    errors raised while sending the request; one raised mid-stream (a peer closing inside a
    chunk) arrives as the raw httpx2 error and becomes the SDK's connection
    error. When the provider has no such model and it was named by one word,
    which could be meant as a short name, ``added`` lists those, and so does
    the error's text: an agent that wrote the word reads only that."""
    if limits.connect is not None and any(isinstance(err, httpx2.ConnectTimeout) for err in error_chain(exc)):
        return ConnectTimeoutError(limits.connect, provider=provider)
    if isinstance(exc, httpx2.TransportError):
        kind = ai.ProviderTimeoutError if isinstance(exc, httpx2.TimeoutException) else ai.ProviderConnectionError
        exc = kind(f"{type(exc).__name__}: {exc}", provider=provider or "default")
    if isinstance(exc, ai.ProviderModelNotFoundError) and _ITEM_NOT_HELD in str(exc).lower():
        # The SDK reads every 404 as a missing model.
        exc = ai.ProviderNotFoundError(
            str(exc), provider=exc.provider, request_id=exc.request_id, http_context=exc.http_context,
            body=exc.body, code=exc.code, param=exc.param, error_type=exc.type)
    if isinstance(exc, ai.ProviderAPIError):
        if model_id and "/" not in model_id and model_roles.short_name(model_id) is None and _refuses_model(exc, model_id):
            exc.added = msgs.MODEL_NO_SHORT_NAME.format(model=model_id, names=model_roles.short_names_line())
            exc.args = (f"{str(exc).rstrip('.')}. {exc.added}",)
    return exc


# Anthropic's 400 for a replayed thinking block it will not accept: "Invalid
# `signature` in `thinking` block. The block is bound to a different
# conversation. ..." (the preserved-thinking prefix check), the same leading
# clause alone (an undecryptable signature), or "`thinking` or
# `redacted_thinking` blocks in the latest assistant message cannot be
# modified" (the last reply's blocks differ from the response, as when the
# `ai` SDK lost a redacted_thinking block).
_MODIFIED_THINKING_REJECTION = "in the latest assistant message cannot be modified"


_SIGNATURE_REJECTIONS = ("invalid `signature` in `thinking` block", "bound to a different conversation")


_SIGNED_REASONING_REJECTIONS = (
    *_SIGNATURE_REJECTIONS,
    _MODIFIED_THINKING_REJECTION,
    "expected `thinking` or `redacted_thinking`, but found",
)


# The Responses API's 400 for a replayed reasoning item it cannot decrypt (an
# item from another account or organization): code ``invalid_encrypted_content``,
# message "The encrypted content for item rs_... could not be verified" or
# "... could not be decrypted or parsed".
_ENCRYPTED_REASONING_CODE = "invalid_encrypted_content"


_ENCRYPTED_REASONING_REJECTIONS = ("could not be verified", "could not be decrypted")


# The Responses API's 404 for an item it looked up by id and does not hold:
# "Item with id 'rs_...' not found. Items are not persisted when ...".
_ITEM_NOT_HELD = "items are not persisted when"


# A 400 for a request carrying an image the model route cannot take, in each
# server's own words: omniroute, OpenAI, DeepSeek, llama.cpp, vLLM, Ollama.
_IMAGE_REJECTIONS = (
    "accepts text only",
    "image_url is only supported",
    "unknown variant `image_url`",
    "image input is not supported",
    "image inputs are not supported",
    "images are not supported",
    "does not support image",
    "do not support image",
    "does not support vision",
    "vision is not supported",
    "not a multimodal model",
)


def _haystack(exc: BaseException) -> str:
    """What ``exc`` and its body say, in lower case."""
    return f"{exc} {getattr(exc, 'body', None) or ''}".lower()


def is_image_rejection(exc: BaseException) -> bool:
    """Whether ``exc`` is the provider refusing a request because it carries an
    image the model route cannot take. Routers send the same refusal as an
    HTTP 400 or as an error inside the stream, so any provider error counts."""
    haystack = _haystack(exc)
    return isinstance(exc, ai.ProviderAPIError) and any(needle in haystack for needle in _IMAGE_REJECTIONS)


def is_signed_reasoning_rejection(exc: BaseException) -> bool:
    """Whether ``exc`` is the provider refusing a replayed signed reasoning
    block (an Anthropic thinking signature, an OpenAI Responses encrypted
    reasoning item) or an item of an earlier reply it no longer holds."""
    if not isinstance(exc, (ai.ProviderBadRequestError, ai.ProviderNotFoundError)):
        return False
    if getattr(exc, "code", None) == _ENCRYPTED_REASONING_CODE:
        return True
    haystack = _haystack(exc)
    if _ENCRYPTED_REASONING_CODE in haystack:
        return True
    if "encrypted content" in haystack and any(n in haystack for n in _ENCRYPTED_REASONING_REJECTIONS):
        return True
    return _ITEM_NOT_HELD in haystack or any(needle in haystack for needle in _SIGNED_REASONING_REJECTIONS)


def is_anthropic_thinking_rejection(exc: BaseException) -> bool:
    """Whether Anthropic refused the thinking blocks of a replayed turn."""
    haystack = _haystack(exc)
    return isinstance(exc, ai.ProviderBadRequestError) and any(needle in haystack for needle in _SIGNED_REASONING_REJECTIONS)


def is_signature_rejection(exc: BaseException) -> bool:
    """Whether Anthropic refused a thinking signature, which may belong to any
    earlier turn of the history."""
    haystack = _haystack(exc)
    return isinstance(exc, ai.ProviderBadRequestError) and any(needle in haystack for needle in _SIGNATURE_REJECTIONS)


def is_modified_thinking_rejection(exc: BaseException) -> bool:
    """Whether Anthropic requires restoration of the latest assistant turn."""
    return is_anthropic_thinking_rejection(exc) and _MODIFIED_THINKING_REJECTION in _haystack(exc)


def incomplete_reason_from_metadata(provider_metadata: Any) -> str | None:
    """Return a stable incomplete reason from provider metadata, if present.

    Responses streams surface ``response.incomplete`` as provider metadata on the
    assistant message / stream end. Keep this helper permissive so provider
    versions that expose either ``incomplete_reason`` or an OpenAI-shaped
    ``incomplete_details.reason`` do not make a truncated turn look like a clean
    stop again. Unknown-but-flagged incomplete streams get an explicit
    ``unknown`` reason rather than disappearing.
    """
    if not isinstance(provider_metadata, dict):
        return None
    for metadata in (provider_metadata, provider_metadata.get("openai")):
        if not isinstance(metadata, dict):
            continue
        reason = metadata.get("incomplete_reason")
        details = metadata.get("incomplete_details")
        if reason is None and isinstance(details, dict):
            reason = details.get("reason")
        if metadata.get("incomplete") or metadata.get("status") == "incomplete" or reason is not None:
            return str(reason or "unknown")
    return None


_CONTEXT_OVERFLOW_NEEDLES = (
    "context_length_exceeded",
    "context window",
    "context limit",
    "context length",
    "maximum context",
    "max context",
    "prompt too long",
    "prompt is too long",
    "input is too long",
    "input too long",
    "too many tokens",
    "token limit",
    "input tokens limit",
    "tokens exceed",
    "reduce the length",
    "request too large",
    # llama.cpp: "request (N tokens) exceeds the available context size (M
    # tokens)", type "exceed_context_size_error". Neither matched any needle
    # above, so overflow recovery never fired on llama.cpp at all.
    "context size",
    "exceed_context_size",
    # Gemini: "The input token count (N) exceeds the maximum number of tokens
    # allowed (M)".
    "exceeds the maximum number of tokens",
)


# A rate limit is never an overflow, whatever its text says: OpenAI's TPM limit
# reads "Request too large for <model> ... on tokens per min (TPM)" and would
# match the "request too large" needle. Recovering a rate limit by clearing
# tool results and summarizing destroys context for nothing.
_RATE_LIMIT_CODES = frozenset({"rate_limit_exceeded", "rate_limit_error", "rate_limited"})


_RATE_LIMIT_NEEDLES = ("rate limit", "rate_limit", "tokens per min", "requests per min")


# HTTP 413 named in a message that came without a status (SDK text like
# "Error code: 413 - ..."). A bare substring test also hit request ids
# (req_84133), token counts and ports.
_STATUS_413_RE = re.compile(r"\b(?:error code|status(?: code)?|http)[:\s]+413\b")


def _status_code(exc: BaseException) -> int | None:
    context = getattr(exc, "http_context", None)
    status = getattr(context, "status_code", None)
    if status is None:
        status = getattr(exc, "status_code", None)
    try:
        return int(status) if status is not None else None
    except (TypeError, ValueError):
        return None


def provider_error_fields(exc: BaseException) -> dict[str, Any]:
    return {
        "code": getattr(exc, "code", None),
        "type": getattr(exc, "type", None),
        "status_code": _status_code(exc),
        "body": getattr(exc, "body", None),
    }


def is_context_overflow_error(exc: BaseException) -> bool:
    from . import failures

    if not isinstance(exc, ai.ProviderAPIError):
        return False
    fields = provider_error_fields(exc)
    status = fields["status_code"]
    code = str(fields["code"] or "").lower()
    if status == 429 or isinstance(exc, ai.ProviderRateLimitError) or code in _RATE_LIMIT_CODES:
        return False
    if status == 413 or isinstance(exc, ai.ProviderRequestTooLargeError):
        return True
    haystack = " ".join(
        [str(exc), *(str(value) for value in fields.values() if value is not None)]
    ).lower()
    if any(needle in haystack for needle in _RATE_LIMIT_NEEDLES) or failures.used_up(haystack):
        return False
    if _STATUS_413_RE.search(haystack):
        return True
    return any(needle in haystack for needle in _CONTEXT_OVERFLOW_NEEDLES)


class SilentOverflowError(ai.ProviderAPIError):
    """A reply the provider accepted although its prompt exceeded the context
    window: the provider cut the input to fit without an error."""

    def __init__(self, prompt_tokens: int, context_window: int | None) -> None:
        super().__init__(
            f"provider reported {prompt_tokens} input tokens, over the {context_window}-token context window",
            code="silent_context_overflow", is_retryable=False,
        )
        self.prompt_tokens = prompt_tokens
        self.context_window = context_window


def is_refusal(reason: object) -> bool:
    """Whether a reply that ended for ``reason`` was stopped by its provider's filter."""
    return str(reason or "").lower() in {"content_filter", "refusal"}


def is_max_output_incomplete(reason: object) -> bool:
    text = str(reason or "").lower()
    return text in {"max_output_tokens", "max_tokens", "length"} or "max_output" in text
