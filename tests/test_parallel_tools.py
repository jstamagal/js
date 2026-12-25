"""Read-only calls of one assistant batch run together; a call that writes runs
alone, after every call before it and before every call after it."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest
from turn_driver import config, reply, run as run_turn

from js import paths, result_caps, runtime
from js.toolkit import core as tool_core, fs, patch as patch_tool
from js.toolkit.core import Tool, ToolContext, call_is_read_only
from js.toolkit.registry import ToolRegistry, build_default_registry


class Probe:
    """Counts the calls running at once and remembers the order calls end in."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.running = 0
        self.most = 0
        self.finished: list[str] = []

    def enter(self) -> None:
        with self.lock:
            self.running += 1
            self.most = max(self.most, self.running)

    def leave(self, label: str) -> None:
        with self.lock:
            self.running -= 1
            self.finished.append(label)


def _sleeper_registry(probe: Probe, seconds: float, *, read_only: bool = True) -> ToolRegistry:
    def sleeper(label: str, context: ToolContext | None = None) -> str:
        probe.enter()
        time.sleep(seconds)
        probe.leave(label)
        return f"slept {label}"

    return ToolRegistry((Tool("sleeper", "test", sleeper, {"label": {"type": "string"}},
                              required=("label",), read_only=read_only),), {})


def _calls(*labels: str, name: str = "sleeper") -> list[tuple[str, str, str]]:
    return [(label, name, json.dumps({"label": label})) for label in labels]


def _dispatch(calls, registry, context) -> list[tuple[str, str]]:
    """The (call id, result) of each of ``calls``, made as one batch by the
    model in a turn on PARALLEL_TOOLS_MAX ``context.max_parallel_tools``, in
    the order the turn records them."""
    cfg = config(context.cwd, max_parallel_tools=context.max_parallel_tools)
    with pytest.MonkeyPatch.context() as monkeypatch:
        turn = run_turn(context.cwd, monkeypatch, registry, [calls], cfg=cfg, context=context)
    return [(message["tool_call_id"], message["content"]) for message in turn.messages
            if message.get("role") == "tool"]


def test_three_read_only_calls_that_each_sleep_half_a_second_run_at_once(tmp_path):
    probe = Probe()
    context = ToolContext(cwd=tmp_path, max_parallel_tools=8)

    started = time.perf_counter()
    records = _dispatch(_calls("a", "b", "c"), _sleeper_registry(probe, 0.5), context)
    elapsed = time.perf_counter() - started

    # Three in a row take 1.5 s at least; probe.most is the overlap itself.
    assert elapsed < 1.5
    assert probe.most == 3
    assert [result for _id, result in records] == ["slept a", "slept b", "slept c"]


def test_results_come_back_in_the_model_order_not_the_finish_order(tmp_path):
    probe = Probe()
    finish_first = threading.Event()

    def ordered(label: str, context: ToolContext | None = None) -> str:
        probe.enter()
        if label == "slow":
            assert finish_first.wait(5)
        else:
            finish_first.set()
        probe.leave(label)
        return label.upper()

    registry = ToolRegistry((Tool("sleeper", "test", ordered, {"label": {"type": "string"}},
                                  read_only=True),), {})

    records = _dispatch(_calls("slow", "fast"), registry, ToolContext(cwd=tmp_path, max_parallel_tools=8))

    assert probe.finished == ["fast", "slow"]
    assert records == [("slow", "SLOW"), ("fast", "FAST")]


def test_the_cap_bounds_how_many_read_only_calls_run_at_once(tmp_path):
    probe = Probe()

    _dispatch(_calls(*"abcdef"), _sleeper_registry(probe, 0.1), ToolContext(cwd=tmp_path, max_parallel_tools=2))

    assert probe.most == 2


