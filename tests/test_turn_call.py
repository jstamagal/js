"""One model call of a turn, driven without a turn: retries, overflow
recovery, the escalated resend, the resend without signed reasoning and the
resend without images a text-only route refused."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import ai
import ai.types.usage
import httpx2
import pytest
from turn_driver import reply

from js import (
    config,
    media,
    messages as msgs,
    model_client,
    provider_errors,
    retry,
    turn_call,
)
from js.model_client import ModelStreamResult, ModelToolCall
from js.settings import default_value
from js.toolkit import ToolContext
from js.toolkit.core import TurnStatus
from js.turn_budget import TurnConvo
from js.turn_call import CallLimits, ModelCaller, ModelRequest
from js.turn_stream import StreamSink, TurnEvents


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    monkeypatch.setattr(retry, "backoff", lambda _n, _budget: 0)
    monkeypatch.setattr(turn_call.model_metadata, "resolve_max_output", lambda *a, **k: None)


def _done(text: str = "done", *, input_tokens: int = 10, output_tokens: int = 5) -> ModelStreamResult:
    return reply(text=text, usage=ai.types.usage.Usage(input_tokens=input_tokens, output_tokens=output_tokens))


def _cut(text: str, calls: list[ModelToolCall] | None = None, *, input_tokens: int = 10) -> ModelStreamResult:
    return ModelStreamResult(
        text=text, tool_calls=calls or [], reasoning="",
        usage=ai.types.usage.Usage(input_tokens=input_tokens, output_tokens=1000),
        finish_reason="length", assistant_message=ai.assistant_message(text),
        incomplete_reason="max_output_tokens",
    )


def _retryable(headers: dict[str, str] | None = None) -> ai.ProviderAPIError:
    response = httpx2.Response(429, headers=headers or {})
    return ai.ProviderRateLimitError(
        "slow down", http_context=ai.errors.HTTPErrorContext(status_code=429, response=response))


def _overflow() -> ai.ProviderAPIError:
    return ai.ProviderAPIError(
        "request (97720 tokens) exceeds the available context size (89600 tokens)",
        provider="openai", error_type="exceed_context_size_error",
    )


def _fatal() -> ai.ProviderAPIError:
    return ai.ProviderStatusError("HTTP 401", provider="openai", code="401", is_retryable=False)


def _images_refused() -> ai.ProviderAPIError:
    return ai.ProviderBadRequestError(
        "[400]: Message 2 of 2 in this request (role user) carries an image, and the selected model route "
        "accepts text only.", provider="openai")


def _signature_refused() -> ai.ProviderAPIError:
    return ai.ProviderBadRequestError("messages.1.content.0: Invalid `signature` in `thinking` block",
                                      provider="anthropic")


class _Budget:
    """Records the budget calls; recovery changes the history when ``recovers``."""

    def __init__(self, *, window=None, recovers=True):
        self.window = window
        self.recovers = recovers
        self.fits: list[str] = []
        self.recoveries: list[tuple[type, int]] = []

    async def fit(self, *, phase, specs, force=False, overflow_round=0):
        self.fits.append(phase)
        return False

    def provider_window(self):
        return self.window

    async def recover_overflow(self, error, *, overflow_round, specs):
        self.recoveries.append((type(error), overflow_round))
        return self.recovers


class _Turn:
    """A ModelCaller over scripted replies, and what it did."""

    def __init__(self, tmp_path, monkeypatch, replies, *, budget=None, attempts=2, max_wait=0.0,
                 escalation=64000, max_out=1000, provider_id="openai",
                 messages=None, vision=False, limits=None):
        self.calls: list[dict] = []

        def stream(**kwargs):
            self.calls.append(kwargs)
            reply = replies[min(len(self.calls), len(replies)) - 1]
            if isinstance(reply, BaseException):
                raise reply
            return reply

        monkeypatch.setattr(model_client, "stream_model_async", stream)
        self.events: list[tuple[str, dict]] = []
        self.telemetry = SimpleNamespace(
            event=lambda kind, **fields: self.events.append((kind, fields)),
            trace_sink=None, pane=None, answer_stream=None,
        )
        self.raised: list[str] = []
        events = TurnEvents(None, lambda event, payload: self.raised.append(event), self.telemetry,
                            model="m", provider_id=provider_id)
        self.messages = messages if messages is not None else [{"role": "user", "content": "go"}]
        self.convo = TurnConvo("SYSTEM", self.messages, provider_id=provider_id, model="m", vision=vision)
        self.context = ToolContext(cwd=tmp_path, vision_enabled=vision)
        self.budget = budget or _Budget()
        status = TurnStatus()
        self.caller = ModelCaller(
            ModelRequest(model="m", provider_id=provider_id, base_url=None, api_key=None,
                         effort=None, max_out=max_out),
            limits or CallLimits(retry=retry.Budget(attempts=attempts, max_wait=max_wait),
                                 stream=retry.StreamLimits(), max_output_escalation=escalation,
                                 max_output_resumes=0),
            convo=self.convo, budget=self.budget,
            sink=StreamSink(self.telemetry, status, events, settings={}, suppress_output=True),
            events=events, telemetry=self.telemetry, context=self.context, turn_status=status,
            registry=SimpleNamespace(openai_specs=lambda: []), alias=lambda specs: specs,
        )

    def call(self, phase="preflight"):
        return asyncio.run(self.caller.call(phase=phase))

    def kinds(self):
        return [kind for kind, _ in self.events]


def test_a_reply_comes_back_with_what_the_turn_records(tmp_path, monkeypatch):
    turn = _Turn(tmp_path, monkeypatch, [_done("hello")])
    reply = turn.call(phase="midturn")
    assert reply.result.text == "hello"
    assert (reply.result.finish_reason, reply.result.incomplete_reason, reply.usage_stale) == ("stop", None, False)
    assert turn.budget.fits == ["midturn"]
    assert turn.raised == ["prompt"]
    assert turn.context.last_prompt_tokens == 10
    assert turn.context.last_output_tokens == 5


def test_retryable_errors_are_retried_within_the_budget(tmp_path, monkeypatch):
    turn = _Turn(tmp_path, monkeypatch, [_retryable(), _retryable(), _done()], attempts=2)
    assert turn.call().result.text == "done"
    assert len(turn.calls) == 3
    assert turn.kinds().count("retriable_error") == 2
    assert turn.budget.fits == ["preflight"]


def test_a_retryable_error_past_the_budget_ends_the_turn(tmp_path, monkeypatch):
    error = _retryable()
    turn = _Turn(tmp_path, monkeypatch, [error], attempts=2)
    with pytest.raises(ai.ProviderAPIError) as caught:
        turn.call()
    assert caught.value is error
    assert len(turn.calls) == 3
    assert turn.raised[-2:] == ["error", "turn_end"]


def test_a_retry_after_longer_than_the_limit_fails_at_once(tmp_path, monkeypatch):
    turn = _Turn(tmp_path, monkeypatch, [_retryable({"retry-after": "30"})], attempts=5, max_wait=10)
    with pytest.raises(ai.ProviderAPIError):
        turn.call()
    assert len(turn.calls) == 1
    assert "retry_after_too_long" in turn.kinds()


@pytest.mark.parametrize("error", [
    _fatal(),
    ai.ConfigurationError("no key"),
    ValueError("bad request shape"),
])
def test_a_fatal_error_ends_the_turn_without_a_retry(tmp_path, monkeypatch, error):
    turn = _Turn(tmp_path, monkeypatch, [error])
    with pytest.raises(type(error)):
        turn.call()
    assert len(turn.calls) == 1
    assert "fatal_error" in turn.kinds()
    assert turn.raised[-2:] == ["error", "turn_end"]


def test_an_overflow_is_recovered_and_the_request_sent_again(tmp_path, monkeypatch):
    turn = _Turn(tmp_path, monkeypatch, [_overflow(), _overflow(), _done()])
    assert turn.call().result.text == "done"
    assert turn.budget.recoveries == [(ai.ProviderAPIError, 1), (ai.ProviderAPIError, 2)]
    assert len(turn.calls) == 3


_ROUNDS_MAX = default_value("COMPACTION_OVERFLOW_ROUNDS_MAX")


def test_overflow_rounds_are_counted_across_the_turns_calls(tmp_path, monkeypatch):
    replies = [_overflow()] * _ROUNDS_MAX + [_done(), _overflow()]
    turn = _Turn(tmp_path, monkeypatch, replies)
    turn.call()
    with pytest.raises(ai.ProviderAPIError):
        turn.call()
    assert len(turn.budget.recoveries) == _ROUNDS_MAX


def test_an_overflow_nothing_can_shed_ends_the_turn(tmp_path, monkeypatch):
    turn = _Turn(tmp_path, monkeypatch, [_overflow(), _done()], budget=_Budget(recovers=False))
    with pytest.raises(ai.ProviderAPIError):
        turn.call()
    assert len(turn.calls) == 1


def test_a_silent_overflow_is_shed_and_asked_again(tmp_path, monkeypatch):
    turn = _Turn(tmp_path, monkeypatch, [_done("cut input", input_tokens=5000), _done("whole")],
                 budget=_Budget(window=4000))
    assert turn.call().result.text == "whole"
    assert turn.budget.recoveries == [(provider_errors.SilentOverflowError, 1)]
    assert "context_overflow_silent" in turn.kinds()


def test_a_cut_off_reply_is_resent_once_with_a_larger_cap(tmp_path, monkeypatch):
    turn = _Turn(tmp_path, monkeypatch, [_cut("half"), _cut("still half")], escalation=8000)
    reply = turn.call()
    assert [c["max_output_tokens"] for c in turn.calls] == [1000, 8000]
    assert reply.result.text == "still half"
    assert reply.result.incomplete_reason == "max_output_tokens"
    turn.call()
    assert [c["max_output_tokens"] for c in turn.calls] == [1000, 8000, 1000]


def test_an_escalated_cap_is_said_without_a_screen(tmp_path, monkeypatch, capsys):
    """js -p has no network channel; a change to the session still shows."""
    turn = _Turn(tmp_path, monkeypatch, [_cut("half"), _done()], escalation=8000)
    turn.call()
    assert "8000" in capsys.readouterr().err


@pytest.mark.parametrize("failures", [
    [lambda: _fatal()], [lambda: _retryable(), lambda: _retryable(), lambda: _retryable()],
], ids=["refused", "rate-limited"])
def test_a_larger_cap_that_fails_keeps_the_reply_that_was_cut(tmp_path, monkeypatch, failures):
    """js-oo4t: the refusal had the answered request sent, and paid for, again."""
    turn = _Turn(tmp_path, monkeypatch, [_cut("half"), *(fail() for fail in failures), _cut("half again")], escalation=8000)
    reply = turn.call()
    assert (reply.result.text, reply.result.incomplete_reason) == ("half", "max_output_tokens")
    assert [c["max_output_tokens"] for c in turn.calls] == [1000, *[8000] * len(failures)]
    assert "max_output_escalation_rejected" in turn.kinds()
    assert "error" not in turn.raised


def test_a_request_that_failed_is_not_sent_again_when_idle(tmp_path, monkeypatch):
    turn = _Turn(tmp_path, monkeypatch, [])

    async def refused(**_kwargs):
        raise _fatal()

    monkeypatch.setattr(model_client, "stream_model_async", refused)
    with pytest.raises(ai.ProviderAPIError):
        turn.call()
    assert turn.context.cached_request is None  # what `cache_keepalive` refreshes


def test_a_cut_off_tool_call_with_whole_arguments_is_not_resent(tmp_path, monkeypatch):
    call = ModelToolCall(id="c1", name="read", arguments='{"path": "x"}')
    turn = _Turn(tmp_path, monkeypatch, [_cut("", [call]), _done()], escalation=8000)
    turn.call()
    assert len(turn.calls) == 1


def test_a_refused_signature_is_dropped_once_and_the_history_replayed(tmp_path, monkeypatch, capsys):
    messages = [
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": "ok", "reasoning_content": "thought",
         "reasoning_parts": [{"type": "thinking", "text": "thought", "signature": "sig"}],
         "reasoning_from": "anthropic:m"},
        {"role": "user", "content": "again"},
    ]
    turn = _Turn(tmp_path, monkeypatch, [_signature_refused(), _signature_refused()],
                 provider_id="anthropic", messages=messages)
    first = turn.convo.ai
    with pytest.raises(ai.ProviderAPIError):
        turn.call()
    assert len(turn.calls) == 2
    assert turn.kinds().count("signed_reasoning_dropped") == 1
    assert "reasoning_parts" not in messages[1]
    assert turn.convo.ai is not first
    assert msgs.SIGNED_REASONING_DROPPED.words(messages=1) in capsys.readouterr().err


def _images(messages) -> int:
    return sum(isinstance(part, ai.types.messages.FilePart) for m in messages for part in m.parts)


def test_a_refused_image_is_dropped_and_the_request_sent_again(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(config, "_TEXT_ONLY_MODELS", set())
    messages = [{"role": "user", "content": "look", media.MEDIA_KEY: [media.store(b"png", "image/png")]}]
    turn = _Turn(tmp_path, monkeypatch, [_images_refused(), _done()], messages=messages, vision=True)
    assert turn.call().result.text == "done"
    assert [_images(c["messages"]) for c in turn.calls] == [1, 0]
    sent = turn.calls[1]["messages"][-1].parts[0].text
    assert sent.startswith("look\n") and "accepts text only" in sent
    assert turn.kinds().count("images_refused") == 1
    assert turn.context.vision_enabled is False
    assert config.vision_enabled_for_model("m", {}) is False
    assert config.vision_enabled_for_model("m", {"VISION": True}) is True
    assert msgs.IMAGES_REFUSED.words(model="m") in capsys.readouterr().err


def test_an_image_refusal_without_images_to_drop_ends_the_turn(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "_TEXT_ONLY_MODELS", set())
    turn = _Turn(tmp_path, monkeypatch, [_images_refused(), _done()], vision=False)
    with pytest.raises(ai.ProviderAPIError):
        turn.call()
    assert len(turn.calls) == 1


@pytest.mark.parametrize("text", [
    "the selected model route accepts text only",
    "Invalid content type. image_url is only supported by certain models.",
    "Failed to deserialize the JSON body: unknown variant `image_url`, expected `text`",
    "image input is not supported - hint: if this is unexpected, you may need to provide the mmproj",
])
def test_image_rejections_are_recognised(text):
    assert provider_errors.is_image_rejection(ai.ProviderBadRequestError(text, provider="openai"))


def test_an_image_refusal_inside_the_stream_is_recognised():
    error = ai.ProviderAPIError("[400]: Message 5 of 5 carries an image, and the selected model route "
                                "accepts text only.", provider="openai")
    assert provider_errors.is_image_rejection(error)


def test_other_bad_requests_are_not_image_rejections():
    assert not provider_errors.is_image_rejection(ai.ProviderBadRequestError("max_tokens too large", provider="openai"))
    assert not provider_errors.is_image_rejection(_retryable())


def test_call_limits_read_the_resilience_settings():
    limits = CallLimits.from_settings({"RETRY_COUNT_MAX": 4, "RETRY_WAIT_MAX": 60, "STREAM_IDLE_TIMEOUT": 0, "CONNECT_TIMEOUT": 30, "FIRST_BYTE_TIMEOUT": 600, "OUTPUT_TOKENS_RETRY_MAX": 32000, "OUTPUT_RESUMES_MAX": 2})
    assert limits == CallLimits(retry=retry.Budget(attempts=4, max_wait=60.0), stream=retry.StreamLimits(connect=30.0, first_byte=600.0),
                                max_output_escalation=32000, max_output_resumes=2)


@pytest.mark.parametrize(("window", "escalated"), [
    # window 9000, prompt unknown -> room = 9000, escalation 8000 fits under it
    (9000, 8000),
    # window smaller than the escalation: room binds it
    (5000, 5000),
])
def test_escalation_respects_window_when_usage_has_no_prompt_tokens(tmp_path, monkeypatch, window, escalated):
    """Room must come from the window even when the usage carries no prompt
    count."""
    turn = _Turn(tmp_path, monkeypatch, [_cut("half", input_tokens=0), _done()], escalation=8000,
                 budget=_Budget(window=window))

    turn.call()

    assert [c["max_output_tokens"] for c in turn.calls] == [1000, escalated]


def test_silent_overflow_recovery_can_be_disabled(tmp_path, monkeypatch):
    turn = _Turn(tmp_path, monkeypatch, [_done("kept", input_tokens=5000), _done("resent")],
                 budget=_Budget(window=4000),
                 limits=CallLimits.from_settings({"SILENT_OVERFLOW_RECOVERY": False}))
    assert turn.call().result.text == "kept"
    assert turn.budget.recoveries == []


def test_overflow_recovery_uses_registered_round_limit(tmp_path, monkeypatch):
    turn = _Turn(tmp_path, monkeypatch, [_overflow(), _overflow(), _done()],
                 limits=CallLimits.from_settings({"COMPACTION_OVERFLOW_ROUNDS_MAX": 1}))
    with pytest.raises(ai.ProviderAPIError):
        turn.call()
    assert len(turn.budget.recoveries) == 1


def test_call_statistics_reach_the_sink_when_console_stats_are_hidden(tmp_path, monkeypatch, capsys):
    turn = _Turn(tmp_path, monkeypatch, [_done()])
    emitted = []
    turn.telemetry.sink = SimpleNamespace(emit=emitted.append)
    turn.call()
    stats = [dict(event.fields) for event in emitted if event.name == "call_stats"]
    assert len(stats) == 1
    assert stats[0]["tokens"] == 5
    assert capsys.readouterr() == ("", "")


def test_one_call_can_need_every_recovery_and_still_ends_in_its_reply(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "_TEXT_ONLY_MODELS", set())
    messages = [{"role": "user", "content": "look", media.MEDIA_KEY: [media.store(b"png", "image/png")]}]
    failures = [*[_retryable()] * 2, *[_overflow()] * _ROUNDS_MAX, _signature_refused(), _images_refused(), _cut("half")]
    turn = _Turn(tmp_path, monkeypatch, [*failures, _done("whole")], provider_id="anthropic",
                 messages=messages, vision=True, attempts=2, escalation=8000)
    assert turn.call().result.text == "whole"
    assert len(turn.calls) == len(failures) + 1
    assert turn.budget.fits == ["preflight"]


def test_a_definition_a_compaction_summarized_away_is_sent_again(tmp_path, monkeypatch):
    turn = _Turn(tmp_path, monkeypatch, [_done()])

    async def compacting(*, phase, specs):
        turn.messages[:] = [{"role": "user", "content": "summary"}]
        turn.convo.rebuild()
        return True

    turn.budget.fit = compacting
    turn.caller._registry = SimpleNamespace(
        openai_specs=lambda: [],
        definitions_note=lambda messages: "" if any("DEFINED" in m["content"] for m in messages) else "DEFINED")
    turn.call()
    assert [m.parts[0].text for m in turn.calls[0]["messages"]] == ["SYSTEM", "summary", "DEFINED"]
    assert turn.kinds().count("tool_definitions_sent") == 2
    assert turn.messages[-1]["author"] == "js"
