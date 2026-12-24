"""The board panel at the top of the REPL screen: what the main agent's seat
received on the board, one row a message, newest at the bottom, read from
the room's log so the agent's inbox keeps every message."""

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


def test_a_line_logged_for_the_board_alone_says_so_and_a_delivered_one_reads_as_before(tmp_path):
    room = swarm.Room(tmp_path / "room")
    sent = room.send("a", "b", "hi")
    kept = room.send("a", "b", "for the board", "tool", deliver=False)
    lines = room.log.read_text().splitlines()
    assert "delivered" not in lines[0]
    assert [swarm.Msg.loads(line) for line in lines] == [sent, kept]
    assert sent.delivered and not kept.delivered


def test_the_panel_shows_what_the_seat_received_and_leaves_its_inbox_alone(tmp_path):
    main, worker = _tree(tmp_path)
    panel = board_panel.BoardPanel(main)
    assert not panel.poll() and panel.rows(40) == 0
    board.opening(worker, "the brief", "cpa/model", "high")
    board.post(worker, "found the cause\nand a second line")
    board.post(worker, "picked up x", board.TOOL, deliver=False)
    main.room.send(board.MAIN, worker.name, "go on")
    board.post(worker, "is this mine to decide?", board.ASK)
    board.ended(worker, "done", 75, "\n  Fixed the parser.\nThe rest of the report.")
    assert panel.poll()
    received = [(m.sender, m.kind, m.body.splitlines()[0]) for m in panel.received.messages]
    assert received == [("t1.1", "post", "found the cause"), ("t1.1", "ask", "is this mine to decide?"),
                        ("t1.1", "result", "finished after 1m15s: Fixed the parser.")]
    assert not panel.poll()
    # The agent still gets both delivered messages; the result line woke no one.
    [note] = board.notes(main)
    assert "found the cause" in note and "is this mine" in note and "Fixed the parser" not in note


def test_the_panel_holds_the_latest_messages_newest_at_the_bottom(tmp_path):
    main, worker = _tree(tmp_path)
    panel = board_panel.BoardPanel(main)
    for n in range(1, 8):
        board.post(worker, f"message {n}")
    panel.poll()
    with fset.held():
        assert panel.rows(40) == settings.default_value("BOARD_LINES_MAX") == 4
        rows = [fset.plain(row) for row in panel.lines(80, 40)]
        assert rows == [f"t1.1 post: message {n}" for n in (4, 5, 6, 7)]
        # A quarter of the screen at most.
        assert panel.rows(8) == 2
        live = settings.seed_defaults()
        fset.bind_settings(live)
        try:
            assert setcmd.set_command(live, "BOARD_LINES_MAX 2").error is None
            assert [fset.plain(row) for row in panel.lines(80, 40)][-1] == "t1.1 post: message 7"
            assert panel.rows(40) == 2
            setcmd.set_command(live, "BOARD_LINES_MAX 0")
            assert panel.rows(40) == 0 and panel.lines(80, 40) == []
        finally:
            fset.bind_settings(None)


def test_a_long_message_is_cut_to_the_width():
    msg = swarm.Msg(1, 0.0, "t1.2", "main", "post", "word " * 40)
    for columns in (30, 50, 79):
        row = board_panel.line(msg, columns)
        assert text_layout.cells(row) == columns
        assert fset.plain(row).startswith("t1.2 post: word") and fset.plain(row).endswith("…")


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
    assert line.body.startswith("finished after ") and line.body.endswith(": All green.")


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


def test_the_panel_is_pinned_at_the_top_on_its_own_background_and_hidden_when_empty(tmp_path, monkeypatch):
    monkeypatch.delenv("NO_COLOR", raising=False)
    main, worker = _tree(tmp_path)
    panel = board_panel.BoardPanel(main)
    with fset.held():
        rows = _painted(panel)
        bar = next(n for n, row in enumerate(rows) if fset.plain(row).startswith("BAR"))
        assert not any("t1.1" in fset.plain(row) for row in rows)
        board.post(worker, "first")
        board.post(worker, "second")
        panel.poll()
        fset.set_entry("COLOR_BOARD_BACKGROUND", "#334455")
        fset.set_entry("COLOR_BOARD_TEXT", "#ffee00")
        rows = _painted(panel)
        assert [fset.plain(row).rstrip() for row in rows[:2]] == ["t1.1 post: first", "t1.1 post: second"]
        # The scrollback follows it, and the bar is where it was.
        assert next(n for n, row in enumerate(rows) if fset.plain(row).startswith("BAR")) == bar
        for row in rows[:2]:
            runs = [run for run in row.split("\x1b[0m") if fset.plain(run)]
            assert runs and all("48;2;51;68;85" in run for run in runs), row
        assert "38;2;255;238;0" in rows[1]