def test_read_read_patch_read_runs_the_reads_together_and_the_patch_alone(tmp_path):
    target = tmp_path / "notes.txt"
    target.write_text("alpha\nbeta\ngamma\n", encoding="utf-8")
    stock = build_default_registry()
    reads_running = 0
    most_reads = 0
    patch_saw: list[int] = []
    lock = threading.Lock()

    def read(context=None, **kwargs):
        nonlocal reads_running, most_reads
        with lock:
            reads_running += 1
            most_reads = max(most_reads, reads_running)
        try:
            time.sleep(0.2)
            return fs.fs_read(context=context, **kwargs)
        finally:
            with lock:
                reads_running -= 1

    def patch(context=None, **kwargs):
        patch_saw.append(reads_running)
        time.sleep(0.2)
        patch_saw.append(reads_running)
        return patch_tool.patch(context=context, **kwargs)

    registry = ToolRegistry((
        dataclasses.replace(stock.resolve("read"), handler=read),
        dataclasses.replace(stock.resolve("patch"), handler=patch),
    ), {})
    # Three different reads: a turn runs one call of identical repeats.
    def read_args(**window):
        return json.dumps({"file_path": str(target), **window})

    calls = [
        ("r1", "read", read_args()),
        ("r2", "read", read_args(range={"start_line": 1, "end_line": 3})),
        ("p1", "patch", json.dumps({"file_path": str(target), "old_string": "beta", "new_string": "BETA"})),
        ("r3", "read", read_args(range={"start_line": 2, "end_line": 2})),
    ]

    records = _dispatch(calls, registry, ToolContext(cwd=tmp_path, max_parallel_tools=8))

    results = dict(records)
    assert [call_id for call_id, reply in records] == ["r1", "r2", "p1", "r3"]
    assert most_reads == 2
    assert patch_saw == [0, 0]
    assert "BETA" not in results["r1"] and "BETA" not in results["r2"]
    assert not results["p1"].startswith("ERROR")
    assert "BETA" in results["r3"]


def test_concurrent_reads_of_one_file_leave_consistent_coverage(tmp_path):
    target = tmp_path / "long.txt"
    target.write_text("".join(f"line {n}\n" for n in range(1, 81)), encoding="utf-8")
    registry = build_default_registry()
    for _round in range(5):
        context = ToolContext(cwd=tmp_path, max_parallel_tools=8)
        calls = [
            (f"r{start}", "read", json.dumps(
                {"file_path": str(target), "range": {"start_line": start, "end_line": start + 9}}))
            for start in range(1, 81, 10)
        ]

        _dispatch(calls, registry, context)

        path = target.resolve()
        assert context.reads.coverage(path).ranges == [(1, 80)]
        assert context.reads.coverage(path).whole
        assert not patch_tool.patch(file_path=str(target), old_string="line 55\n", new_string="line 55!\n",
                                    context=context).startswith("ERROR")
        assert "line 55!\n" in target.read_text(encoding="utf-8")
        target.write_text("".join(f"line {n}\n" for n in range(1, 81)), encoding="utf-8")


def test_a_clip_of_one_parallel_read_keeps_the_other_reads_coverage(tmp_path, monkeypatch):
    """Two reads of one file run at once and the per-turn cap clips the whole-file
    one. The ranged read's lines stay read; the clipped tail does not."""
    target = tmp_path / "big.txt"
    target.write_text("".join(f"L{n:05d} filler\n" for n in range(1, 3001)), encoding="utf-8")
    messages = [{"role": "user", "content": "read"}]
    context = ToolContext(cwd=tmp_path)
    results = iter([
        reply(
            ("whole", "read", json.dumps({"file_path": str(target)})),
            ("tail", "read", json.dumps({"file_path": str(target), "range": {"start_line": 2990, "end_line": 3000}})),
        ),
        reply(text="done"),
    ])
    monkeypatch.setattr(runtime.model_client, "stream_model_async", lambda **kw: next(results))
    cfg = replace(config(tmp_path), max_tool_result_bytes=0, max_tool_results_per_turn_bytes=8000,
                  max_tool_result_inline_bytes=0, max_read_lines=5000, max_read_bytes=0,
                  max_parallel_tools=8)

    asyncio.run(runtime.run_turn_async(cfg, "system", messages, runtime.Telemetry(None),
                                       tool_registry=build_default_registry(), tool_context=context,
                                       suppress_output=True))

    whole = next(m["content"] for m in messages if m.get("tool_call_id") == "whole")
    assert "PARALLEL_RESULTS_MAX" in whole
    path = target.resolve()
    assert not context.reads.coverage(path).whole
    assert context.reads.require(path, "edit", line_ranges=[(2995, 2995)]) is None
    assert context.reads.require(path, "edit", line_ranges=[(1500, 1500)]) is not None
    assert context.reads.require(path, "edit", line_ranges=[(1, 1)]) is None


