import asyncio

import ai
import httpx2
import pytest
from turn_driver import recorded_events

from js import memory, network_display, output, provider_errors, retry


def test_backoff_uses_the_registered_curve():
    budget = retry.Budget.from_settings({
        "RETRY_BACKOFF_START": 3, "RETRY_BACKOFF_MULTIPLIER": 4,
        "RETRY_BACKOFF_MAX": 10, "RETRY_BACKOFF_JITTER": 0,
    })
    assert retry.backoff(1, budget) == 10


def test_a_failure_is_raised_once_its_retries_are_spent(monkeypatch):
    attempts = 0
    waits = []
    failure = ai.ProviderStatusError(
        "upstream failed", is_retryable=True,
        http_context=ai.errors.HTTPErrorContext(status_code=503),
    )

    async def request():
        nonlocal attempts
        attempts += 1
        raise failure

    async def wait(n, budget, delay, exc):
        waits.append(delay)
        assert exc is failure

    monkeypatch.setattr(retry, "wait", wait)
    budget = retry.Budget.from_settings({
        "RETRY_COUNT_MAX": 3, "RETRY_BACKOFF_START": 8, "RETRY_BACKOFF_MULTIPLIER": 1,
        "RETRY_BACKOFF_MAX": 8, "RETRY_BACKOFF_JITTER": 0,
    })
    with pytest.raises(ai.ProviderStatusError) as caught:
        asyncio.run(retry.call(request, budget))

    assert caught.value is failure
    assert attempts == 4
    assert waits == [8, 8, 8]


def _sent_again(exc: Exception) -> bool:
    provider_errors.judge(exc, provider_id="openai", base_url=None, model_id="m")
    return exc.is_retryable


def _status(code: int, error_type: str | None = None) -> ai.ProviderStatusError:
    body = {"type": "error", "error": {"type": error_type, "message": "m"}} if error_type else None
    return ai.ProviderStatusError("failed", body=body, http_context=ai.errors.HTTPErrorContext(status_code=code))


@pytest.mark.parametrize(("code", "retried"), [
    (429, True), (502, True), (503, True), (504, True), (529, True),
    (500, False), (400, False), (401, False), (404, False), (408, False), (409, False),
])
def test_only_429_gateway_and_overloaded_statuses_are_retried(code, retried):
    assert _sent_again(_status(code)) is retried


@pytest.mark.parametrize(("error_type", "retried"), [
    ("rate_limit_error", True), ("timeout_error", True), ("overloaded_error", True), ("api_error", False),
])
def test_an_error_event_in_a_200_stream_is_retried_as_its_type_status(error_type, retried):
    assert _sent_again(_status(200, error_type)) is retried


@pytest.mark.parametrize(("code", "retried"), [
    ("rate_limit_exceeded", True), ("server_error", False), ("internal_error", False), ("model_error", False),
    ("context_length_exceeded", False),
])
def test_a_responses_stream_code_is_retried_as_the_status_it_stands_for(code, retried):
    assert _sent_again(ai.ProviderAPIError("failed", code=code)) is retried


def test_a_connection_lost_is_retried():
    assert _sent_again(ai.ProviderConnectionError("Connection error."))
    assert _sent_again(ai.ProviderTimeoutError("Request timed out."))


def test_an_answer_with_no_status_is_not_retried():
    assert not _sent_again(ai.ProviderResponseError("tool arguments do not match their deltas"))


def test_js_clocks_say_for_themselves():
    assert _sent_again(provider_errors.StreamIdleError(300))
    assert not _sent_again(provider_errors.FirstByteTimeoutError(60))
    assert _sent_again(provider_errors.ConnectTimeoutError(15))


def test_a_handshake_past_connect_timeout_names_the_setting():
    try:
        try:
            raise httpx2.ConnectTimeout("timed out")
        except httpx2.ConnectTimeout as exc:
            raise ai.ProviderTimeoutError("Request timed out.") from exc
    except ai.ProviderTimeoutError as exc:
        failure = provider_errors.request_failure(
            exc, provider="openai", limits=retry.StreamLimits(connect=15.0))

    assert isinstance(failure, provider_errors.ConnectTimeoutError) and _sent_again(failure)
    assert "CONNECT_TIMEOUT" in str(failure)


def test_stream_limits_read_the_settings_and_zero_is_no_limit():
    limits = retry.StreamLimits.from_settings(
        {"CONNECT_TIMEOUT": 30, "FIRST_BYTE_TIMEOUT": 0, "STREAM_IDLE_TIMEOUT": 120})
    assert limits == retry.StreamLimits(connect=30.0, first_byte=None, idle=120.0)


def test_tries_that_fail_alike_are_one_line_and_the_session_keeps_each(monkeypatch, tmp_path):
    from js.console import ConsoleSink
    from js.runtime import Telemetry

    lines = []
    monkeypatch.setattr(network_display, "draw", lambda line, **_: lines.append(line))
    session = tmp_path / "session.jsonl"
    memory.append_message(session, {"role": "user", "content": "hi"})
    sink = ConsoleSink(Telemetry(session_file=session))
    raw = '{"error":{"code":"server_is_overloaded","message":"busy"}}'
    other = '{"error":{"message":"gone"}}'
    for n, said in enumerate((raw, raw, other), 1):
        error = ai.ProviderStatusError(said, http_context=ai.errors.HTTPErrorContext(status_code=502))
        sink.emit(output.event("retry_wait", n=n, attempts=3, delay=0, error=error, label=""))
    assert [record["error"] for record in recorded_events(session)] == [raw, raw, other]
    assert len(lines) == 2
    assert "busy" in lines[0] and "gone" in lines[1]
