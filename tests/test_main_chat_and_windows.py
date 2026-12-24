"""The main chat and the chats in the other windows, side by side on the real
screen: each goes on with its own session, whichever window is shown."""

from __future__ import annotations

import asyncio
from dataclasses import replace

import pytest
from repl_driver import run_on_screen, until
from test_subagent_windows import _worker

from js import display, fset, history_record, memory, runtime, subagent_windows
from js.config import from_env
from js.toolkit import subagents


class Chats:
    """The turns a fake model ran: (agent, session file, the user messages it saw)."""

    def __init__(self) -> None:
        self.turns: list[tuple[str, str, list[str]]] = []
        self.release = asyncio.Event()

    def of(self, agent: str) -> list[list[str]]:
        return [seen for ran, _, seen in self.turns if ran == agent]

    async def turn(self, cfg, system, messages, telemetry, **kwargs) -> None:
        agent = "worker" if cfg.agent_id == "subagents/worker" else "main"
        seen = [str(m["content"]) for m in messages if m["role"] == "user"]
        self.turns.append((agent, str(cfg.session_file), seen))
        if seen[-1] == "start a worker":
            await subagents.task_async(tasks=["look around"], agent_id="subagents/worker", background=True,
                                       context=kwargs["tool_context"])
        elif seen[-1].startswith("look around"):
            await self.release.wait()
        messages.append({"role": "assistant", "content": f"{agent} answer {len(self.of(agent))}"})


@pytest.fixture
def chats(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    _worker(tmp_path)
    chats = Chats()
    monkeypatch.setattr(runtime, "run_turn_async", chats.turn)
    return chats


def _saved(session_file) -> list[str]:
    return [str(m["content"]) for m in memory.load_replay_messages(session_file)]


def test_main_is_saved_and_woken_while_another_window_is_shown(monkeypatch, tmp_path, chats):
    cfg = replace(from_env(), session_file=tmp_path / "session.jsonl")

    async def script(live):
        await live.enter("start a worker")
        await until(lambda: chats.of("worker"), "the worker to start")
        await live.enter("/window 2")
        main, second = (live.windows.view(number) for number in (1, 2))
        chats.release.set()
        await until(lambda: len(chats.of("main")) == 2, "the finished task to wake the main chat")
        await live.idle()
        woken = chats.of("main")[1][-1]
        assert "worker answer 1" in woken  # the note its result rides on
        rule = fset.plain(display.turn_rule()).strip()
        assert fset.plain(main.scrollback.text).count(rule) == 2
        assert rule not in fset.plain(second.scrollback.text)

    state = run_on_screen(monkeypatch, cfg, script)

    saved = _saved(cfg.session_file)
    assert saved == [str(m["content"]) for m in state.messages]
    assert saved[0] == "start a worker" and saved[1] == "main answer 1" and saved[-1] == "main answer 2"
    asked = [m for m in memory.load_replay_messages(cfg.session_file) if m["role"] == "user"]
    assert [history_record.author(m) for m in asked] == [None, "js"]


def test_a_finished_subagent_goes_on_with_its_own_session_also_in_a_reopened_window(monkeypatch, tmp_path, chats):
    cfg = replace(from_env(save_session=True), session_file=tmp_path / "session.jsonl")
    chats.release.set()

    async def script(live):
        async def says(line: str, turns: int) -> subagent_windows.SubagentWindow:
            await live.enter(line)
            window = live.windows.view().owner
            await until(lambda: len(chats.of("worker")) == turns and window.ended_here(), f"the answer to {line}")
            return window

        await live.enter("/window new agent subagents/worker")
        window = await says("look around", 1)
        assert await says("and then", 2) is window
        await live.enter("/window kill")
        assert live.windows.view(2) is None
        await live.enter("/window reopen 1")
        assert await says("once more", 3) is window

    state = run_on_screen(monkeypatch, cfg, script)

    first, then, more = chats.of("worker")
    assert [line.splitlines()[0] for line in more] == ["look around", "and then", "once more"]
    assert len(first) == 1 and len(then) == 2
    [session] = {session for agent, session, _ in chats.turns}
    assert session != str(cfg.session_file)
    assert _saved(session)[1::2] == ["worker answer 1", "worker answer 2", "worker answer 3"]
    assert state.messages == [] and chats.of("main") == []
