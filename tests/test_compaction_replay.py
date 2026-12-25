"""The summary request that reuses the prompt cache: the conversation's last
request, extended to the current history, with the summary instructions last."""

from dataclasses import replace

import ai
import pytest
from test_compaction_breaker_and_cache import _config, _turn
from turn_driver import reply

from js import compaction, compaction_summary, context_window, model_client, model_metadata
from js.toolkit import ToolContext

BODY = "HEAD" + "y" * 10_000 + "TAIL"
HEADING = compaction_summary._HEADING_LINES.splitlines()[0]
SUMMARY = f"SUMMARY\n{HEADING}\n- Retain the decision to fix a.py"


@pytest.fixture(autouse=True)
def offline_metadata(monkeypatch):
    monkeypatch.setattr(context_window, "resolve_context_window", lambda *a, **k: 1_000_000)
    monkeypatch.setattr(model_metadata, "resolve_max_output", lambda *a, **k: 4096)


def _history() -> list[dict]:
    return [
        {"role": "user", "content": "read a.py " + "early " * 400},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "read", "arguments": '{"path": "a.py"}'}}]},
        {"role": "tool", "tool_call_id": "c1", "name": "read", "content": BODY},
        {"role": "assistant", "content": "read it"},
        {"role": "user", "content": "now fix it"},
    ]


class _Provider:
    """Answers turns with "done" and summaries with "SUMMARY", keeping every request."""

    def __init__(self, *, refuse_replay: Exception | None = None, replay_reply: str = SUMMARY):
        self.turns: list[dict] = []
        self.summaries: list[dict] = []
        self.refuse_replay = refuse_replay
        self.replay_reply = replay_reply

    def is_summary(self, kwargs) -> bool:
        last = kwargs["messages"][-1]
        text = "".join(getattr(p, "text", "") for p in last.parts)
        return compaction_summary._HEADING_LINES in text  # which only a summary's instructions list

    async def __call__(self, **kwargs):
        kwargs = {**kwargs, "messages": list(kwargs["messages"])}  # the turn appends to its list
        if not self.is_summary(kwargs):
            self.turns.append(kwargs)
            return reply(text="done")
        self.summaries.append(kwargs)
        if len(kwargs["messages"]) == 1:
            return reply(text=SUMMARY)
        if self.refuse_replay:
            raise self.refuse_replay
        return reply(text=self.replay_reply)


def _dump(messages) -> list[dict]:
    """``messages`` as they go over the wire: without the SDK's own message and part ids."""
    out = []
    for message in messages:
        record = message.model_dump(mode="json", exclude={"id"})
        record["parts"] = [{k: v for k, v in part.items() if k != "id"} for part in record["parts"]]
        out.append(record)
    return out


def _compact(cfg, messages, context):
    return compaction.compact_now_sync(cfg, "system", messages, forced=True, context=context)


def _setup(monkeypatch, tmp_path, provider, **settings):
    cfg = _config(tmp_path, {"COMPACTION_KEEP_RECENT_TOKENS": 10, "COMPACTION_MIN_SAVINGS_TOKENS": 1, **settings})
    context = ToolContext(cwd=tmp_path)
    monkeypatch.setattr(model_client, "_stream_async", provider)
    messages = _history()
    _turn(cfg, messages, context)
    assert messages[-1]["content"] == "done"
    return cfg, context, messages


def test_summary_extends_the_last_request_with_the_instructions(monkeypatch, tmp_path):
    provider = _Provider()
    cfg, context, messages = _setup(monkeypatch, tmp_path, provider)
    (turn,) = provider.turns
    assert compaction.compacted(_compact(cfg, messages, context))

    (summary,) = provider.summaries
    sent = _dump(summary["messages"])
    # The turn's request is a prefix of the summary request, so the provider
    # reads it from the cache; the turn's reply follows, then the instructions.
    assert sent[:len(turn["messages"])] == _dump(turn["messages"])
    assert len(sent) == len(turn["messages"]) + 2
    assert sent[-2]["role"] == "assistant" and "done" in str(sent[-2])
    assert sent[-1]["role"] == "user"
    assert summary["tools"] == turn["tools"]
    assert BODY in str(sent)  # whole, not clipped
    assert any(m.get("content", "").startswith("<compaction-summary>\nSUMMARY") for m in messages)


