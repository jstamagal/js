"""What a scrollback change and a frame cost does not grow with the scrollback:
a frame reads the rows it shows, a change to the last block draws and
re-indexes that block, and a fold draws each block at most once and a fold
back none. The text and row index stay what the blocks say through any mix
of changes and trims."""

from __future__ import annotations

import random

import pytest
from prompt_toolkit.layout.mouse_handlers import MouseHandlers
from prompt_toolkit.layout.screen import Screen, WritePosition

from js import fset, screen_scrollback


@pytest.fixture(autouse=True)
def _no_cap():
    fset.bind_settings({"SCROLLBACK_LINES_MAX": 0})
    yield
    fset.bind_settings(None)


def _chat(rounds: int) -> screen_scrollback.Scrollback:
    """``rounds`` tool rounds: reasoning, a folded exchange, an answer, printed rows."""
    scrollback = screen_scrollback.Scrollback()
    scrollback.toggle_key = "Ctrl-O"
    for n in range(rounds):
        block = scrollback.reasoning()
        block.append(f"thinking about round {n}\nand what comes next\n")
        block.answer_started()
        block.finish(40)
        scrollback.toggle(block)
        span = scrollback.exchange(f"● read file{n}.py\n")
        span.close(f"● read file{n}.py (3 lines)\n",
                                  f"● read file{n}.py\n  │ one\n  │ two\n  │ three\n")
        reply = scrollback.reply()
        reply.update(f"the answer to round {n}\n")
        reply.commit(f"the answer to round {n}, done\n")
        reply.end()
        scrollback.append(f"row {n}\n")
    scrollback.flush()
    return scrollback


class _Counted:
    """Counts the rows drawn into forms and the rows read by line number."""

    def __init__(self, monkeypatch, scrollback: screen_scrollback.Scrollback) -> None:
        self.drawn = 0
        self.read = 0
        line = scrollback.line

        def counting(draw):
            def drawn(*args):
                lines = draw(*args)
                self.drawn += len(lines)
                return lines
            return drawn

        def counting_line(number):
            self.read += 1
            return line(number)

        for kind in (screen_scrollback.Exchange, screen_scrollback.ReasoningBlock):
            monkeypatch.setattr(kind, "_drawn", counting(kind._drawn))
        monkeypatch.setattr(scrollback, "line", counting_line)


def _draw(scrollback: screen_scrollback.Scrollback, rows: int = 20, columns: int = 80, *,
          window: screen_scrollback.ScrollbackWindow | None = None) -> None:
    window = window or screen_scrollback.ScrollbackWindow(scrollback)
    window.write_to_screen(Screen(), MouseHandlers(), WritePosition(xpos=0, ypos=0, width=columns, height=rows),
                           parent_style="", erase_bg=False, z_index=None)


def _frame_reads(monkeypatch, rounds: int) -> int:
    scrollback = _chat(rounds)
    counted = _Counted(monkeypatch, scrollback)
    _draw(scrollback)
    scrollback.scroll(-15)
    _draw(scrollback)
    monkeypatch.undo()
    return counted.read


def test_a_frame_reads_only_the_rows_it_shows(monkeypatch):
    small, large = _frame_reads(monkeypatch, 20), _frame_reads(monkeypatch, 2000)

    assert large == small
    # Two frames of 20 rows; a row is read to place the window and to draw it.
    assert large <= 2 * 20 * 3


def _tail_change_cost(monkeypatch, rounds: int) -> tuple[int, int]:
    """Rows drawn and blocks to re-index for a streamed round at the tail."""
    scrollback = _chat(rounds)
    scrollback.line(0)  # the index is current
    counted = _Counted(monkeypatch, scrollback)
    reindexed = 0
    block = scrollback.reasoning()
    for word in ("weighing ", "the ", "options\n", "then ", "picking\n"):
        block.append(word)
        reindexed += len(scrollback._blocks) - len(scrollback._ends)
    block.answer_started()
    block.finish(9)
    span = scrollback.exchange("● shell ls\n")
    for n in range(3):
        span.update("● shell ls\n" + "  │ out\n" * n)
        reindexed += len(scrollback._blocks) - len(scrollback._ends)
    span.close("● shell ls (2 lines)\n", "● shell ls\n  │ out\n  │ out\n")
    reply = scrollback.reply()
    for n in range(3):
        reply.update("an answer " * (n + 1) + "\n")
        reindexed += len(scrollback._blocks) - len(scrollback._ends)
    reply.commit("an answer, done\n")
    scrollback.append("printed above it\n")
    reindexed += len(scrollback._blocks) - len(scrollback._ends)
    reply.end()
    for n in range(5):
        scrollback.append(f"printed {n}\n")
        reindexed += len(scrollback._blocks) - len(scrollback._ends)
    drawn = counted.drawn
    monkeypatch.undo()
    return drawn, reindexed


