"""What the model receives as a tool call's result, through `runtime.run_turn_async`.

A tool runs one of three ways: a sync handler on a worker thread, an async
handler on the loop, or a fan-out handler (task / named agent) awaited on the
loop. Each case below runs once per way.
"""

from __future__ import annotations

import pytest
from turn_driver import config, run

from js import snippets, tool_calls
from js.text_bytes import byte_size
from js.toolkit import subagents
from js.toolkit.core import Tool
from js.toolkit.registry import ToolRegistry

KINDS = ("sync", "async", "fan_out")
# The steer below is written against a limit of three.
SETTINGS = {"TOOL_ERRORS_MAX": 3}
CAP = 300


def _behave(mode: str) -> str:
    if mode == "raise":
        raise ValueError("boom")
    if mode == "error":
        return "ERROR: probe failed on /tmp/x at line 3"
    if mode == "big":
        return "x" * 2000
    if mode == "big_error":
        return "ERROR: " + "y" * 2000
    return "fine"


def _registry(kind: str, monkeypatch, ran: list[str]) -> ToolRegistry:
    def sync_probe(mode: str = "ok") -> str:
        ran.append(mode)
        return _behave(mode)

    async def async_probe(mode: str = "ok") -> str:
        ran.append(mode)
        return _behave(mode)

    params = {"mode": {"type": "string"}}
    if kind == "async":
        return ToolRegistry((Tool("probe", "Probe.", async_probe, params),), {})
    if kind == "fan_out":
        sync_probe._js_fan_out = True

        async def dispatch_fan_out(tool, args, context):
            return tool.handler(**args)

        monkeypatch.setattr(subagents, "dispatch_fan_out_async", dispatch_fan_out)
    return ToolRegistry((Tool("probe", "Probe.", sync_probe, params),), {})


def _run(tmp_path, monkeypatch, registry: ToolRegistry, batches: list[list[tuple[str, str, str]]],
         cfg=None) -> tuple[list[dict[str, object]], list[dict]]:
    """Run one turn whose model makes ``batches`` of calls, then answers.
    Returns, per batch, the results the next model call received by call id,
    and the turn's history."""
    turn = run(tmp_path, monkeypatch, registry, batches, cfg=cfg or config(tmp_path, settings=SETTINGS))
    return turn.received_results(), turn.messages


def _one(tmp_path, monkeypatch, kind: str, args: str, cfg=None) -> tuple[str, list[str]]:
    ran: list[str] = []
    received, _ = _run(tmp_path, monkeypatch, _registry(kind, monkeypatch, ran),
                       [[("c1", "probe", args)]], cfg)
    return received[0]["c1"], ran


@pytest.mark.parametrize("kind", KINDS)
def test_a_successful_call_reaches_the_model_unchanged(tmp_path, monkeypatch, kind):
    result, ran = _one(tmp_path, monkeypatch, kind, '{"mode":"ok"}')
    assert ran == ["ok"]
    assert result == "fine"


@pytest.mark.parametrize("kind", KINDS)
def test_a_tool_that_raises_reaches_the_model_as_a_tracked_error(tmp_path, monkeypatch, kind):
    result, ran = _one(tmp_path, monkeypatch, kind, '{"mode":"raise"}')
    assert ran == ["raise"]
    assert result.startswith("ERROR")
    assert "ValueError: boom" in result


@pytest.mark.parametrize("kind", KINDS)
def test_an_error_result_reaches_the_model_as_it_is(tmp_path, monkeypatch, kind):
    result, _ = _one(tmp_path, monkeypatch, kind, '{"mode":"error"}')
    assert result == _behave("error")


@pytest.mark.parametrize("kind", KINDS)
def test_malformed_arguments_are_a_tracked_error_and_the_tool_never_runs(tmp_path, monkeypatch, kind):
    result, ran = _one(tmp_path, monkeypatch, kind, "not json")
    assert ran == []
    assert result.startswith("ERROR")


def test_an_unknown_tool_is_an_error_the_tracker_does_not_count(tmp_path, monkeypatch):
    ran: list[str] = []
    batches = [[(f"c{n}", "nope", "{}")] for n in range(1, 5)]
    _, messages = _run(tmp_path, monkeypatch, _registry("sync", monkeypatch, ran), batches)
    results = [message["content"] for message in messages if message["role"] == "tool"]
    assert ran == []
    assert len(results) == 4
    assert all(result.startswith("ERROR") for result in results)
    assert not any(message.get("steered") for message in messages)