def test_cancel_mid_batch_keeps_finished_results_and_starts_nothing_new(tmp_path, monkeypatch):
    messages = [{"role": "user", "content": "run"}]
    ran: list[int] = []
    both_running = threading.Barrier(3)
    release = threading.Event()

    def look(n: int, context=None) -> str:
        ran.append(n)
        if n in (1, 2):
            both_running.wait(3)
            assert release.wait(3)
        return f"look {n}"

    def change(n: int, context=None) -> str:
        ran.append(n)
        return f"change {n}"

    registry = ToolRegistry((
        Tool("look", "test", look, {"n": {"type": "integer"}}, read_only=True),
        Tool("change", "test", change, {"n": {"type": "integer"}}),
    ), {})
    monkeypatch.setattr(runtime.model_client, "stream_model_async", lambda **kw: reply(
        ("c1", "look", '{"n":1}'), ("c2", "look", '{"n":2}'), ("c3", "look", '{"n":3}'),
        ("c4", "change", '{"n":4}')))
    cfg = replace(config(tmp_path), max_parallel_tools=2)

    async def run():
        job = asyncio.create_task(runtime.run_turn_async(
            cfg, "system", messages, runtime.Telemetry(None),
            tool_registry=registry, tool_context=ToolContext(cwd=tmp_path), suppress_output=True))
        await asyncio.get_running_loop().run_in_executor(None, both_running.wait, 3)
        job.cancel()
        # The loop keeps running while the cancelled batch drains.
        ticks = 0
        timer = threading.Timer(0.1, release.set)
        timer.start()
        while not job.done():
            ticks += 1
            await asyncio.sleep(0.005)
        timer.join()
        with pytest.raises(asyncio.CancelledError):
            await job
        assert ticks > 5

    asyncio.run(run())
    assert sorted(ran) == [1, 2]
    answered = {m["tool_call_id"]: m["content"] for m in messages if m["role"] == "tool"}
    assert answered == {"c1": "look 1", "c2": "look 2"}


def test_which_calls_are_read_only():
    registry = build_default_registry()

    def ro(name: str, **args) -> bool:
        return call_is_read_only(registry.resolve(name), args)

    for name in ("read", "fs_search", "skill", "docs_search", "serper_search"):
        assert ro(name), name
    assert ro("fetch", url="https://example.com")
    assert ro("fetch", url="https://example.com", method="head")
    assert not ro("fetch", url="https://example.com", method="POST")
    assert not ro("fetch", url="https://example.com", save="page.html")
    assert ro("browse", url="https://example.com")
    assert not ro("browse", url="https://example.com", screenshot="shot.png")
    for name in ("write", "patch", "remove", "shell", "kernel", "terminal_session",
                 "terminal_snapshot", "toolbox", "task", "browser_probe"):
        assert not ro(name), name


def test_a_call_id_scopes_read_coverage_to_its_call(tmp_path):
    target = tmp_path / "f.txt"
    target.write_text("".join(f"row {n}\n" for n in range(1, 21)), encoding="utf-8")
    context = ToolContext(cwd=tmp_path)
    with tool_core.call_scope("one"):
        first = fs.fs_read(file_path=str(target), start_line=1, end_line=5, context=context)
    with tool_core.call_scope("two"):
        second = fs.fs_read(file_path=str(target), context=context)

    context.reads.narrow_to_delivered(target.resolve(), second, second.split("\n", 3)[0], "two")

    assert "row 5" in first
    assert context.reads.coverage(target.resolve()).ranges == [(1, 5)]
    assert not context.reads.coverage(target.resolve()).whole


def test_a_read_clipped_inside_its_first_line_leaves_that_line_unread(tmp_path):
    target = tmp_path / "f.txt"
    target.write_text("a" * 5000 + "\nb\n", encoding="utf-8")
    context = ToolContext(cwd=tmp_path, file_require_read=True)
    with tool_core.call_scope("one"):
        shown = fs.fs_read(file_path=str(target), context=context)

    context.reads.narrow_to_delivered(target.resolve(), shown, shown[:100] + "...", "one")

    assert context.reads.require(target.resolve(), "edit", line_ranges=[(1, 1)]) is not None
    assert context.reads.coverage(target.resolve()).ranges == []


def test_spilled_parallel_results_are_whole(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "tool_results_dir", lambda: tmp_path / "spill")
    text = "".join(f"{n:06d}\n" for n in range(20000))

    notices = []

    def spill() -> None:
        notices.append(result_caps.spill_oversized_result(text, 1000))

    threads = [threading.Thread(target=spill) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    files = list(Path(tmp_path / "spill").iterdir())
    assert len(files) == 1
    assert files[0].read_text(encoding="utf-8") == text
    assert len(set(notices)) == 1
