"""Many agents share the REPL's loop and interpreter: work nobody looks at is
not done, and no agent waits for another's disk or drawing."""

from __future__ import annotations

import asyncio
import errno
import threading
from types import SimpleNamespace

import pytest
from repl_driver import pane_on

from js import (
    console,
    demo,
    output,
    runtime,
    screen,
    screen_scrollback,
    session_store,
    subagent_windows,
    swarm,
    tool_display,
)
from js.control_sequences import SGR
from js.toolkit import ToolContext

LONG = "\n".join(f"{n}\tvalue_{n} = {n}" for n in range(1, 401))


def _reads(scrollback, results: list[str], monkeypatch) -> list[int]:
    """Trace a `read` call for each of ``results``, a screen's way; the level
    of each exchange drawn, as it is drawn."""
    levels: list[int] = []
    draw = tool_display.render_exchange

    def counted(*args, **kwargs):
        levels.append(kwargs["level"])
        return draw(*args, **kwargs)

    monkeypatch.setattr(tool_display, "render_exchange", counted)

    telemetry = runtime.Telemetry(None)
    telemetry.pane = pane_on(scrollback)
    context = ToolContext(cwd="/tmp")
    context.config = SimpleNamespace(settings={"TOOLS_DISPLAY": 1})
    for n, result in enumerate(results):
        args = {"file_path": f"/tmp/f{n}.py"}
        opened = console.trace_call(telemetry, context, "read", args)
        console.trace_result(telemetry, context, "read", result, args=args, exchange=opened)
        console.settle_tool_trace(telemetry)
    return levels


def _shown(scrollback) -> str:
    scrollback.flush()
    return SGR.sub("", scrollback.text)


def test_a_long_result_is_drawn_whole_once_and_only_when_unfolded(monkeypatch):
    scrollback = screen_scrollback.Scrollback()
    levels = _reads(scrollback, [LONG], monkeypatch)
    assert 3 not in levels
    assert "value_400" not in _shown(scrollback)

    assert scrollback.toggle_all(False)
    assert "value_1 " in _shown(scrollback) and "value_400" in _shown(scrollback)
    scrollback.toggle_all(True)
    assert "value_400" not in _shown(scrollback)
    scrollback.toggle_all(False)
    assert "value_400" in _shown(scrollback)
    assert levels.count(3) == 1


def test_unfolding_every_block_leaves_the_loop_its_turns(monkeypatch):
    monkeypatch.setattr(screen_scrollback, "UNFOLD_S", 0.0)
    scrollback = screen_scrollback.Scrollback()
    levels = _reads(scrollback, [LONG] * 5, monkeypatch)

    async def unfold() -> list[int]:
        scrollback.toggle_all(False)
        drawn = []
        for _ in range(200):
            drawn.append(levels.count(3))
            if drawn[-1] == 5:
                break
            await asyncio.sleep(0)
        return drawn

    drawn = asyncio.run(unfold())
    assert drawn[0] < 5 and drawn[-1] == 5
    assert _shown(scrollback).count("value_400") == 5


def test_folding_again_stops_an_unfold_still_under_way(monkeypatch):
    monkeypatch.setattr(screen_scrollback, "UNFOLD_S", 0.0)
    scrollback = screen_scrollback.Scrollback()
    _reads(scrollback, [LONG] * 5, monkeypatch)

    async def unfold_then_fold() -> None:
        scrollback.toggle_all()
        scrollback.toggle_all()
        await asyncio.sleep(0.05)

    asyncio.run(unfold_then_fold())
    assert "value_400" not in _shown(scrollback)


def test_a_window_draws_while_another_holds_its_output():
    loop = asyncio.new_event_loop()
    try:
        windows = screen.Windows()
        windows.set_main(screen_scrollback.Scrollback())
        owner = subagent_windows.SubagentWindows(windows, SimpleNamespace(loop=loop))
        owner.attach(demo.Unseen(80))
        first, second = (subagent_windows.SubagentWindow(owner, windows.open(), None).telemetry(None)
                         for _ in range(2))
        done = threading.Event()

        def draw() -> None:
            console.settle_tool_trace(second)
            done.set()

        with output.lock_of(first):
            thread = threading.Thread(target=draw)
            thread.start()
            assert done.wait(5)
        thread.join()
    finally:
        loop.close()


def test_a_save_does_not_wait_for_the_disk(tmp_path, monkeypatch):
    syncing, release = threading.Event(), threading.Event()

    def slow_sync(_fd: int) -> None:
        syncing.set()
        assert release.wait(10)

    monkeypatch.setattr(session_store.os, "fsync", slow_sync)
    chat = tmp_path / "a" / "session.jsonl"
    session_store.append(chat, {"role": "user"})
    try:
        assert syncing.wait(5)
        saved = threading.Thread(target=session_store.append, args=(chat, {"role": "assistant"}))
        saved.start()
        saved.join(5)
        assert not saved.is_alive()
        assert len(chat.read_text().splitlines()) == 2
    finally:
        release.set()
        session_store._disk.submit(lambda: None).result(10)


def test_a_failed_disk_sync_is_raised_by_the_next_save(tmp_path, monkeypatch):
    def broken(_fd: int) -> None:
        raise OSError(errno.EIO, "disk gone")

    chat = tmp_path / "a" / "session.jsonl"
    with monkeypatch.context() as patched:
        patched.setattr(session_store.os, "fsync", broken)
        session_store.append(chat, {"role": "user"})
        session_store._disk.submit(lambda: None).result(10)
    with pytest.raises(OSError, match="disk gone"):
        session_store.append(chat, {"role": "assistant"})
    session_store.append(chat, {"role": "assistant"})
    assert len(chat.read_text().splitlines()) == 2


def test_a_waiting_message_is_read_from_disk_once_and_handed_over_once(tmp_path, monkeypatch):
    room = swarm.Room(tmp_path / "room")
    agent = room.join("a1")
    room.join("a2")
    room.send("a2", "a1", "hello")
    loads = []
    load = swarm.Msg.loads
    monkeypatch.setattr(swarm.Msg, "loads", classmethod(lambda _cls, text: loads.append(text) or load(text)))
    assert [m.body for m in agent.peek()] == ["hello"]
    assert [m.body for m in agent.peek()] == ["hello"]
    assert len(loads) == 1
    other = swarm.Inbox(room, "a1")
    assert [m.body for m in other.drain()] == ["hello"]
    assert agent.drain() == []
