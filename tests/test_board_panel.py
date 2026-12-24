"""The board panel at the top of the REPL screen: the newest note of each of
the main agent's subagents, read from the room's log so the agent's inbox
keeps every message."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from prompt_toolkit.application import Application
from prompt_toolkit.history import InMemoryHistory
from prompt_toolkit.input import DummyInput

from js import (
    board,
    board_panel,
    fset,
    messages as msgs,
    runtime,
    screen,
    setcmd,
    settings,
    status_bar,
    swarm,
    terminal_background,
    text_layout,
)
from js.toolkit import ToolContext, task_jobs


def _tree(tmp_path):
    main = board.open_main(ToolContext(cwd=tmp_path))
    return main, board.join(main, "t1.1")


def _job(count: int = 1) -> task_jobs.TaskJob:
    """A task of the main agent's whose ``count`` subagents run."""
    job = task_jobs.TaskJob("t1", "worker", count, 0, Path("/nonexistent/result"), "owner")
    job.workers = [task_jobs.Worker(job, n, "alpha") for n in range(1, count + 1)]
    return job


def _shown(panel) -> list[str]:
    panel.poll()
    return [fset.plain(row) for row in panel.lines(80, 40)]


def _row(seat: str, kind: str, text: str) -> str:
    """The panel's row for a note, as its message entry writes it."""
    return msgs.BOARD_PANEL_LINE.line(colour=False, seat=seat, kind=kind, text=text)


def test_a_line_logged_for_the_board_alone_says_so_and_a_delivered_one_reads_as_before(tmp_path):
    room = swarm.Room(tmp_path / "room")
    sent = room.send("a", "b", "hi")
    kept = room.send("a", "b", "for the board", "tool", deliver=False)
    lines = room.log.read_text().splitlines()
    assert [swarm.Msg.loads(line) for line in lines] == [sent, kept]
    assert sent.delivered and not kept.delivered


def test_the_panel_shows_a_workers_newest_note_until_the_agent_has_its_result(tmp_path):
    main, worker = _tree(tmp_path)
    job = _job()
    panel = board_panel.BoardPanel(main, lambda: [job])
    assert not panel.poll() and panel.rows(40) == 0
    board.opening(worker, "the brief", "cpa/model", "high")
    board.post(worker, "found the cause\nand a second line")
    board.post(worker, "picked up x", board.TOOL, deliver=False)
    main.room.send(board.MAIN, worker.name, "go on")
    assert _shown(panel) == [_row("t1.1", board.POST, "found the cause")]
    board.post(worker, "is this mine to decide?", board.ASK)
    assert _shown(panel) == [_row("t1.1", board.ASK, "is this mine to decide?")]
    # The owner's own words are not a subagent's.
    main.room.send(board.OWNER, board.MAIN, "the build is green")
    board.ended(worker, "stopped", 75, "\n  Fixed the parser.\nThe rest of the report.")
    job.workers[0].fate = "stopped"
    [row] = _shown(panel)
    assert all(fact in row for fact in ("t1.1", board.ENDINGS["stopped"], board.duration(75), "Fixed the parser."))
    assert "The rest" not in row
    assert not panel.poll()
    job.delivered = True
    assert _shown(panel) == [] and panel.rows(40) == 0
    # The agent still gets every delivered message; the result line woke no one.
    [note] = board.notes(main)
    assert "found the cause" in note and "is this mine" in note and "Fixed the parser" not in note


def test_the_panel_holds_the_workers_heard_from_last(tmp_path):
    main, first = _tree(tmp_path)
    job = _job(6)
    panel = board_panel.BoardPanel(main, lambda: [job])
    seats = [first, *(board.join(main, f"t1.{n}") for n in range(2, 7))]
    for n in (4, 6, 1, 2, 3, 5, 1):
        board.post(seats[n - 1], f"note {n}")
    panel.poll()

    def shown() -> set[str]:
        rows = [fset.plain(row) for row in panel.lines(80, 40)]
        assert len(rows) == panel.rows(40)
        return set(rows)

    with fset.held():
        live = settings.seed_defaults()
        fset.bind_settings(live)
        try:
            assert setcmd.set_command(live, "BOARD_LINES_MAX 4").error is None
            assert shown() == {_row(f"t1.{n}", board.POST, f"note {n}") for n in (1, 2, 3, 5)}
            # A small screen is never all panel.
            assert panel.rows(4) < 4
            assert setcmd.set_command(live, "BOARD_LINES_MAX 2").error is None
            assert shown() == {_row(f"t1.{n}", board.POST, f"note {n}") for n in (1, 5)}
            assert panel.rows(40) == 2
            setcmd.set_command(live, "BOARD_LINES_MAX 0")
            assert panel.rows(40) == 0 and panel.lines(80, 40) == []
        finally:
            fset.bind_settings(None)


