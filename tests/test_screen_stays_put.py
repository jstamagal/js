"""The owner's screen moves only when he moves it: output he did not ask for
(a board wake, a background task's result) leaves his view where it is,
whether he reads at the tail or has scrolled up, and the status bar says new
output is below. The run line shows when the run starts and again when what
it runs on changes; the keys that move the fold mark are named once.

Each test runs the whole REPL on its real screen, 200 columns by 50 rows (the
owner's terminal is that wide), typed into key by key (`run_on_screen`), with
only the model's network call stood in for."""

from __future__ import annotations

import asyncio
import copy
import threading
import types

from repl_driver import run_on_screen, until
from test_runtime_offline_integration import offline_config
from turn_driver import reply

from js import board, messages as msgs, runtime
from js.toolkit import subagents, task_jobs

# A long answer: several screens of it at 200 columns by 50 rows.
ANSWER = "\n\n".join(f"{n}. Point number {n} of the answer, a line of prose." for n in range(1, 151))


def _config(tmp_path, **settings):
    cfg = offline_config(tmp_path, settings={"TRACE": True, **settings})
    cfg.prompts_dir.mkdir(parents=True, exist_ok=True)
    (cfg.prompts_dir / "01-prompt.md").write_text("sys\n", encoding="utf-8")
    return cfg


def _model(monkeypatch) -> list[list[dict]]:
    """Stand in for the model: it thinks, then answers each typed line with
    ANSWER and each wake with one line; the messages of each call."""
    calls: list[list[dict]] = []

    async def stream(**kwargs):
        calls.append(list(kwargs["messages"]))
        last = str(calls[-1][-1])
        text = "Noted, nothing for you." if "board" in last or "task" in last.lower() else ANSWER
        if kwargs.get("on_reasoning") is not None:
            kwargs["on_reasoning"]("Thinking it over.")
        kwargs["on_text"](text)
        return reply(text=text)

    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream)
    return calls


async def _board_wake(screen, calls) -> None:
    """Something comes for the main agent on the board, as `js say` sends it,
    and the wake turn it starts ends."""
    before = len(calls)
    seat = runtime.T.STOCK_CONTEXT.seat
    seat.room.send(board.OWNER, board.MAIN, "the build is green")
    await until(lambda: len(calls) > before, "the board wake's turn")
    await screen.idle()


class _Worker:
    """A background task's worker that ends when released."""

    def __init__(self) -> None:
        self.release = threading.Event()

    async def run(self, idx, total, item, *args, **kwargs):
        while not self.release.is_set():
            await asyncio.sleep(0.01)
        return f"result of {item}"


async def _task_result(screen, calls, worker) -> None:
    """A background task of the main agent finishes, and the turn that
    hands the agent its result ends."""
    before = len(calls)
    # The main agent's context, its agents found anywhere.
    context = copy.copy(runtime.T.STOCK_CONTEXT)
    context.config = types.SimpleNamespace(lock_subagent_model=False, prompt_roots=None)
    await subagents.task_async(tasks=["alpha"], agent_id="coder", background=True, context=context)
    worker.release.set()
    await until(lambda: len(calls) > before, "the task result's turn")
    await screen.idle()


def test_a_board_wake_and_a_task_result_leave_a_view_at_the_tail_where_it_is(monkeypatch, tmp_path):
    calls = _model(monkeypatch)
    worker = _Worker()
    monkeypatch.setattr(subagents, "_run_one_task_async", worker.run)
    monkeypatch.setattr(task_jobs, "_JOBS", {})
    seen = {}

    async def script(screen):
        await screen.enter("tell me")
        screen.paint()
        seen["before"] = (screen.shown(), screen.rows())
        assert screen.scrollback.following()

        await _board_wake(screen, calls)
        screen.paint()
        seen["after wake"] = (screen.shown(), screen.rows())
        seen["status"] = screen.status()

        await _task_result(screen, calls, worker)
        screen.paint()
        seen["after task"] = (screen.shown(), screen.rows())

        await screen.enter("and now?")
        screen.paint()
        seen["after typing"] = screen.shown()
        seen["lines"] = screen.scrollback.line_count
        seen["text"] = screen.scrollback.text

    # The board panel's own rows are `test_board_panel`'s: here the window has the screen.
    run_on_screen(monkeypatch, _config(tmp_path, BOARD_LINES_MAX=0), script)

    # Nothing on screen moved: the same lines on the same rows, but for the
    # open line under the last, empty before, where the new output starts.
    shown, rows = seen["before"]
    assert rows[-1] == ""
    for after in (seen["after wake"], seen["after task"]):
        assert after[0] == shown and after[1][:-1] == rows[:-1]
    assert msgs.STATUS_BELOW.text() in seen["status"]
    # A sent line goes back to the tail.
    assert seen["after typing"][1] == seen["lines"] - 1
    # The agent's answers to them are there to read below.
    assert seen["text"].count("Noted, nothing for you.") == 2
    # What came on the board stays out of the chat.
    assert "Something came for the agent on the board" not in seen["text"]