def test_rewritten_history_sends_the_transcript(monkeypatch, tmp_path):
    provider = _Provider()
    cfg, context, messages = _setup(monkeypatch, tmp_path, provider)
    messages[2] = {**messages[2], "content": "[old tool result cleared]"}
    assert compaction.compacted(_compact(cfg, messages, context))
    (summary,) = provider.summaries
    assert len(summary["messages"]) == 1 and summary["tools"] is None


def test_reuse_off_sends_the_transcript(monkeypatch, tmp_path):
    provider = _Provider()
    cfg, context, messages = _setup(monkeypatch, tmp_path, provider, COMPACTION_REUSE_CACHE=False)
    assert compaction.compacted(_compact(cfg, messages, context))
    (summary,) = provider.summaries
    assert len(summary["messages"]) == 1


def _sent_elsewhere(context, **change):
    """The last request, as if it had gone out with ``change``."""
    cached = context.cached_request
    context.cached_request = replace(cached, request=replace(cached.request, **change))


def test_another_summary_model_sends_the_transcript(monkeypatch, tmp_path):
    provider = _Provider()
    cfg, context, messages = _setup(monkeypatch, tmp_path, provider)
    _sent_elsewhere(context, model="some-other-model")
    assert compaction.compacted(_compact(cfg, messages, context))
    (summary,) = provider.summaries
    assert len(summary["messages"]) == 1


@pytest.mark.parametrize("refusal", [
    "context_length_exceeded", "Conversation roles must alternate user/assistant/user/assistant"])
def test_a_replay_refused_for_its_size_or_shape_falls_back_to_the_transcript(monkeypatch, tmp_path, refusal):
    provider = _Provider(refuse_replay=ai.ProviderAPIError(refusal, provider="openai"))
    cfg, context, messages = _setup(monkeypatch, tmp_path, provider)
    assert compaction.compacted(_compact(cfg, messages, context))
    replay, transcript = provider.summaries
    assert len(replay["messages"]) > 1
    assert len(transcript["messages"]) == 1


def test_a_limited_replay_is_not_followed_by_another_request(monkeypatch, tmp_path):
    provider = _Provider(refuse_replay=ai.ProviderRateLimitError(
        "slow down", http_context=ai.errors.HTTPErrorContext(status_code=429)))
    cfg, context, messages = _setup(monkeypatch, tmp_path, provider, RETRY_COUNT_MAX=0)
    with pytest.raises(ai.ProviderRateLimitError):
        _compact(cfg, messages, context)
    assert len(provider.summaries) == 1


BLANK = compaction_summary._HEADING_LINES


@pytest.mark.parametrize("answer", [
    '{"status": "working", "next": "run the tests"}', "Now I'll run the tests.", BLANK,
    f"Here is the template:\n```markdown\n{BLANK}\n```",
], ids=["agent-json", "agent-text", "blank-headings", "blank-template"])
def test_a_replay_that_fills_no_heading_is_not_the_summary(monkeypatch, tmp_path, answer):
    provider = _Provider(replay_reply=answer)
    cfg, context, messages = _setup(monkeypatch, tmp_path, provider)
    assert compaction.compacted(_compact(cfg, messages, context))
    replay, transcript = provider.summaries
    assert len(replay["messages"]) > 1 and len(transcript["messages"]) == 1
    assert messages[0]["content"].startswith("<compaction-summary>\nSUMMARY")
    assert not any(answer in str(m.get("content", "")) for m in messages)


def test_blank_headings_never_replace_the_history(monkeypatch, tmp_path):
    provider = _Provider()
    cfg, context, messages = _setup(monkeypatch, tmp_path, provider)
    before = list(messages)

    async def blank(**_):
        return reply(text=BLANK)

    monkeypatch.setattr(model_client, "_stream_async", blank)
    with pytest.raises(ValueError):
        _compact(cfg, messages, context)
    assert messages == before


def test_replay_keeps_visible_inline_code(monkeypatch, tmp_path):
    reply = f"{HEADING}\n\n## Next steps\n`<!-- marker -->`"
    provider = _Provider(replay_reply=reply)
    cfg, context, messages = _setup(monkeypatch, tmp_path, provider)
    assert compaction.compacted(_compact(cfg, messages, context))
    (replay,) = provider.summaries
    assert len(replay["messages"]) > 1
    assert any(reply in str(m.get("content", "")) for m in messages)


