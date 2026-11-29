"""The fold keys on the real screen: fold_toggle opens or closes the one
marked block, the mark follows what is on screen and moves with
fold_previous/fold_next, an opened block keeps its first row where the fold
row was, and fold_all (and /fold) still opens or closes every block."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from repl_driver import live_screen

from js import repl_window_commands

FILLER = 30  # lines of text between two folds: more than a page between them


def _fold(scrollback, name: str, lines: int = 60):
    """A folded tool row whose whole form is ``lines`` lines long."""
    folded = f"read {name}\n"
    whole = folded + "".join(f"{name} line {n}\n" for n in range(lines))
    span = scrollback.exchange_open(folded)
    scrollback.exchange_close(span, folded, whole)
    return span


def _text(scrollback, lines: int, tag: str) -> None:
    scrollback.append("".join(f"{tag} {n}\n" for n in range(lines)))
    scrollback.flush()


def _chat(scrollback, folds: int, filler: int = FILLER) -> list:
    """``folds`` folded tool rows, each after ``filler`` lines of text, and
    a few lines after the last."""
    spans = []
    for n in range(folds):
        _text(scrollback, filler, f"text{n}")
        spans.append(_fold(scrollback, f"f{n}"))
    _text(scrollback, 3, "answer")
    return spans


def _opened(span) -> bool:
    return not span.collapsed


def _run(test) -> None:
    asyncio.run(test())


def test_fold_toggle_opens_only_the_marked_block_and_closes_it_again():
    async def test():
        async with live_screen() as screen:
            first, second = _chat(screen.scrollback, 2, filler=3)
            screen.paint()
            assert screen.scrollback.marked is second

            screen.press("fold_toggle")
            assert _opened(second) and not _opened(first)
            assert "f1 line 59" in screen.scrollback.text and "f0 line 0" not in screen.scrollback.text

            screen.press("fold_toggle")
            assert not _opened(second) and not _opened(first)
            assert "f1 line 0" not in screen.scrollback.text
    _run(test)


def test_the_mark_is_the_lowest_fold_on_screen_and_follows_scrolling():
    async def test():
        async with live_screen() as screen:
            spans = _chat(screen.scrollback, 6)
            screen.paint()
            assert screen.scrollback.marked is spans[-1]

            for _ in range(3):
                screen.press("scroll_up")
            top, bottom = screen.shown()
            on_screen = [span for span in spans
                         if top <= screen.scrollback.first_line(span) <= bottom]
            assert on_screen and spans[-1] not in on_screen
            assert screen.scrollback.marked is on_screen[-1]

            screen.press("fold_toggle")
            assert [_opened(span) for span in spans] == [span is on_screen[-1] for span in spans]
    _run(test)


def test_fold_previous_and_next_move_the_mark_among_the_folds_on_screen_without_scrolling():
    async def test():
        async with live_screen() as screen:
            spans = _chat(screen.scrollback, 4, filler=2)
            screen.paint()
            shown = screen.shown()
            assert screen.scrollback.marked is spans[-1]

            screen.press("fold_previous")
            assert screen.scrollback.marked is spans[-2]
            screen.press("fold_previous")
            screen.press("fold_next")
            assert screen.scrollback.marked is spans[-2]
            assert screen.shown() == shown

            screen.press("fold_toggle")
            assert [_opened(span) for span in spans] == [span is spans[-2] for span in spans]
            # The block it opened keeps the mark, so the key closes it again.
            screen.press("fold_toggle")
            assert not any(_opened(span) for span in spans)
    _run(test)


def test_an_opened_block_keeps_its_first_row_where_the_fold_row_was():
    async def test():
        async with live_screen() as screen:
            spans = _chat(screen.scrollback, 6)
            screen.paint()
            for scrolled in (False, True):
                if scrolled:
                    screen.press("scroll_up")
                    screen.press("scroll_up")
                block = screen.scrollback.marked
                start = screen.scrollback.first_line(block)
                row = screen.row_of_line(start)
                above = screen.scrollback.line(start - 1)
                assert row is not None

                screen.press("fold_toggle")
                assert _opened(block)
                assert screen.scrollback.first_line(block) == start
                assert screen.row_of_line(start) == row
                assert screen.scrollback.line(start - 1) == above
                # Its whole form runs on below the fold row, off the screen.
                assert screen.shown()[1] < start + 60

                screen.press("fold_toggle")
                assert not _opened(block)
                assert screen.row_of_line(start) == row
            assert not any(_opened(span) for span in spans)
    _run(test)


def test_a_view_held_by_a_fold_at_the_tail_follows_it_again_once_a_line_is_sent():
    async def test():
        async with live_screen() as screen:
            _chat(screen.scrollback, 2)
            screen.paint()
            assert screen.scrollback.following()
            screen.press("fold_toggle")
            assert not screen.scrollback.following()

            screen.scrollback.line_sent()
            screen.paint()
            assert screen.scrollback.following()
            assert screen.shown()[1] == screen.scrollback.line_count - 1
    _run(test)


def test_fold_all_on_its_own_key_and_fold_command_open_and_close_every_block():
    async def test():
        async with live_screen() as screen:
            spans = _chat(screen.scrollback, 3, filler=3)
            screen.paint()

            screen.press("fold_all")
            assert all(_opened(span) for span in spans)
            screen.press("fold_all")
            assert not any(_opened(span) for span in spans)

            state = SimpleNamespace(windows=SimpleNamespace(windows=screen.windows))
            assert repl_window_commands._cmd_fold("open", state, None) is None
            assert all(_opened(span) for span in spans)
            assert repl_window_commands._cmd_fold("close", state, None) is None
            assert not any(_opened(span) for span in spans)
            assert repl_window_commands._cmd_fold("sideways", state, None) is not None
    _run(test)


def test_page_up_moves_the_view_a_page_and_page_down_brings_it_back():
    async def test():
        async with live_screen() as screen:
            _text(screen.scrollback, 200, "line")
            screen.paint()
            tail = screen.shown()
            screen.press("scroll_up")
            assert screen.shown()[1] < tail[1]
            screen.press("scroll_down")
            assert screen.shown() == tail
    _run(test)


def test_the_mark_moving_leaves_every_block_its_rows():
    async def test():
        async with live_screen() as screen:
            spans = _chat(screen.scrollback, 4, filler=2)
            screen.paint()
            lines = screen.scrollback.line_count
            starts = [screen.scrollback.first_line(span) for span in spans]
            for _ in range(3):
                screen.press("fold_previous")
            assert screen.scrollback.marked is spans[0]
            assert screen.scrollback.line_count == lines
            assert [screen.scrollback.first_line(span) for span in spans] == starts
    _run(test)
