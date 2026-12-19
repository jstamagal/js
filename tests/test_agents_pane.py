"""The agents pane on the REPL screen: Ctrl-W a brings it up with the focus,
its keys move between agents and put a message to the selected one on the
input line, and it stays on screen while the operator types. It reads as a
window: a title rule over it, no keys row in it; while it has the focus the
status bar names its keys instead, each one the key it is bound to."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from prompt_toolkit.application import create_app_session
from prompt_toolkit.history import InMemoryHistory
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from repl_driver import repl_state

from js import agents_view, fset, messages as msgs, repl, screen, status_bar
from js.config import from_env
from js.toolkit import task_jobs


def _job() -> task_jobs.TaskJob:
    job = task_jobs.TaskJob("t1", "worker", 2, 0, Path("/nonexistent/result"), "owner")
    job.workers = [task_jobs.Worker(job, 1, "alpha"), task_jobs.Worker(job, 2, "beta")]
    for worker in job.workers:
        worker.begin()
    return job


def _rows(app) -> list[str]:
    """The text of each row the last frame painted."""
    data = app.renderer.last_rendered_screen.data_buffer
    return ["".join(row[x].char for x in sorted(row)).rstrip() for _y, row in sorted(data.items())]


def _status_row(frame: list[str]) -> int:
    """Where the status bar is: the row right above the input line's."""
    return next(n for n, row in enumerate(frame) if row == ">" or row.startswith("> ")) - 1


def _drive(keys: list[str], view: agents_view.AgentsView, frames: list[list[str]] | None = None,
           buffers: list[str] | None = None, columns: int = 80, rows: int = 40) -> tuple[list[str], list[bool]]:
    """Type each of ``keys`` into the screen, with ``view`` its agents pane,
    on a terminal ``columns`` wide and ``rows`` high; each frame painted after one goes on
    ``frames``, and the input line's text, None while the pane has the
    focus, on ``buffers``."""
    lines: list[str] = []
    shown: list[bool] = []

    async def on_line(line: str) -> None:
        lines.append(line)

    async def main() -> None:
        with create_pipe_input() as pipe, create_app_session(input=pipe, output=screen.FixedOutput(columns, rows)):
            app, _scrollback = screen.build_app(
                prompt="> ", history=InMemoryHistory(), completer=None,
                on_line=on_line, on_interrupt=lambda: None, on_eof=lambda: None, agents=view,
                status=lambda width: "BAR model ctx",
            )
            task = asyncio.ensure_future(app.run_async())
            for chunk in keys:
                await asyncio.sleep(0.05)
                pipe.send_text(chunk)
                # A lone escape is a key once no more of a sequence follows.
                await asyncio.sleep(app.ttimeoutlen + 0.1 if chunk == "\x1b" else 0.05)
                shown.append(view.shown)
                app._redraw()
                if frames is not None:
                    frames.append(_rows(app))
                if buffers is not None:
                    buffers.append(app.current_buffer.text if app.layout.buffer_has_focus else None)
            await asyncio.sleep(0.2)
            app.exit()
            await task

    asyncio.run(main())
    return lines, shown


def test_the_agents_key_brings_the_pane_up_and_m_messages_the_selected_agent():
    job = _job()
    view = agents_view.AgentsView(lambda: [job])

    lines, shown = _drive(["\x17a", "j", "m", "hello\r"], view)

    assert shown[0] is True
    assert view.current().worker is job.workers[1]
    assert lines == [f"/agents send {job.workers[1].handle} hello"]
    # Typing at the input line leaves the pane up.
    assert shown[-1] is True


def test_q_closes_the_pane_and_the_keys_go_back_to_the_input_line():
    job = _job()
    view = agents_view.AgentsView(lambda: [job])

    lines, shown = _drive(["\x17a", "q", "jq\r"], view)

    assert shown[:2] == [True, False]
    assert lines == ["jq"]


# How the keys line names a key, as the terminal sends it.
_TYPED = {"↑": "\x1b[A", "↓": "\x1b[B", "enter": "\r", "esc": "\x1b"}