@pytest.mark.parametrize("answer", [
    reply(("c9", "read", '{"path": "a.py"}'), text="Let me look again."),
    reply(text="  \n"),
    replace(reply(text="half a summ"), finish_reason="incomplete:max_output_tokens",
            incomplete_reason="max_output_tokens"),
], ids=["tool-call", "empty", "cut-short"])
def test_a_replay_answered_with_anything_else_falls_back_to_the_transcript(monkeypatch, tmp_path, answer):
    class Answers(_Provider):
        async def __call__(self, **kwargs):
            result = await super().__call__(**kwargs)
            return answer if self.is_summary(kwargs) and len(kwargs["messages"]) > 1 else result

    provider = Answers()
    cfg, context, messages = _setup(monkeypatch, tmp_path, provider)
    assert compaction.compacted(_compact(cfg, messages, context))
    replay, transcript = provider.summaries
    assert len(replay["messages"]) > 1 and len(transcript["messages"]) == 1
    assert messages[0]["content"].startswith("<compaction-summary>\nSUMMARY")


def test_compaction_forgets_the_request_it_rewrote(monkeypatch, tmp_path):
    provider = _Provider()
    cfg, context, messages = _setup(monkeypatch, tmp_path, provider)
    assert compaction.compacted(_compact(cfg, messages, context))
    assert context.cached_request is None


def test_a_changed_endpoint_key_or_header_sends_the_transcript(monkeypatch, tmp_path):
    for change in ({"base_url": "https://elsewhere.invalid/v1"}, {"api_key": "another-key"},
                   {"headers": {"X-Tenant": "another"}}):
        provider = _Provider()
        cfg, context, messages = _setup(monkeypatch, tmp_path, provider)
        # The last request went to another endpoint, or under another key or header, than one sent now would.
        _sent_elsewhere(context, **change)
        assert compaction.compacted(_compact(cfg, messages, context))
        (summary,) = provider.summaries
        assert len(summary["messages"]) == 1


def test_the_summary_output_cap_stays_under_the_models_output_limit(monkeypatch, tmp_path):
    over = {"COMPACTION_SUMMARY_TOKENS_MAX": 8000, "COMPACTION_SUMMARY_REQUEST_TOKENS_MAX": 8000}
    provider = _Provider()
    cfg, context, messages = _setup(monkeypatch, tmp_path, provider, **over)   # the model's limit here is 4096
    assert compaction.compacted(_compact(cfg, messages, context))
    (replay,) = provider.summaries
    assert replay["params"].output.max_tokens == 4096

    provider = _Provider()
    cfg, context, messages = _setup(monkeypatch, tmp_path, provider, COMPACTION_REUSE_CACHE=False, **over)
    assert compaction.compacted(_compact(cfg, messages, context))
    (transcript,) = provider.summaries
    assert transcript["params"].output.max_tokens == 4096


def test_extra_headers_are_replayed_until_they_change(monkeypatch, tmp_path):
    def after_a_turn(provider):
        cfg = replace(_config(tmp_path, {"COMPACTION_KEEP_RECENT_TOKENS": 10, "COMPACTION_MIN_SAVINGS_TOKENS": 1}),
                      extra_headers={"X-Tenant": "mine"})
        context = ToolContext(cwd=tmp_path)
        monkeypatch.setattr(model_client, "_stream_async", provider)
        messages = _history()
        _turn(cfg, messages, context)
        assert context.cached_request.request.headers["X-Tenant"] == "mine"
        return cfg, context, messages

    provider = _Provider()
    cfg, context, messages = after_a_turn(provider)
    assert compaction.compacted(_compact(cfg, messages, context))
    (summary,) = provider.summaries
    assert len(summary["messages"]) > 1

    provider = _Provider()
    cfg, context, messages = after_a_turn(provider)
    assert compaction.compacted(_compact(replace(cfg, extra_headers={"X-Tenant": "theirs"}), messages, context))
    (summary,) = provider.summaries
    assert len(summary["messages"]) == 1
