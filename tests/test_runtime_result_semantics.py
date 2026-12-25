"""Content-bearing tool results retain value semantics through runtime limits."""

import copy

import pytest

from js import paths, result_caps, tool_errors
from js.toolkit.core import Output, ToolContext
from js.toolkit.results import result_text


@pytest.mark.parametrize("content", ["ERROR disk full\nsecond line", "  ERROR is a log entry"])
def test_output_content_is_not_an_error(content):
    result = Output(content)
    tracker = tool_errors.ToolErrorTracker(limit=2)
    tracker.record("read", "ERROR: missing file")
    for _ in range(3):
        assert tracker.record("read", result) is result
    assert not tracker.errors
    assert result_text(result, screen=True) == (content, False)
    assert result_text(result) == (content, False)


@pytest.mark.parametrize("cap", [0, 40])
def test_output_semantics_survive_result_caps(cap):
    result = Output("ERROR " + "log line\n" * 100)
    capped = result_caps.cap_result(result, cap, ToolContext(max_tool_result_inline_bytes=0))
    assert isinstance(capped, Output)
    assert not result_text(capped, screen=True)[1]
    batch = result_caps.cap_batch_results([result], 40)
    assert isinstance(batch[0], Output)
    tracker = tool_errors.ToolErrorTracker(limit=1)
    tracker.record("read", batch[0])
    assert not tracker.errors


@pytest.mark.parametrize("content", ["ERROR " + "line\n" * 1000, "ERROR \udc80 malformed log"])
def test_output_semantics_survive_spill_and_sanitizing(content, tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "tool_results_dir", lambda *_: tmp_path)
    capped = result_caps.cap_result(Output(content), 2000, ToolContext(max_tool_result_inline_bytes=1000, chat_dir=tmp_path))
    assert isinstance(capped, Output)
    assert not result_text(capped, screen=True)[1]
    tracker = tool_errors.ToolErrorTracker(limit=1)
    assert tracker.record("read", capped) is capped
    assert not tracker.errors


@pytest.mark.parametrize("is_content", [False, True])
def test_batch_cap_keeps_spill_pointer(is_content, tmp_path, monkeypatch):
    raw = "ERROR log entry\n" * 10000
    if is_content:
        raw = Output(raw)
    monkeypatch.setattr(paths, "tool_results_dir", lambda *_: tmp_path)
    spilled = result_caps.cap_result(raw, 200000, ToolContext(max_tool_result_inline_bytes=51200, chat_dir=tmp_path))
    capped = result_caps.cap_batch_results([spilled] * 8, 200000)
    for result in capped:
        assert len(result.encode()) <= 25000
        assert str(next(tmp_path.glob("result-*.txt"))) in result
        assert '"start_byte": 0' in result
        assert isinstance(result, Output) is is_content


def test_per_result_cap_keeps_spill_pointer(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "tool_results_dir", lambda *_: tmp_path)
    capped = result_caps.cap_result("line\n" * 1000, 400,
                                    ToolContext(max_tool_result_inline_bytes=1000, chat_dir=tmp_path))
    assert len(capped.encode()) <= 400
    assert str(next(tmp_path.glob("result-*.txt"))) in capped
    assert '"start_byte": 0' in capped


@pytest.mark.parametrize("budget", [1, 20, 200, 400, 800])
def test_repeated_spill_caps_keep_pointer_even_under_tiny_budget(budget, tmp_path):
    spilled = result_caps.spill_oversized_result(Output("ERROR é\n" * 1000), 1000, spill_dir=tmp_path)
    first = result_caps.cap_batch_results([spilled], budget)[0]
    second = result_caps.cap_batch_results([first], max(1, budget // 2))[0]
    path = str(next(tmp_path.glob("result-*.txt")))
    assert path in first and path in second
    if first != spilled:
        assert '"start_byte": 0' in first
    assert '"start_byte": 0' in second
    # When the allowance can fit the pointer, preview + notice stays bounded.
    if budget >= len(spilled.restart_notice.encode()):
        assert len(first.encode()) <= budget
    assert isinstance(first, Output)
    assert isinstance(second, Output)


@pytest.mark.parametrize("result", [Output("ERROR é\n" * 1000), "plain text\n" * 1000])
def test_a_spilled_result_survives_a_copy_of_the_history(result, tmp_path):
    spilled = result_caps.spill_oversized_result(result, 1000, spill_dir=tmp_path)
    [copied] = copy.deepcopy([spilled])
    assert copied == spilled
    assert copied.restart_notice == spilled.restart_notice
    assert type(copied) is type(spilled)


def test_actual_error_still_counts():
    tracker = tool_errors.ToolErrorTracker(limit=1)
    tracker.record("read", "ERROR: missing file")
    assert tracker.steer_due() == [("read", 1)]
    assert result_text("ERROR: missing file", screen=True)[1]
    assert result_text("ERROR: missing file")[1]
