import asyncio
import re

import pytest
from scripted_subagents import main_context

from js.toolkit import subagents


async def _model(item, _results):
    if item == "cancel":
        raise asyncio.CancelledError()
    if item == "failure":
        raise ValueError("worker failed")
    return f"completed {item}"


@pytest.mark.parametrize("items", [["cancel"], ["ok", "cancel", "failure"]])
def test_sync_fanout_cancelled_results_match_async(items, monkeypatch, tmp_path):
    context = main_context(monkeypatch, tmp_path, _model)
    assembled = subagents.task(tasks=items, agent_id="do", context=context)
    expected = asyncio.run(subagents.task_async(tasks=items, agent_id="do", context=context))
    assert re.sub(r"\bt\d+", "t", assembled) == re.sub(r"\bt\d+", "t", expected)
    assert "CancelledError" in assembled
    if len(items) > 1:
        # Each result carries the number of its task.
        assert re.findall(r"(\d+)\W+(completed ok|ERROR CancelledError|ERROR ValueError)", assembled) == [
            ("1", "completed ok"), ("2", "ERROR CancelledError"), ("3", "ERROR ValueError")]


@pytest.mark.parametrize("exception", [KeyboardInterrupt, SystemExit])
def test_sync_fanout_control_flow_propagates(exception, monkeypatch, tmp_path):
    async def model(_item, _results):
        raise exception()

    with pytest.raises(exception):
        subagents.task(tasks=["control flow"], agent_id="do", context=main_context(monkeypatch, tmp_path, model))
