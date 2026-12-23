"""/copy, /view and /stats typed in a subagent's window are about its chat."""

from __future__ import annotations

import pytest
from repl_driver import output_of, run_async, settled
from test_subagent_windows import _until, _worker

from js import messages as msgs, runtime, screen, supervisor
from js.config import from_env
from js.toolkit import task_jobs


@pytest.fixture
def chats(monkeypatch, tmp_path):
    """`chats(script)` runs ``script(enter, view, window)`` in a REPL whose main
    chat answered "main answer" and whose window 2 answered "worker answer",
    typed into from window 2; ``view(number)`` shows a window."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("JS_MODEL", "main-model")
    monkeypatch.setattr(task_jobs, "_JOBS", {})
    _worker(tmp_path)

    async def turn(cfg, system, messages, *args, **kwargs):
        who = "worker" if cfg.agent_id == "subagents/worker" else "main"
        messages.append({"role": "assistant", "content": f"{who} answer"})

    monkeypatch.setattr(runtime, "run_turn_async", turn)

    def run(script):
        parts = {}

        async def lines(enter):
            windows = parts["windows"]
            await enter("hello main")
            await _until(lambda: not supervisor.get_current().turn_active())
            await enter("/window new agent subagents/worker")
            window = windows.view().owner
            await script(enter, windows, window)

        run_async(monkeypatch, from_env(save_session=True), lines, screen_parts=parts)

    return run


def test_copy_takes_the_answer_of_the_window_it_is_typed_in(chats, tmp_path):
    clipboard = tmp_path / "clipboard"

    async def script(enter, windows, window):
        await enter(f"/set COPY_COMMAND tee {clipboard}")
        await enter("/copy")
        await settled()
        assert not clipboard.exists()
        assert msgs.COPY_NOTHING.words(n=1) in window.scrollback.text
        await enter("hello worker")
        await _until(window.ended_here)
        await enter("/copy")
        assert clipboard.read_text(encoding="utf-8") == "worker answer\n"
        await enter("/window 1")
        await enter("/copy")
        assert clipboard.read_text(encoding="utf-8") == "main answer\n"

    chats(script)


def test_view_opens_the_answer_of_the_window_it_is_typed_in(chats, monkeypatch):
    viewed = []

    async def editor(argv):
        with open(argv[-1], encoding="utf-8") as file:
            viewed.append(file.read())

    monkeypatch.setattr(screen.InputEditor, "run", staticmethod(editor))

    async def script(enter, windows, window):
        await enter("hello worker")
        await _until(window.ended_here)
        await enter("/view")
        await enter("/window 1")
        await enter("/view")

    chats(script)

    assert viewed == ["worker answer\n", "main answer\n"]


def test_stats_count_the_chat_of_the_window_they_are_typed_in(chats, capsys):
    def in_context(count):
        return msgs.TURNS_COUNT.words(messages=msgs.plural(count, "message"))

    async def script(enter, windows, window):
        await enter("/stats")
        await settled()
        assert in_context(0) in window.scrollback.text
        for _ in range(2):
            await enter("hello worker")
            await _until(window.ended_here)
        await enter("/stats")
        await settled()
        assert in_context(4) in window.scrollback.text
        await enter("/window 1")
        assert in_context(2) in await output_of(enter, capsys, "/stats")

    chats(script)