@pytest.mark.parametrize("kind", KINDS)
def test_an_oversized_result_is_cut_to_the_result_cap(tmp_path, monkeypatch, kind):
    cfg = config(tmp_path, max_tool_result_bytes=CAP)
    result, _ = _one(tmp_path, monkeypatch, kind, '{"mode":"big"}', cfg)
    assert result.startswith("x" * 100)
    assert byte_size(result) <= CAP


@pytest.mark.parametrize("kind", KINDS)
def test_an_oversized_error_is_counted_whole_then_cut_to_the_result_cap(tmp_path, monkeypatch, kind):
    cfg = config(tmp_path, max_tool_result_bytes=CAP)
    result, _ = _one(tmp_path, monkeypatch, kind, '{"mode":"big_error"}', cfg)
    assert result.startswith("ERROR: " + "y" * 100)
    assert byte_size(result) <= CAP


@pytest.mark.parametrize("kind", KINDS)
def test_a_repeated_error_steers_once_and_never_ends_the_turn(tmp_path, monkeypatch, kind):
    ran: list[str] = []
    batches = [[(f"c{n}", "probe", '{"mode":"error"}')] for n in range(1, 7)]
    received, messages = _run(tmp_path, monkeypatch, _registry(kind, monkeypatch, ran), batches)
    assert len(ran) == 6
    results = {message["tool_call_id"]: message["content"] for message in messages if message["role"] == "tool"}
    assert all(result.startswith(_behave("error")) for result in results.values())
    # The model received each result before its next call.
    assert all(received[n][f"c{n + 1}"] == results[f"c{n + 1}"] for n in range(6))
    steered = [index for index, message in enumerate(messages) if message.get("steered")]
    assert len(steered) == 1
    # The steer follows the third result and precedes the fourth call.
    assert messages[steered[0] - 1]["tool_call_id"] == "c3"
    assert messages[steered[0] + 1].get("tool_calls")[0]["id"] == "c4"
    assert messages[-1] == {"role": "assistant", "content": "done"}
    assert [message.get("author") for message in messages if message["role"] == "user"] == [None, "js"]


@pytest.mark.parametrize("kind", KINDS)
def test_the_same_call_made_again_and_again_is_told_so_and_still_runs(tmp_path, monkeypatch, kind):
    monkeypatch.setattr(tool_calls, "REPEAT_REMINDED_AT", {3, 5})
    ran: list[str] = []
    same = [[(f"c{n}", "probe", '{"mode": "ok"}' if n % 2 else '{"mode":"ok"}')] for n in range(1, 10)]
    batches = [*same[:4], [("other", "probe", '{"mode":"other"}')], *same[4:]]
    _, messages = _run(tmp_path, monkeypatch, _registry(kind, monkeypatch, ran), batches)
    assert len(ran) == 10
    results = {message["tool_call_id"]: message["content"] for message in messages if message["role"] == "tool"}
    told = [call_id for call_id, result in results.items() if result != "fine"]
    # A different call starts the run over: c5 is the first again.
    assert told == ["c3", "c7", "c9"]
    for call_id, count in (("c3", 3), ("c7", 3), ("c9", 5)):
        assert results[call_id].startswith("fine")
        assert snippets.render("repeated-tool-call", TOOL="probe", COUNT=count) in results[call_id]
    assert messages[-1] == {"role": "assistant", "content": "done"}


def test_a_run_of_one_call_is_told_at_three_five_and_eight(monkeypatch):
    monkeypatch.setattr(tool_calls, "REPEAT_REMINDED_AT", {3, 5, 8})
    repeats = tool_calls.RepeatedCalls()
    told = [n for n in range(1, 13) if repeats.reminder("read", '{"path": "a", "n": 1}' if n % 2 else '{"n":1,"path":"a"}')]
    assert told == [3, 5, 8]
    assert repeats.reminder("read", '{"path": "b"}') is None and repeats.count == 1
    assert repeats.reminder("shell", '{"path": "b"}') is None and repeats.count == 1