def test_a_change_at_the_tail_costs_the_same_however_long_the_scrollback(monkeypatch):
    small, large = _tail_change_cost(monkeypatch, 20), _tail_change_cost(monkeypatch, 2000)

    assert large == small
    assert small[1] <= 3 * 17  # 17 changes, each re-indexing the blocks at the tail


def _fold_cost(monkeypatch, rounds: int) -> list[int]:
    """Rows drawn by an unfold, the fold back, and a second unfold."""
    scrollback = _chat(rounds)
    counted = _Counted(monkeypatch, scrollback)
    drawn = []
    for _ in range(3):
        counted.drawn = 0
        assert scrollback.toggle_all()
        drawn.append(counted.drawn)
    monkeypatch.undo()
    return drawn


def test_a_fold_draws_each_block_at_most_once_and_folding_again_draws_nothing(monkeypatch):
    small, large = _fold_cost(monkeypatch, 20), _fold_cost(monkeypatch, 200)

    # The first unfold draws each block's open form once: in step with the
    # blocks, not with the blocks times the scrollback.
    assert large[0] <= 11 * small[0]
    assert small[1:] == large[1:] == [0, 0]


def test_the_rows_and_text_stay_what_the_blocks_hold_through_changes_and_trims():
    rng = random.Random(7)
    for cap in (0, 25, 60):
        fset.bind_settings({"SCROLLBACK_LINES_MAX": cap})
        scrollback = screen_scrollback.Scrollback()
        scrollback.toggle_key = "Ctrl-O"
        open_spans: list = []
        reply = None
        for step in range(600):
            choice = rng.random()
            if choice < 0.3:
                scrollback.append("".join(rng.choice("ab \n") for _ in range(rng.randint(0, 30))))
            elif choice < 0.45:
                block = scrollback.reasoning()
                block.append("think " * rng.randint(1, 20) + "\n" * rng.randint(0, 3))
                if rng.random() < 0.5:
                    block.answer_started()
                block.finish(rng.randint(1, 99))
            elif choice < 0.6:
                open_spans.append(scrollback.exchange(f"● call {step}\n"))
            elif choice < 0.75 and open_spans:
                span = open_spans.pop(rng.randrange(len(open_spans)))
                whole = f"● call {step}\n" + "  │ x\n" * rng.randint(0, 6) if rng.random() < 0.7 else None
                span.close(f"● call {step} done\n" * rng.randint(1, 2), whole)
            elif choice < 0.85:
                reply = reply or scrollback.reply()
                reply.update("partial\n" * rng.randint(1, 4))
                if rng.random() < 0.5:
                    reply.commit("final\n" * rng.randint(1, 3))
                if rng.random() < 0.4:
                    reply = reply.end()
            elif choice < 0.9:
                scrollback.toggle_all()
            else:
                scrollback.scroll(rng.randint(-30, 30))
            scrollback.flush()
            text = scrollback.text
            assert scrollback.line_count == text.count("\n") + 1
            lines = text.split("\n")
            for number in {0, len(lines) - 1, rng.randrange(len(lines)), rng.randrange(len(lines))}:
                assert scrollback.line(number) == lines[number], (cap, step, number)
            assert scrollback._extra == sum(block.extra for block in scrollback._blocks)
            assert 0 <= scrollback.cursor_row() <= scrollback.line_count - 1
    fset.bind_settings(None)


def test_a_window_follows_the_tail_until_the_cursor_moves():
    scrollback = _chat(20)
    window = screen_scrollback.ScrollbackWindow(scrollback)

    _draw(scrollback, window=window)
    assert window.lines[-1] == scrollback.line_count - 1
    scrollback.scroll(-30)
    _draw(scrollback, window=window)
    assert window.lines[0] == scrollback.line_count - 1 - 30 == scrollback.cursor_row()


def test_a_view_scrolled_up_stands_still_whatever_changes_outside_it():
    fset.bind_settings({"SCROLLBACK_LINES_MAX": 200})
    scrollback = _chat(12)
    above = scrollback.exchange("● a long command\n")
    scrollback.append("".join(f"line {n}\n" for n in range(100)))
    window = screen_scrollback.ScrollbackWindow(scrollback)
    _draw(scrollback, window=window)
    scrollback.scroll(-40, window.lines[0], window.lines[-1])
    _draw(scrollback, window=window)
    seen = [scrollback.line(line) for line in window.lines]
    assert seen[0] == "line 41"

    def grow() -> None:
        above.update("● a long command\n" + "  │ out\n" * 9)

    def print_past_the_cap() -> None:
        scrollback.append("".join(f"more {n}\n" for n in range(60)))

    def stream_a_reply() -> None:
        reply = scrollback.reply()
        reply.update("a reply\n" * 5)
        scrollback.append("printed while it streams\n")
        reply.commit("a reply\n" * 9)
        reply.end()

    for change in (grow, print_past_the_cap, stream_a_reply, lambda: above.close("● a long command (9 lines)\n")):
        change()
        _draw(scrollback, window=window)
        assert [scrollback.line(line) for line in window.lines] == seen, change
        # Only what lands under the view is said to be below it.
        assert scrollback.below == (change is not grow)
