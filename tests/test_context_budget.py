from __future__ import annotations

from types import SimpleNamespace

from turn_driver import reply

from js import context_budget, context_window, model_metadata


def test_token_state_prefers_provider_usage_and_estimates_only_delta():
    state = context_budget.TokenState(chars_per_token=4.0)
    messages = [
        {"role": "user", "content": "old question"},
        {"role": "assistant", "content": "old answer"},
    ]
    tools = [
        {
            "type": "function",
            "function": {
                "name": "read",
                "description": "read a file",
                "parameters": {"type": "object"},
            },
        }
    ]
    state.record_provider_usage(
        SimpleNamespace(
            input_tokens=100,
            output_tokens=20,
            cache_read_tokens=7,
            cache_write_tokens=3,
        ),
        messages=messages,
        system="system",
        tools=tools,
    )

    delta = {"role": "user", "content": "new " * 80}
    current, used_provider = state.current_context_tokens(
        system="system",
        messages=[*messages, delta],
        tools=tools,
    )

    assert used_provider is True
    assert current == 120 + context_budget.estimate_message_tokens(delta)


def test_cached_prompt_is_counted_once_against_128k_window():
    from ai.types.usage import Usage

    messages = [{"role": "user", "content": "active task"}]
    state = context_budget.TokenState()
    usage = Usage(input_tokens=64000, cache_read_tokens=63000, output_tokens=500)
    state.record_provider_usage(usage, messages=messages)
    assert state.anchor.usage.total_tokens == usage.total_tokens == 64500
    assert state.current_context_tokens(messages=messages) == (64500, True)


def test_a_hosted_provider_context_window_comes_from_the_model_catalog(monkeypatch):

    monkeypatch.setattr(model_metadata, "context_window", lambda *args: 1_050_000)

    assert context_window.resolve_context_window("gpt-5.6-sol", "openai", None) == 1_050_000


def test_concurrent_turns_keep_their_own_overflow_window(tmp_path, monkeypatch):
    import asyncio

    from ai.types.usage import Usage
    from turn_driver import config

    from js import model_client, runtime
    from js.toolkit import ToolContext
    from js.toolkit.registry import ToolRegistry
    from js.turn_budget import TurnBudget

    recovered = []

    async def recover(self, error, **kwargs):
        recovered.append(error.context_window)
        return False

    monkeypatch.setattr(TurnBudget, "recover_overflow", recover)
    monkeypatch.setattr(model_metadata, "resolve_max_output", lambda *args: 10)

    async def drive():
        waiting = asyncio.Event()
        other_finished = asyncio.Event()

        async def stream(**kwargs):
            small = kwargs["messages"][-1].parts[0].text == "small"
            if small:
                waiting.set()
                await other_finished.wait()
            return reply(text="done", usage=Usage(input_tokens=1500 if small else 10, output_tokens=1))

        monkeypatch.setattr(model_client, "stream_model_async", stream)

        async def turn(name, window):
            cfg = config(tmp_path / name, {
                "CONTEXT_SIZE_PER_MODEL": {"offline-test": window},
            })
            await runtime.run_turn_async(
                cfg, "SYSTEM", [{"role": "user", "content": name}], runtime.Telemetry(None),
                tool_registry=ToolRegistry((), {}), tool_context=ToolContext(cwd=tmp_path),
                suppress_output=True,
            )

        first = asyncio.create_task(turn("small", 1000))
        try:
            await waiting.wait()
            await turn("large", 10000)
        finally:
            other_finished.set()
            await first

    asyncio.run(drive())
    assert recovered == [1000]


def test_signed_reasoning_payload_counts_toward_the_estimate():
    plain = {"role": "assistant", "content": "ok", "reasoning_content": "thought"}
    signed = {**plain, "reasoning_parts": [
        {"text": "thought", "provider_metadata": {"openai": {"encrypted_content": "x" * 4000}}},
    ]}

    grown = context_budget.estimate_message_tokens(signed) - context_budget.estimate_message_tokens(plain)
    assert grown >= 1000


def test_non_ascii_word_characters_are_counted():
    """CJK and accented letters are counted as word characters."""
    japanese = "日本語のテキスト" * 100      # 800 chars
    assert context_budget.estimate_text_tokens(japanese) >= 400   # was 200 (chars/4 floor)
    assert context_budget.estimate_text_tokens("é" * 400) >= 200  # was 100
    assert context_budget.estimate_text_tokens("Привет мир " * 40) > 110  # was the floor, 110


def test_ascii_estimates_do_not_move():
    for text, expected in (("hello world " * 50, 150), ('{"a":1}' * 100, 700), ("x = foo(bar, baz)\n" * 30, 240)):
        assert context_budget.estimate_text_tokens(text) == expected, text


def test_each_distinct_text_is_counted_once_however_many_histories_are_estimated(monkeypatch):
    counted: list[str] = []
    count = context_budget._count_str
    monkeypatch.setattr(context_budget, "_ESTIMATED", {})
    monkeypatch.setattr(context_budget, "_count_str", lambda s, ratio: counted.append(s) or count(s, ratio))
    histories = [[{"role": "tool", "content": f"agent {a} result {i} " * 20} for i in range(100)] for a in range(16)]

    first = [context_budget.estimate_messages_tokens(history) for history in histories]
    contents = len(counted)
    again = [context_budget.estimate_messages_tokens(history) for history in histories]

    assert again == first
    assert len(counted) == contents
    assert contents >= 16 * 100


def test_a_reply_leaves_the_context_at_the_providers_count_or_else_the_estimate():
    state = context_budget.TokenState()
    messages = [{"role": "user", "content": "one two"}, {"role": "assistant", "content": "three"}]
    request = {"messages": messages, "system": "be brief", "tools": None}
    for usage in (SimpleNamespace(input_tokens=700, output_tokens=30), None):
        held = state.record_provider_usage(usage, **request)
        assert (held, usage is not None) == state.current_context_tokens(**request)
        assert held == (730 if usage else state.estimate(messages) + context_budget.estimate_system_tokens("be brief"))


def test_a_resting_chat_counts_on_from_the_providers_figure_when_it_wakes():
    history = [{"role": "user", "content": "go " * 50}, {"role": "assistant", "content": "done"}]
    state = context_budget.TokenState()
    state.record_provider_usage(SimpleNamespace(input_tokens=900, output_tokens=5), messages=history)
    state.rest()
    read_again = [dict(message) for message in history]
    assert state.current_context_tokens(messages=read_again) == (905, True)

    state.rest()
    assert state.current_context_tokens(messages=[read_again[1]])[1] is False