def _named_keys(line: str) -> list[tuple[str, str]]:
    """(key, what it does) of each entry of a pane's keys line."""
    assert line.startswith(msgs.PANE_KEYS.words(pane=msgs.AGENTS_PANE.words(), keys=""))
    keys = line.split(": ", 1)[1]
    return [tuple(entry.split(" ", 1)) for entry in keys.split(" · ")]


def test_while_the_pane_has_the_focus_the_status_bar_names_its_keys_and_comes_back_after():
    job = _job()
    view = agents_view.AgentsView(lambda: [job])
    frames: list[list[str]] = []

    _drive(["x", "\x17a", "\x1b", "\x17a", "q"], view, frames)

    status = [frame[_status_row(frame)] for frame in frames]
    # Before, after esc and after q: the bar, which never names the pane's
    # keys; while the pane has the focus: its keys in the bar's place.
    for bar in (status[0], status[2], status[4]):
        assert bar.startswith("BAR") and msgs.AGENTS_KEY_CLOSE.words() not in bar
    for focused in (status[1], status[3]):
        assert focused.startswith(msgs.AGENTS_PANE.words() + ": ") and "BAR" not in focused


def _bar_keys(columns: int) -> list[tuple[str, str]]:
    """The keys the status bar names while the pane has the focus, on a
    terminal ``columns`` wide; the bar fits it whole."""
    frames: list[list[str]] = []
    _drive(["\x17a"], agents_view.AgentsView(lambda: [_job()]), frames, columns=columns)
    bar = frames[0][_status_row(frames[0])]
    assert len(bar) <= columns and not bar.endswith("…")
    return _named_keys(bar)


@pytest.mark.parametrize("columns", [40, 60, 80])
def test_the_status_bar_always_names_close_and_keys_on_a_normal_terminal(columns):
    named = dict(_bar_keys(columns))
    assert named["q"] == msgs.AGENTS_KEY_CLOSE.words() and named["?"] == msgs.AGENTS_KEY_HELP.words()
    if columns == 80:
        assert named["↑↓"] == msgs.AGENTS_KEY_MOVE.words() and named["enter"] == msgs.AGENTS_KEY_FOLD.words()


def test_a_wide_terminal_names_every_key():
    assert len(_bar_keys(200)) == 10


@pytest.mark.parametrize("columns", [80, 200])
def test_each_key_the_status_bar_names_does_what_it_says(columns):
    named = _bar_keys(columns)
    assert dict(named)["enter"] == msgs.AGENTS_KEY_FOLD.words()
    assert dict(named)["o"] == msgs.AGENTS_KEY_WINDOW.words()

    def effect(label, view, job, line, opened) -> bool:
        first = job.workers[0]
        return {
            msgs.AGENTS_KEY_MOVE.words(): lambda: view.selected == job.workers[1].handle,
            msgs.AGENTS_KEY_FOLD.words(): lambda: view.opened.get(first.handle) is True and not opened,
            msgs.AGENTS_KEY_WINDOW.words(): lambda: opened == [first] and not view.opened,
            msgs.AGENTS_KEY_MESSAGE.words(): lambda: line == view.message_line(),
            msgs.AGENTS_KEY_PAUSE.words(): lambda: first.paused,
            msgs.AGENTS_KEY_STOP.words(): lambda: view.armed == first.handle,
            msgs.AGENTS_KEY_NEW.words(): lambda: line == "/agents new ",
            msgs.AGENTS_KEY_INPUT.words(): lambda: view.shown and line == "",
            msgs.AGENTS_KEY_CLOSE.words(): lambda: not view.shown and line == "",
            msgs.AGENTS_KEY_HELP.words(): lambda: view.help,
        }[label]()

    for key, label in named:
        job, opened = _job(), []
        view = agents_view.AgentsView(lambda job=job: [job], open_window=lambda worker: opened.append(worker) or True)
        buffers: list = []
        # ↑↓ is two keys; ↓ moves to the second row.
        _drive(["\x17a", _TYPED.get(key[-1] if key == "↑↓" else key, key)], view, buffers=buffers)
        assert effect(label, view, job, buffers[-1], opened), (key, label)


