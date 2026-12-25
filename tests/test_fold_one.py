"""The fold keys on the real screen: fold_toggle opens or closes the one
marked block, the mark follows what is on screen and moves with
fold_previous/fold_next, an opened block keeps its first row where the fold
row was, and fold_all (and /fold) still opens or closes every block."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from prompt_toolkit.data_structures import Size
from prompt_toolkit.key_binding.vi_state import InputMode
from repl_driver import live_screen, pane_on

from js import fset, keys, memory, repl_window_commands, runtime, screen_scrollback
from js.console import ToolTrace
from js.toolkit.core import Output
from js.toolkit.results import spill_oversized_result

FILLER = 30  # lines of text between two folds: more than a page between them


def _fold(scrollback, name: str, lines: int = 60):
    """A folded tool row whose whole form is ``lines`` lines long."""
    folded = f"read {name}\n"
    whole = folded + "".join(f"{name} line {n}\n" for n in range(lines))
    span = scrollback.exchange(folded)
    span.close(folded, whole)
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


@pytest.mark.parametrize("thinking", [False, True])
def test_fold_round_trip_preserves_retained_scrollback(monkeypatch, thinking):
    monkeypatch.setattr(screen_scrollback.text_layout, "block_width", lambda: 40)
    fset.bind_settings({"SCROLLBACK_LINES_MAX": 100})
    try:
        scrollback = screen_scrollback.Scrollback()
        _text(scrollback, 120, "prior")
        if not thinking:
            folded = "read x\n"
            span = scrollback.exchange(folded)
            span.close(folded, "x" * 40 + "\n" + "body\n" * 60)
        else:
            span = scrollback.reasoning()
            span.append("body\n" * 60)
            span.finish(1234567)
            if not span.collapsed:
                scrollback.toggle(span)
        _text(scrollback, 70, "recent")
        scrollback.mark_on_screen(0, scrollback.line_count - 1)
        before = scrollback.text
        retained_lines = scrollback.line_count
        folded_rows = span.rows
        scrollback.toggle(span)
        assert scrollback.line_count == retained_lines + span.rows - folded_rows
        assert scrollback.text.startswith(before.splitlines()[0] + "\n")
        scrollback.toggle(span)
        assert scrollback.text == before

        scrollback.toggle(span)
        _text(scrollback, 1, "new")
        assert scrollback.line_count == retained_lines + span.rows - folded_rows
        assert scrollback.line(0) == before.splitlines()[1]
    finally:
        fset.bind_settings(None)


@pytest.mark.parametrize(("columns", "tag"), [(80, "line"), (39, "界" * 39)])
def test_page_keys_reach_the_same_lines_with_or_without_intermediate_paints(monkeypatch, columns, tag):
    monkeypatch.setattr("repl_driver.DummyOutput.get_size", lambda _: Size(rows=40, columns=columns))
    async def test():
        async with live_screen() as screen:
            _text(screen.scrollback, 300, tag)
            screen.paint()
            screen.press("scroll_up")
            screen.press("scroll_up")
            expected_cursor = screen.shown()[1] + screen.windows.page()
            screen.press("scroll_down")
            assert screen.scrollback.cursor_row() == expected_cursor
            for _ in range(3):
                screen.press("scroll_down")
            assert screen.scrollback.following()

            actions = ["scroll_up"] * 7 + ["scroll_down"] * 2 + ["scroll_up", "scroll_down"]
            for action in actions:
                screen.press(action)
            expected = screen.shown()
            for _ in range(30):
                screen.press("scroll_down", paint=False)
            screen.paint()
            assert screen.scrollback.following()
            for action in actions:
                screen.press(action, paint=False)
            screen.paint()
            assert screen.shown() == expected
    _run(test)


def test_bulk_fold_keeps_plain_text_page_between_offscreen_folds():
    async def test():
        async with live_screen() as screen:
            _fold(screen.scrollback, "above")
            _text(screen.scrollback, 160, "middle")
            _fold(screen.scrollback, "below")
            screen.paint()
            screen.press("scroll_up")
            assert screen.scrollback.marked is None

            def page():
                top, bottom = screen.shown()
                return [screen.scrollback.line(row) for row in range(top, bottom + 1)]

            before = page()
            for _ in range(2):
                screen.press("fold_all")
                assert page() == before
            screen.press("fold_all", paint=False)
            screen.press("fold_all")
            assert page() == before
    _run(test)


def test_non_escape_fold_bindings_work_in_vi_insert_mode():
    async def test():
        keymap = keys.default_keymap()
        for action, key in (("fold_previous", "f5"), ("fold_next", "f6"), ("fold_all", "f7")):
            keymap = keys.bind(keymap, (key,), action)
            keymap[action] = tuple(reversed(keymap[action]))
        async with live_screen(editing_mode=lambda: "vi", keymap=keymap) as screen:
            first, second = _chat(screen.scrollback, 2, filler=3)
            screen.paint()
            assert screen.app.vi_state.input_mode == InputMode.INSERT
            screen.press("fold_previous")
            assert screen.scrollback.marked is first
            screen.press("fold_next")
            assert screen.scrollback.marked is second
            screen.press("fold_all")
            assert _opened(first) and _opened(second)
            assert screen.app.vi_state.input_mode == InputMode.INSERT
    _run(test)


def test_trim_counts_only_folded_rows_when_dropping_an_expanded_block():
    fset.bind_settings({"SCROLLBACK_LINES_MAX": 10})
    try:
        scrollback = screen_scrollback.Scrollback()
        span = _fold(scrollback, "old")
        scrollback.toggle(span)
        _text(scrollback, 12, "tail")
        assert scrollback.first_line(span) is None
        assert scrollback.text.splitlines() == [f"tail {row}" for row in range(3, 12)]
    finally:
        fset.bind_settings(None)


@pytest.mark.parametrize("starts_open", [False, True], ids=["opening", "closing"])
def test_bulk_fold_then_page_up_at_tail_matches_painted_inputs(starts_open):
    async def page(*, paint_between):
        async with live_screen() as screen:
            span = _fold(screen.scrollback, "offscreen")
            if starts_open:
                screen.scrollback.toggle(span)
            _text(screen.scrollback, 160, "tail")
            screen.paint()
            assert screen.scrollback.following()
            assert screen.scrollback.marked is None

            screen.press("fold_all", paint=paint_between)
            assert _opened(span) != starts_open
            assert screen.scrollback.following()
            screen.press("scroll_up")
            top, bottom = screen.shown()
            return [screen.scrollback.line(row) for row in range(top, bottom + 1)]

    async def test():
        assert await page(paint_between=False) == await page(paint_between=True)
    _run(test)


def test_a_fold_shows_a_result_that_spells_the_chats_own_token_as_it_was(tmp_path):
    session = tmp_path / "chat" / "session.jsonl"
    scrollback = screen_scrollback.Scrollback()
    trace = ToolTrace(runtime.Telemetry(session, pane=pane_on(scrollback)))
    trace.result(None, "shell", Output("see $JS_CHAT/reads.json"), args={"command": "x"}, malformed=False,
                 opened=trace.call(None, "shell", {"command": "x"}, False), call_id="c1")
    trace.settle()
    memory.persist_messages(session, [{"role": "tool", "tool_call_id": "c1", "content": "see $JS_CHAT/reads.json"}])
    scrollback.toggle_all(False)
    assert "$JS_CHAT/reads.json" in scrollback.text


def test_a_fold_reads_what_it_hides_from_the_chats_file_again(tmp_path):
    """The row holds a call and the thinking before it only until the chat's
    file does; a result that was spilled is read from its own file."""
    session = tmp_path / "chat" / "session.jsonl"
    scrollback = screen_scrollback.Scrollback()
    trace = ToolTrace(runtime.Telemetry(session, pane=pane_on(scrollback)))
    results = {"c1": Output("result-one 🙂\n" * 50), "c2": Output("result-two\n" * 9000)}
    messages = [
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": "", "reasoning_content": "thought-one", "tool_calls": [
            {"id": call_id, "type": "function", "function": {"name": "shell", "arguments": '{"command": "command-one"}'}}
            for call_id in results]},
        *({"role": "tool", "tool_call_id": call_id, "content": spill_oversized_result(result, 51200, spill_dir=tmp_path)}
          for call_id, result in results.items())]
    trace.think("thought-one")
    for call_id, result in results.items():
        opened = trace.call(None, "shell", {"command": "command-one"}, False)
        trace.result(None, "shell", result, args={"command": "command-one"}, malformed=False, opened=opened, call_id=call_id)
    trace.settle()

    def unfolded() -> str:
        scrollback.toggle_all(False)
        text = scrollback.text
        scrollback.toggle_all(True)
        return text

    before = unfolded()
    memory.persist_messages(session, messages)
    assert all(text in before for text in ("thought-one", "command-one", "result-one 🙂", "result-two"))
    assert unfolded() == before

    # From the files and from nowhere else.
    [spilled] = tmp_path.glob("result-*.txt")
    for path in (session, spilled):
        path.write_text(path.read_text("utf-8").replace("-one", "-1st").replace("-two", "-2nd"), "utf-8")
    assert unfolded() == before.replace("-one", "-1st").replace("-two", "-2nd")
    session.unlink()
    assert "-1st" not in unfolded()