def test_an_empty_board_background_is_a_hair_lighter_than_the_terminals(monkeypatch):
    monkeypatch.delenv("NO_COLOR", raising=False)
    assert terminal_background.parse(b"\x1b]11;rgb:1919/1212/0d0d\x1b\\\x1b[?62;22c") == "#19120d"
    assert terminal_background.parse(b"\x1b]11;rgb:f/8/0\x07") == "#ff8800"
    assert terminal_background.parse(b"\x1b[?62;22c") is None
    # Keys typed while the answer came are kept for the screen, the answers taken out.
    assert terminal_background.keys_in(b"ls\x1b]11;rgb:19/12/0d\x07 -l\x1b[?62;22c\r") == "ls -l\r"
    with fset.held():
        monkeypatch.setattr(terminal_background, "_colour", "#19120d")
        shade = status_bar.band_background("COLOR_BOARD_BACKGROUND")
        assert all(0 < int(shade[i:i + 2], 16) - int("#19120d"[i:i + 2], 16) <= 16 for i in (1, 3, 5))
        monkeypatch.setattr(terminal_background, "_colour", "#fafafa")
        assert status_bar.band_background("COLOR_BOARD_BACKGROUND") < "#fafafa"
        fset.set_entry("COLOR_BACKGROUND", "#101010")
        assert status_bar.band_background("COLOR_BOARD_BACKGROUND").startswith("#1")
        fset.set_entry("COLOR_BOARD_BACKGROUND", "#334455")
        assert status_bar.board_style() == "bg:#334455"


@pytest.mark.parametrize("scrolled", [False, True])
def test_the_panel_arriving_moves_nothing_on_screen_under_it(monkeypatch, tmp_path, scrolled):
    from repl_driver import run_on_screen, until
    from test_screen_stays_put import _config, _model

    calls = _model(monkeypatch)
    seen = {}

    async def say(screen, text):
        before = len(calls)
        runtime.T.STOCK_CONTEXT.seat.room.send(board.OWNER, board.MAIN, text)
        await until(lambda: len(calls) > before, "the board wake's turn")
        await screen.idle()
        await until(lambda: any(text in row for row in (screen.paint(), screen.screen_rows())[1]), "the panel row")

    async def script(screen):
        await screen.enter("tell me")
        if scrolled:
            screen.press("scroll_up")
        screen.paint()
        seen["before"] = screen.screen_rows()
        await say(screen, "the build is green")
        seen["one"] = screen.screen_rows()
        await say(screen, "and the docs too")
        seen["two"] = screen.screen_rows()

    run_on_screen(monkeypatch, _config(tmp_path), script)

    # The top bar holds the screen's first row; the panel opens under it.
    top = 1 if status_bar.topbar_format() is not None else 0
    assert not top or seen["before"][0].startswith("js —")
    seen = {name: rows[top:] for name, rows in seen.items()}
    before = seen["before"]
    assert any("Point number" in row for row in before)
    for rows, under in ((seen["one"], 1), (seen["two"], 2)):
        assert rows[under - 1].startswith("owner say: ")
        # Every row under the panel shows what it showed, but for the open
        # line under the last, where the wake's answer starts; the panel
        # covers the top ones. The bar and the input line close the screen.
        assert rows[under:-3] == before[under:-3]
    assert seen["two"][:2] == ["owner say: the build is green", "owner say: and the docs too"]


def test_the_input_line_stays_with_more_windows_than_fit_under_the_panel(tmp_path):
    main, worker = _tree(tmp_path)
    panel = board_panel.BoardPanel(main)
    for n in range(3):
        board.post(worker, f"message {n}")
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