def test_the_pane_has_a_title_rule_and_no_keys_row_of_its_own():
    job = _job()
    view = agents_view.AgentsView(lambda: [job])
    frames: list[list[str]] = []

    _drive(["\x17a", "\x1b"], view, frames)

    for frame in frames:
        title = next(n for n, row in enumerate(frame) if row.startswith(f"── {msgs.AGENTS_TITLE.words()} ──"))
        # The rule runs the terminal's width, right over the pane's header.
        assert len(frame[title]) == 80 and frame[title].endswith("──")
        assert frame[title + 1].startswith("Agents")
        # No row of the pane, from its title to the bar, lists its keys.
        assert not any(msgs.AGENTS_KEY_CLOSE.words() in row and msgs.AGENTS_KEY_FOLD.words() in row
                       for row in frame[title:_status_row(frame)])


def test_bare_agents_gives_the_pane_the_focus_and_it_keeps_it_after_the_command(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("JS_MODEL", "offline")
    monkeypatch.chdir(tmp_path)
    cfg = from_env()
    state, spec = repl_state(cfg)
    session = repl.Repl(cfg, state, spec)
    seen: dict = {}

    def keys_on_bar(app) -> bool:
        app._redraw()
        return any(row.startswith(msgs.AGENTS_PANE.words() + ": ") for row in _rows(app))

    async def drive():
        with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
            ready, handled = asyncio.Event(), asyncio.Event()

            def build_screen(*, on_line, **kwargs):
                async def line_then_mark(line):
                    await on_line(line)
                    handled.set()

                app, scrollback = screen.build_app(on_line=line_then_mark, **kwargs)
                app.after_render += lambda _: ready.set()
                seen["app"] = app
                return app, scrollback

            task = asyncio.create_task(session.run(build_screen))
            try:
                await _until(ready.is_set)
                app = seen["app"]
                pipe.send_text("/agents\r")
                await _until(handled.is_set)
                await asyncio.sleep(0.2)
                # The command has returned; the pane has the focus and keeps it.
                assert state.agents_view.shown and not app.layout.buffer_has_focus
                assert keys_on_bar(app)
                pipe.send_text("j")
                await asyncio.sleep(0.2)
                assert not app.layout.buffer_has_focus and app.current_buffer.text == ""
                pipe.send_text("q")
                await _until(lambda: app.layout.buffer_has_focus)
                assert not state.agents_view.shown and app.current_buffer.text == ""
                assert not keys_on_bar(app)
            finally:
                if seen.get("app") is not None and seen["app"].is_running:
                    seen["app"].exit()
                await task

    asyncio.run(drive())


async def _until(done, timeout: float = 10.0) -> None:
    for _ in range(int(timeout / 0.02)):
        if done():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("timed out")


def _painted_pane(columns: int = 60) -> list[str]:
    """The pane's rows, title to last, as `screen.snapshot` paints them, escapes and all."""
    from prompt_toolkit.application import Application
    from prompt_toolkit.application.current import set_app
    from prompt_toolkit.input import DummyInput

    view = agents_view.AgentsView(lambda: [_job()])
    app, _ = screen.build_app(
        prompt="> ", history=InMemoryHistory(), completer=None, on_line=None, on_interrupt=lambda: None,
        on_eof=lambda: None, agents=view, status=lambda width: "BAR",
        application_factory=lambda **options: Application(input=DummyInput(), output=screen.FixedOutput(columns, 30),
                                                          **options))
    with set_app(app):
        view.focus_pane()
    rows = screen.snapshot(app).split("\n")
    plain = [fset.plain(row) for row in rows]
    title = next(n for n, row in enumerate(plain) if row.startswith("── "))
    bar = next(n for n, row in enumerate(plain) if row.startswith(msgs.AGENTS_PANE.words() + ":"))
    return rows[title:bar]


def test_every_row_of_the_pane_is_on_its_own_background_across_the_screen(monkeypatch):
    monkeypatch.delenv("NO_COLOR", raising=False)
    with fset.held():
        for background, expected in (("", status_bar.PANE_BG_DARK), ("#101010", None), ("#fafafa", None)):
            fset.set_entry("COLOR_BACKGROUND", background)
            bg = status_bar.pane_background()
            if expected is not None:
                assert bg == expected
            else:
                # A hair off the chat's background: lighter on a dark one, darker on a light one.
                shift = int(bg[1:3], 16) - int(background[1:3], 16)
                assert (0 < shift <= 16) if background == "#101010" else (-16 <= shift < 0)
            code = "48;2;" + ";".join(str(int(bg[i:i + 2], 16)) for i in (1, 3, 5))
            rows = _painted_pane()
            assert len(rows) > 3
            for row in rows:
                # Each cell of the row, the title rule's too, sits on it: no
                # stretch of the row is drawn without it.
                runs = [run for run in row.split("\x1b[0m") if fset.plain(run)]
                assert runs and all(code in run or "7m" in run for run in runs), row
        fset.set_entry("COLOR_PANE_BG", "#334455")
        assert status_bar.pane_background() == "#334455"


def test_the_keys_help_reads_whole_on_an_80_by_24_terminal():
    job = _job()
    view = agents_view.AgentsView(lambda: [job])
    frames: list[list[str]] = []

    _drive(["\x17a", "?"], view, frames, columns=80, rows=24)

    frame = frames[-1]
    shown = agents_view.help_lines(80)
    # Every word of the help is in its rows, none of them cut, and each of
    # its rows is on the screen, with the selected agent still under it.
    assert " ".join(shown).split() == msgs.AGENTS_HELP.words().split()
    assert not any(row.endswith("…") for row in shown)
    assert all(row.rstrip() in frame for row in shown)
    assert any(job.workers[0].handle in row for row in frame[frame.index(shown[-1].rstrip()):])


def test_a_row_keeps_its_label_when_its_right_side_is_wide():
    job = _job()
    for worker in job.workers:
        worker.label = f"dig through the logs of {worker.prompt}"
        worker.model = "provider/a-model-name-long-enough-to-crowd-the-row"
    view = agents_view.AgentsView(lambda: [job])

    rows = "".join(text for _style, text in view.fragments(80)).splitlines()

    for worker in job.workers:
        row = next(row for row in rows if worker.handle in row)
        assert worker.label[:agents_view.LABEL_CELLS - 3] in row and len(row) <= 80


def test_an_opened_row_takes_the_rows_it_needs_up_to_what_the_screen_spares():
    job = _job()
    first = job.workers[0]
    first.prompt = "a task long enough to wrap " * 4
    first.session_file = Path("/nonexistent/session.jsonl")
    view = agents_view.AgentsView(lambda: [job])
    view.toggle()
    fields = [label for label, _value, _md in view.current().detail]

    def lines(most):
        return "".join(text for _style, text in view.fragments(80, 4, most)).splitlines()

    # Half the screen cuts it; with room to spare it shows whole.
    assert not all(any(f"{label}:" in line for line in lines(None)) for label in fields)
    assert all(any(f"{label}:" in line for line in lines(20)) for label in fields)
    assert len(lines(20)) <= 20


def test_a_key_between_two_x_presses_calls_the_stop_off():
    job = _job()
    view = agents_view.AgentsView(lambda: [job])

    _drive(["\x17a", "x", "?", "?", "x"], view)

    # The last x only asks again: nothing was stopped.
    assert all(worker.running() for worker in job.workers)
    assert view.armed == job.workers[0].handle


def test_x_on_an_agent_that_has_ended_says_so_and_asks_nothing():
    job = _job()
    job.workers[0].state = "done"
    view = agents_view.AgentsView(lambda: [job])
    view.selected = job.workers[0].handle

    note = view.stop()

    assert view.armed is None and job.workers[0].handle in note