def test_a_long_message_is_cut_to_the_width():
    msg = swarm.Msg(1, 0.0, "t1.2", "main", "post", "word " * 40)
    for columns in (30, 50, 79):
        row = board_panel.line(msg, columns)
        assert text_layout.cells(row) <= columns
        assert "t1.2" in fset.plain(row) and "word" in fset.plain(row)


def test_a_worker_says_on_its_board_how_it_ended(tmp_path):
    main, seat = _tree(tmp_path)
    job = task_jobs.TaskJob("t1", "worker", 1, 0, Path("/nonexistent/result"), "owner")
    worker = task_jobs.Worker(job, 1, "alpha")
    job.workers = [worker]
    worker.seat = seat

    async def answer(_idx, _item):
        return "All green.\nDetails follow."

    async def ended() -> str:
        worker.started_as(asyncio.create_task(worker.run(answer, 0, None)))
        await task_jobs.wait_async(worker, 5)
        return worker.answer()

    assert asyncio.run(ended()) == "All green.\nDetails follow."
    [line] = [swarm.Msg.loads(raw) for raw in main.room.log.read_text().splitlines()]
    assert (line.sender, line.kind, line.delivered) == ("t1.1", board.RESULT, False)
    assert board.ENDINGS["done"] in line.body and "All green." in line.body


def _painted(panel, columns: int = 60, windows: int = 1) -> list[str]:
    """The screen's rows with ``panel`` over ``windows`` windows, as `screen.snapshot` paints them, escapes and all."""
    shown = screen.Windows()
    app, _ = screen.build_app(
        prompt="> ", history=InMemoryHistory(), completer=None, on_line=None, on_interrupt=lambda: None,
        on_eof=lambda: None, status=lambda width: "BAR", board=panel, windows=shown,
        application_factory=lambda **options: Application(input=DummyInput(), output=screen.FixedOutput(columns, 24),
                                                          **options))
    for _ in range(windows - 1):
        shown.show(shown.open().number)
    return screen.snapshot(app).split("\n")


def test_the_panel_is_drawn_in_its_own_colours_and_hidden_when_empty(tmp_path, monkeypatch):
    monkeypatch.delenv("NO_COLOR", raising=False)
    main, worker = _tree(tmp_path)
    panel = board_panel.BoardPanel(main, lambda job=_job(2): [job])
    with fset.held():
        rows = _painted(panel)
        bar = next(n for n, row in enumerate(rows) if fset.plain(row).startswith("BAR"))
        assert not any("t1.1" in fset.plain(row) for row in rows)
        board.post(worker, "first")
        board.post(board.join(main, "t1.2"), "second")
        panel.poll()
        fset.set_entry("COLOR_BOARD_BACKGROUND", "#334455")
        fset.set_entry("COLOR_BOARD_TEXT", "#ffee00")
        rows = _painted(panel)
        drawn = [row for row in rows if "t1." in fset.plain(row)]
        assert {fset.plain(row).rstrip() for row in drawn} == {
            _row("t1.1", board.POST, "first"), _row("t1.2", board.POST, "second")}
        # The bar is where it was.
        assert next(n for n, row in enumerate(rows) if fset.plain(row).startswith("BAR")) == bar
        for row in drawn:
            runs = [run for run in row.split("\x1b[0m") if fset.plain(run)]
            assert runs and all("48;2;51;68;85" in run for run in runs), row
            assert "38;2;255;238;0" in row