def test_a_scrolled_up_view_stays_put_across_a_wake_a_task_result_and_a_turn(monkeypatch, tmp_path):
    calls = _model(monkeypatch)
    worker = _Worker()
    monkeypatch.setattr(subagents, "_run_one_task_async", worker.run)
    monkeypatch.setattr(task_jobs, "_JOBS", {})
    seen = {}

    async def script(screen):
        await screen.enter("tell me")
        screen.press("scroll_up")
        screen.press("scroll_up")
        seen["before"] = (screen.shown(), screen.rows())
        assert msgs.STATUS_BELOW.text() not in screen.status()

        await _board_wake(screen, calls)
        screen.paint()
        seen["after wake"] = (screen.shown(), screen.rows())

        await _task_result(screen, calls, worker)
        screen.paint()
        seen["after task"] = (screen.shown(), screen.rows())

        await screen.enter("more")
        screen.paint()
        seen["after a turn"] = (screen.shown(), screen.rows())
        seen["status"] = screen.status()

        while not screen.scrollback.following():
            screen.press("scroll_down")
        seen["at the end"] = screen.shown()
        seen["lines"] = screen.scrollback.line_count
        seen["status at the end"] = screen.status()

    run_on_screen(monkeypatch, _config(tmp_path, BOARD_LINES_MAX=0), script)

    assert seen["after wake"] == seen["before"]
    assert seen["after task"] == seen["before"]
    # His own turn, typed while he reads above, does not pull him down either.
    assert seen["after a turn"] == seen["before"]
    assert msgs.STATUS_BELOW.text() in seen["status"]
    # PageDown takes him to the end, and the mark goes.
    assert seen["at the end"][1] == seen["lines"] - 1
    assert msgs.STATUS_BELOW.text() not in seen["status at the end"]


def test_the_run_line_shows_once_until_what_it_runs_on_changes(monkeypatch, tmp_path):
    _model(monkeypatch)
    seen = {}

    async def script(screen):
        for line in ("one", "two", "three"):
            await screen.enter(line)
        seen["three turns"] = screen.scrollback.text
        await screen.enter("/set EFFORT high")
        await screen.enter("four")
        seen["after effort"] = screen.scrollback.text

    run_on_screen(monkeypatch, _config(tmp_path), script)

    run = msgs.RUN_LINE.text(fields="").strip()
    assert seen["three turns"].count(run) == 1
    assert seen["after effort"].count(run) == 2
    assert "effort=high" in seen["after effort"].rpartition(run)[2]


def test_the_keys_that_move_the_fold_mark_are_named_once(monkeypatch, tmp_path):
    _model(monkeypatch)
    seen = {}

    async def script(screen):
        for line in ("one", "two", "three"):
            await screen.enter(line)
        screen.paint()
        seen["text"] = screen.scrollback.text
        seen["reasoning"] = seen["text"].count(msgs.REASONING_HEADING.text())

    run_on_screen(monkeypatch, _config(tmp_path, REASONING_DISPLAY=1), script)

    keys = msgs.FOLD_HINT_CHOOSE.text(keys="Alt-Up/Alt-Down")
    assert seen["reasoning"] == 3
    assert seen["text"].count(keys) == 1


class _Convo:
    def __init__(self) -> None:
        self.messages: list[dict] = []

    def append(self, message: dict) -> None:
        self.messages.append(message)


def test_what_js_hands_over_at_a_tool_boundary_is_not_announced_and_a_typed_line_is(monkeypatch):
    said = []
    monkeypatch.setattr(runtime, "_notice", lambda telemetry, message, **fields: said.append(message))
    convo, telemetry = _Convo(), runtime.Telemetry(debug_log=None)

    asyncio.run(runtime._take_steer(lambda: board.handover(["On the board for you: hi"]), convo, telemetry, False))
    assert said == []
    assert convo.messages[-1]["steered"] and board.HANDOVER not in convo.messages[-1]

    typed = {"role": "user", "content": "do this instead", "steered": True}
    asyncio.run(runtime._take_steer(lambda: typed, convo, telemetry, False))
    assert said == [msgs.STEERED]
