"""Provider cache-write accounting anchors the full prompt, not just fresh input."""

import pytest
from ai.types.usage import Usage

from js.context_budget import TokenState, usage_from_provider


@pytest.mark.parametrize("fresh", [0, 1200])
def test_anthropic_cold_cache_counts_write_tokens_in_context(fresh):
    usage = Usage(input_tokens=fresh, cache_write_tokens=150000, output_tokens=300,
                  raw={"cache_creation_input_tokens": 150000})
    messages = [{"role": "user", "content": "task"}]
    state = TokenState()
    state.record_provider_usage(usage, messages=messages)

    assert state.anchor.usage.input_tokens == fresh + 150000
    assert state.anchor.usage.cache_write_tokens == 150000
    assert state.current_context_tokens(messages=messages) == (fresh + 150300, True)


def test_anthropic_warm_cache_does_not_double_count_read_tokens():
    usage = Usage(input_tokens=151200, cache_read_tokens=150000,
                  cache_write_tokens=200, output_tokens=300,
                  raw={"cache_creation_input_tokens": 200, "cache_read_input_tokens": 150000})
    normalized = usage_from_provider(usage)
    assert normalized.input_tokens == 151400
    assert normalized.cache_read_tokens == 150000
    assert normalized.cache_write_tokens == 200
    assert normalized.total_tokens == 151700
    assert usage_from_provider(normalized) == normalized


@pytest.mark.parametrize("details", ["input_tokens_details", "prompt_tokens_details"])
def test_openai_cache_writes_are_read_from_the_raw_usage(details):
    usage = Usage(input_tokens=10000, cache_read_tokens=6000, output_tokens=100, raw={details: {
        "cache_write_tokens": 3000, "cache_write_tokens_details": {"ttl_30m_tokens": 1000, "ttl_12h_tokens": 2000}}})
    counted = usage_from_provider(usage)
    assert (counted.input_tokens, counted.cache_write_tokens, counted.long_writes[0]) == (10000, 3000, 2000)


def test_counts_a_server_gives_beside_the_total_are_added_to_it():
    cached = usage_from_provider(Usage(input_tokens=1000, cache_read_tokens=6000, output_tokens=5))
    assert cached.input_tokens == 7000
    # xAI's chat completions: completion_tokens leaves the reasoning out.
    xai = Usage(input_tokens=1000, output_tokens=150, reasoning_tokens=100, raw={"total_tokens": 1250})
    assert usage_from_provider(xai).output_tokens == 250


@pytest.mark.parametrize("raw", [None, {}, {"prompt_tokens": 151200}])
def test_inclusive_sdk_input_does_not_add_cache_writes_again(raw):
    usage = Usage(input_tokens=151200, cache_read_tokens=100000,
                  cache_write_tokens=50000, output_tokens=300, raw=raw)
    normalized = usage_from_provider(usage)
    assert normalized.input_tokens == 151200
    assert normalized.total_tokens == 151500