def test_an_empty_board_background_follows_the_terminals(monkeypatch):
    monkeypatch.delenv("NO_COLOR", raising=False)
    assert terminal_background.parse(b"\x1b]11;rgb:1919/1212/0d0d\x1b\\\x1b[?62;22c") == "#19120d"
    assert terminal_background.parse(b"\x1b]11;rgb:f/8/0\x07") == "#ff8800"
    assert terminal_background.parse(b"\x1b[?62;22c") is None
    # Keys typed while the answer came are kept for the screen, the answers taken out.
    assert terminal_background.keys_in(b"ls\x1b]11;rgb:19/12/0d\x07 -l\x1b[?62;22c\r") == "ls -l\r"
    with fset.held():
        fset.set_entry("COLOR_BOARD_BACKGROUND", "")
        fset.set_entry("COLOR_BOARD_TEXT", "")

        def shade(terminal: str) -> str:
            monkeypatch.setattr(terminal_background, "_colour", terminal)
            return status_bar.band_background("COLOR_BOARD_BACKGROUND")

        # Dark on a dark terminal and light on a light one, so its own text stays readable on it.
        dark = shade("#101010")
        assert dark < "#808080" < shade("#fafafa")
        # The screen's own background, when one is set, comes before the terminal's.
        fset.set_entry("COLOR_BACKGROUND", "#101010")
        assert shade("#fafafa") == dark
        fset.set_entry("COLOR_BOARD_BACKGROUND", "#334455")
        assert "bg:#334455" in status_bar.board_style().split()


@pytest.mark.parametrize("scrolled", [False, True])
def test_the_panel_arriving_moves_nothing_on_screen_under_it(monkeypatch, tmp_path, scrolled):
    from repl_driver import run_on_screen, until
    from test_screen_stays_put import _config, _model

    calls = _model(monkeypatch)
    seen = {}
    monkeypatch.setattr(task_jobs, "jobs", lambda _owner, job=_job(2): [job])

    async def say(screen, worker, text):
        before = len(calls)
        board.post(board.join(runtime.T.STOCK_CONTEXT.seat, worker), text)
        await until(lambda: len(calls) > before, "the board wake's turn")
        await screen.idle()
        await until(lambda: any(text in row for row in (screen.paint(), screen.screen_rows())[1]), "the panel row")

    async def script(screen):
        await screen.enter("tell me")
        if scrolled:
            screen.press("scroll_up")
        screen.paint()
        seen["before"] = screen.screen_rows()
        await say(screen, "t1.1", "the build is green")
        seen["one"] = screen.screen_rows()
        await say(screen, "t1.2", "and the docs too")
        seen["two"] = screen.screen_rows()

    run_on_screen(monkeypatch, _config(tmp_path), script)

    # The top bar holds the screen's first row.
    top = 1 if status_bar.topbar_format() is not None else 0
    seen = {name: rows[top:] for name, rows in seen.items()}
    before = seen["before"]
    assert any("Point number" in row for row in before)
    green, docs = _row("t1.1", board.POST, "the build is green"), _row("t1.2", board.POST, "and the docs too")
    for rows, panel in ((seen["one"], {green}), (seen["two"], {green, docs})):
        assert panel <= set(rows)
        # Every row the panel does not cover shows what it showed, but for the
        # open line under the last, where the wake's answer starts. The bar
        # and the input line close the screen.
        kept = [n for n, row in enumerate(rows[:-3]) if row not in panel]
        assert len(kept) == len(rows[:-3]) - len(panel)
        assert [rows[n] for n in kept] == [before[n] for n in kept]


def test_the_input_line_stays_with_more_windows_than_fit_under_the_panel(tmp_path):
    main, first = _tree(tmp_path)
    panel = board_panel.BoardPanel(main, lambda job=_job(3): [job])
    for n, seat in enumerate([first, board.join(main, "t1.2"), board.join(main, "t1.3")]):
        board.post(seat, f"message {n}")
    panel.poll()
    for count in range(1, 25):
        with fset.held():
            rows = [fset.plain(row) for row in _painted(panel, windows=count)]
        assert any(row.startswith("BAR") for row in rows) and any(row.startswith("> ") for row in rows), count
        assert rows[0].startswith("t1.1 post: message 0"), count


def test_keys_typed_while_the_terminal_answered_reach_the_input_line():
    from prompt_toolkit.application.current import set_app

    app, _ = screen.build_app(
        prompt="> ", history=InMemoryHistory(), completer=None, on_line=None, on_interrupt=lambda: None,
        on_eof=lambda: None, application_factory=lambda **options: Application(
            input=DummyInput(), output=screen.FixedOutput(60, 24), **options))
    async def typed() -> str:
        with set_app(app):
            # A left arrow among them is the key, not its bytes.
            screen.type_keys(app, "git st\x1b[Datus")
        return app.current_buffer.text

    assert asyncio.run(typed()) == "git satust"
