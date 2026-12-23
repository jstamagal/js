"""Tool exchanges at TOOLS_DISPLAY 0-3, control-byte cleaning, and transcript markers."""

from __future__ import annotations

import gc
import io
import re
import weakref
from types import SimpleNamespace

import pytest
from turn_driver import ExchangeConsole, config, run

from js import (
    console,
    control_sequences,
    fset,
    messages as msgs,
    runtime,
    screen_scrollback,
    text_layout,
    tool_display,
)
from js.toolkit import Tool, ToolContext, tool_screen
from js.toolkit.registry import ToolRegistry
from js.transcript import TranscriptLogSink

SGR = re.compile(r"\x1b\[[0-9;]*m")

RESULT_292 = "\n".join(f"{index}|row {index} of the file" for index in range(1, 293))


def _plain(text: str) -> list[str]:
    """The rows of `text` without colour or the exchange rail; blank rows dropped."""
    rows = [row.removeprefix(fset.setting_value("EXCHANGE_RAIL")).removeprefix(" ") for row in SGR.sub("", text).splitlines()]
    return [row for row in rows if row.strip()]


def _shown(name: str, result, level: int, *, args=None, **options) -> str:
    """A finished exchange."""
    return tool_display.render_exchange(name, args, result, level=level, **options)


def _running(name: str, args, level: int, **options) -> str:
    """An exchange whose call has not returned."""
    return tool_display.render_exchange(name, args, None, level=level, **options)


MARKS = (tool_display.MARK, tool_display.OK, tool_display.FAIL)


def _headers(lines: list[str]) -> list[str]:
    """Each exchange's header with the call's last word, on the row under
    it, joined on."""
    headers: list[str] = []
    for line in lines:
        if line.startswith(MARKS):
            headers.append(line)
        elif headers and line.lstrip().startswith(msgs.TOOL_RESULT_LEAD.text().strip()):
            headers[-1] += " " + line.strip()
    return headers


def test_clean_strips_osc_csi_and_control_bytes_but_keeps_newline_and_tab():
    raw = "a\x1b]0;title\x07b\x1b[31mc\x1b[0m\td\x00e\x07f\x1bcg\x0eh\r\ni\x9b2Jj\x1b(0k\x1bPq#0\x1b\\l"

    assert control_sequences.clean(raw) == "abc\tdefgh\nijkl"


def test_pi_exchange_headers_use_suite_labels():
    for name in ("read", "write", "bash", "edit"):
        rows = _plain(_shown(f"pi_{name}", "ok", 2))
        assert rows[0].split()[1] == f"pi:{name}"
    assert _plain(_running("fs_search", {}, 2))[0].split()[1] == "fs_search"


def test_292_line_result_at_each_tools_level():
    rows = [f"row {index} of the file" for index in range(1, 293)]

    assert _shown("read", RESULT_292, 0) == ""
    assert len(_plain(_shown("read", RESULT_292, 1))) == 1

    level2 = "\n".join(_plain(_shown("read", RESULT_292, 2, preview=24, width=200)))
    assert [row for row in rows if row in level2] == rows[:24]

    level3 = "\n".join(_plain(_shown("read", RESULT_292, 3, width=200)))
    assert all(row in level3 for row in rows)


def test_result_with_escape_sequences_and_nul_bytes_leaves_the_terminal_sane():
    hostile = "ok\x1b]0;pwned\x07\x1b[2J\x1bc\x00\x0e\x9b1mdone\n\x1b(0lqk\x1b[?1049h"

    for level in (1, 2, 3):
        out = _shown("shell", hostile, level)
        # Only the renderer's own colour sequences remain.
        stripped = SGR.sub("", out)
        assert "\x1b" not in stripped
        assert not re.search(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", stripped)
    assert "okdone" in SGR.sub("", _shown("shell", hostile, 3))


def test_escape_sequences_in_tool_arguments_do_not_reach_the_terminal():
    args = {"command": "echo \x1b]0;x\x07hi\x1b[2J", "cwd": "/tmp\x1bc"}

    for level in (2, 3):
        stripped = SGR.sub("", _running("shell", args, level))
        assert "\x1b" not in stripped


def test_shell_exit_line_is_dropped_and_exit_shown_only_when_nonzero():
    ok = "hello\nworld\n[exit 0, 0.2s]"
    failed = "hello\nboom\n[exit 2, 0.2s]"

    shown = SGR.sub("", _shown("shell", ok, 3))
    assert "hello" in shown and "world" in shown
    assert "exit" not in shown

    for level in (1, 2, 3):
        assert re.search(r"\bexit 2\b", SGR.sub("", _shown("shell", failed, level)))


def test_command_is_capped_by_lines_at_level_two_and_whole_at_level_three():
    script = "python3 - <<'EOF'\n" + "\n".join(f"print({n})" for n in range(30)) + "\nEOF"
    args = {"command": script}

    level2 = _plain(_running("shell", args, 2, preview=5))
    assert sum("print(" in line for line in level2) == 4

    level3 = _plain(_running("shell", args, 3, preview=5))
    assert sum("print(" in line for line in level3) == 30
    assert not any("print(" in line for line in _plain(_running("shell", args, 1)))


def test_one_transcript_marker_per_exchange_at_every_visible_level():
    args = {"file_path": "x.py"}
    for level in (1, 2, 3):
        text = _shown("read", RESULT_292, level, args=args)
        markers = [line for line in _plain(tool_display.for_transcript(text))
                   if line.startswith(tool_display.TOOL_MARKER + " ")]
        assert len(markers) == 1, level


def _registry() -> ToolRegistry:
    def lines(**_kwargs):
        return "a\nb\nc"

    def fail(**_kwargs):
        return "ERROR: no such thing"

    tools = (Tool("lines", "lines", lines, {}), Tool("fail", "fail", fail, {}))
    return ToolRegistry(tools=tools, aliases={"lines": "lines", "fail": "fail"})


def test_ui_tools_zero_prints_nothing_for_an_exchange(capsys, tmp_path, monkeypatch):
    def shown(level: int) -> str:
        turn = run(tmp_path, monkeypatch, _registry(), [[("c1", "lines", "{}")]],
                   cfg=config(tmp_path, {"TOOLS_DISPLAY": level}), sink=ExchangeConsole(), trace=True)
        assert turn.results() == {"c1": "a\nb\nc"}
        return capsys.readouterr().out

    assert shown(1) != ""
    assert shown(0) == ""


def test_level_three_read_highlights_the_file_text_and_keeps_it_all():
    result = '1|def f(x):\n2|    return "s"\n3|\n[9 total lines; continue with {}]'

    rendered = _shown("read", result, 3, args={"file_path": "x.py"}, width=80)

    shown = SGR.sub("", rendered)
    assert "def f(x):" in shown and 'return "s"' in shown
    code_row = next(row for row in rendered.splitlines() if "def" in SGR.sub("", row))
    assert SGR.search(code_row[code_row.index("def"):])


def test_a_failed_call_saved_with_a_retry_note_shows_the_error_without_it():
    # js no longer writes the note; chats saved while it did still carry it.
    result = "ERROR: You must read the file first.\n\n<retry>attempts_left=3, allowed_max_attempts=4</retry>"

    for level in (1, 2, 3):
        shown = _shown("write", result, level, width=80)
        assert "<retry>" not in shown
        assert "attempts_left" not in shown
    assert "You must read the file first." in _shown("write", result, 3, width=80)


def _traced(calls, *, level: int = 1) -> tuple[list[str], str]:
    """Trace `(name, args, result)` calls one after another on plain stdout;
    returns the header rows shown and the transcript."""
    import contextlib

    log = io.StringIO()
    telemetry = runtime.Telemetry(None, transcript_log=TranscriptLogSink([log], []))
    context = ToolContext(cwd="/tmp")
    context.config = SimpleNamespace(settings={"TOOLS_DISPLAY": level})
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        for name, args, result in calls:
            opened = console.trace_call(telemetry, context, name, args)
            console.trace_result(telemetry, context, name, result, args=args, exchange=opened)
        console.settle_tool_trace(telemetry)
    return _headers(_plain(out.getvalue())), log.getvalue()


def _traced_on_screen(calls) -> list[str]:
    """Trace `(name, args, result)` calls one after another on the screen's
    scrollback; returns the header rows it shows."""

    scroll = screen_scrollback.Scrollback()
    scroll.toggle_key = ""

    class Exchange:
        def open(self, rendered):
            self.span = scroll.exchange_open(rendered)

        def update(self, rendered, expanded=None):
            scroll.exchange_update(self.span, rendered, expanded)

        def close(self, rendered, expanded=None):
            scroll.exchange_close(self.span, rendered, expanded)

    telemetry = runtime.Telemetry(None)
    telemetry.exchange_factory = Exchange
    context = ToolContext(cwd="/tmp")
    context.config = SimpleNamespace(settings={"TOOLS_DISPLAY": 1})
    for name, args, result in calls:
        opened = console.trace_call(telemetry, context, name, args)
        console.trace_result(telemetry, context, name, result, args=args, exchange=opened)
    console.settle_tool_trace(telemetry)
    scroll.flush()
    return _headers(_plain(scroll.text))


def test_a_shell_command_is_quiet_only_when_all_of_it_looks_around():
    quiet = ("ls -la", "cd /tmp && git status | head -3", "cat a.txt; wc -l a.txt")
    loud = ("just test", "ls > listing.txt", "git status && git commit -m x", "ls\nrm -rf build")

    assert [tool_screen.call_kind("shell", {"command": command}) for command in quiet] == ["quiet"] * len(quiet)
    assert [tool_screen.call_kind("shell", {"command": command}) for command in loud] == ["command"] * len(loud)


def test_the_output_of_a_command_still_running_can_be_read():
    import threading
    import time

    from js.toolkit import shell

    context = ToolContext(cwd="/tmp")
    command = "echo first-line; sleep 30"
    worker = threading.Thread(target=shell.shell, kwargs={"command": command, "context": context})
    worker.start()
    try:
        tail = None
        deadline = time.monotonic() + 10
        while tail is None and time.monotonic() < deadline:
            tail = shell.live_tail(context, command, 6)
            time.sleep(0.05)
        assert tail is not None and tail[0] == ["first-line"]
    finally:
        shell.interrupt_inflight(context)
        worker.join(10)
    assert shell.live_tail(context, command, 6) is None


def test_ctrl_o_unfolds_a_folded_tool_row_and_folds_it_back():

    scroll = screen_scrollback.Scrollback()
    shell = "\n".join(f"out {n}" for n in range(8)) + "\n[exit 0, 0.1s]"
    folded = tool_display.render_exchange("shell", {"command": "make"}, shell, level=1, width=60)
    whole = tool_display.render_exchange("shell", {"command": "make"}, shell, level=3, width=60)
    span = scroll.exchange_open(folded)
    scroll.exchange_close(span, folded, expanded=whole)
    scroll.append("after\n")

    def rows() -> list[str]:
        return [row for row in SGR.sub("", scroll.text).splitlines() if row.strip()]

    shut = rows()
    assert "out 0" not in "".join(shut) and shut[-1] == "after"
    assert len(shut[0]) > len(SGR.sub("", folded).strip().splitlines()[0])  # the hint rides on the row
    assert scroll.toggle_all()
    opened = rows()
    assert all(f"out {n}" in "".join(opened) for n in range(8)) and opened[-1] == "after"
    scroll.toggle_all()
    assert rows() == shut


def test_a_folded_long_result_keeps_no_parsed_copy_of_it(monkeypatch):
    closed, parsed = [], []

    class Exchange:
        def open(self, rendered):
            pass

        def close(self, rendered, expanded=None):
            closed.append(expanded)

    def parse(*call):
        screen = tool_screen.tool_output(*call)
        parsed.append(weakref.ref(screen))
        return screen

    monkeypatch.setattr(console, "tool_output", parse)
    telemetry = runtime.Telemetry(None)
    telemetry.exchange_factory = Exchange
    context = ToolContext(cwd="/tmp")
    context.config = SimpleNamespace(settings={"TOOLS_DISPLAY": 1})
    args = {"command": "make"}
    result = "".join(f"line {n}\n" for n in range(500)) + "[exit 0, 0.1s]"
    opened = console.trace_call(telemetry, context, "shell", args)
    console.trace_result(telemetry, context, "shell", result, args=args, exchange=opened)
    gc.collect()

    assert parsed and all(screen() is None for screen in parsed)
    assert "line 499" in SGR.sub("", str(closed[0]))


def test_a_level_one_exchange_hands_the_screen_its_whole_form(monkeypatch):
    closed: list[tuple[str, str | None]] = []

    class Exchange:
        def open(self, rendered):
            pass

        def update(self, rendered, expanded=None):
            pass

        def close(self, rendered, expanded=None):
            closed.append((rendered, expanded))

    telemetry = runtime.Telemetry(None)
    telemetry.exchange_factory = Exchange
    context = ToolContext(cwd="/tmp")
    context.config = SimpleNamespace(settings={"TOOLS_DISPLAY": 1})
    result = "one\ntwo\nthree\n[exit 0, 0.1s]"
    opened = console.trace_call(telemetry, context, "shell", {"command": "make"})
    console.trace_result(telemetry, context, "shell", result, args={"command": "make"}, exchange=opened)
    for name in ("read", "read"):
        opened = console.trace_call(telemetry, context, name, {"path": "/w/a.py"})
        console.trace_result(telemetry, context, name, "1|alpha_line", args={"path": "/w/a.py"}, exchange=opened)
    console.settle_tool_trace(telemetry)
    assert closed and all(expanded for _, expanded in closed)
    assert "one" in SGR.sub("", closed[0][1]) and "alpha_line" in SGR.sub("", closed[-1][1])


def test_a_quiet_call_still_running_when_a_loud_one_starts_keeps_its_whole_form():
    closed: list[tuple[str, str | None]] = []

    class Exchange:
        def open(self, rendered):
            pass

        def update(self, rendered, expanded=None):
            pass

        def close(self, rendered, expanded=None):
            closed.append((SGR.sub("", rendered), expanded and SGR.sub("", expanded)))

    telemetry = runtime.Telemetry(None)
    telemetry.exchange_factory = Exchange
    context = ToolContext(cwd="/tmp")
    context.config = SimpleNamespace(settings={"TOOLS_DISPLAY": 1})
    read_args, shell_args = {"path": "/w/a.py"}, {"command": "make"}
    reading = console.trace_call(telemetry, context, "read", read_args)
    making = console.trace_call(telemetry, context, "shell", shell_args)
    console.trace_result(telemetry, context, "read", "1|alpha_line", args=read_args, exchange=reading)
    console.trace_result(telemetry, context, "shell", "ok\n[exit 0, 0.1s]",
                          args=shell_args, exchange=making)
    console.settle_tool_trace(telemetry)
    reads = [expanded for rendered, expanded in closed if " read " in rendered]
    assert reads and reads[0] and "alpha_line" in reads[0]


def test_a_failed_repeat_of_a_quiet_call_leaves_the_earlier_result_in_the_whole_form():
    closed: list[str | None] = []

    class Exchange:
        def open(self, rendered):
            pass

        def update(self, rendered, expanded=None):
            pass

        def close(self, rendered, expanded=None):
            closed.append(expanded and SGR.sub("", expanded))

    telemetry = runtime.Telemetry(None)
    telemetry.exchange_factory = Exchange
    context = ToolContext(cwd="/tmp")
    context.config = SimpleNamespace(settings={"TOOLS_DISPLAY": 1})
    one, two = {"path": "/w/a.py"}, {"path": "/w/a.py"}
    first = console.trace_call(telemetry, context, "read", one)
    console.trace_result(telemetry, context, "read", "1|alpha_line", args=one, exchange=first)
    again = console.trace_call(telemetry, context, "read", two)
    console.trace_result(telemetry, context, "read", "ERROR: gone", args=two, exchange=again)
    console.settle_tool_trace(telemetry)
    assert any(expanded and "alpha_line" in expanded for expanded in closed), closed


def test_a_resumed_tool_row_folds_with_its_whole_form_like_a_live_one(monkeypatch, tmp_path, capsys):
    from repl_driver import type_into_js

    from js import memory, screen, session_store

    closed: list[str | None] = []

    class Exchange:
        def open(self, rendered):
            pass

        def update(self, rendered, expanded=None):
            pass

        def close(self, rendered, expanded=None):
            closed.append(expanded)

    output = "\n".join(f"line {n}" for n in range(20)) + "\n[exit 0, 0.1s]"
    messages = [
        {"role": "user", "content": "build it"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "c1", "function": {"name": "shell", "arguments": '{"command": "make"}'}}]},
        {"role": "tool", "tool_call_id": "c1", "content": output},
        {"role": "assistant", "content": "done"},
    ]
    monkeypatch.chdir(tmp_path)
    session = session_store.folder_for(tmp_path) / "resumed" / "session.jsonl"
    session.parent.mkdir(parents=True)
    for message in messages:
        memory.append_message(session, message)
    # The screen draws a tool exchange through this; the resumed one is recorded.
    monkeypatch.setattr(screen, "ScreenExchange", lambda *_args: Exchange())
    assert type_into_js(monkeypatch, [], "--session", "resumed") == 0
    assert closed and closed[0] and all(f"line {n}" in SGR.sub("", closed[0]) for n in range(20))
    shown = SGR.sub("", capsys.readouterr().out)
    assert "build it" in shown and "done" in shown


def test_a_finished_quiet_call_unfolds_before_its_run_ends(monkeypatch):

    scroll = screen_scrollback.Scrollback()
    scroll.toggle_key = "c-o"

    class Exchange:
        def open(self, rendered):
            self.span = scroll.exchange_open(rendered)

        def update(self, rendered, expanded=None):
            scroll.exchange_update(self.span, rendered, expanded)

        def close(self, rendered, expanded=None):
            scroll.exchange_close(self.span, rendered, expanded)

    telemetry = runtime.Telemetry(None)
    telemetry.exchange_factory = Exchange
    context = ToolContext(cwd="/tmp")
    context.config = SimpleNamespace(settings={"TOOLS_DISPLAY": 1})
    for _ in range(2):
        opened = console.trace_call(telemetry, context, "read", {"path": "/w/a.py"})
        console.trace_result(telemetry, context, "read", "1|alpha_line", args={"path": "/w/a.py"}, exchange=opened)
    assert scroll.toggle_all()
    assert "alpha_line" in SGR.sub("", scroll.text)


def test_the_transcript_keeps_every_call_whole_at_every_level():
    shell = "first_out\nsecond_out\nthird_out\n[exit 0, 0.1s]"
    for level in (1, 2):
        _, transcript = _traced([
            ("shell", {"command": "make"}, shell),
            ("read", {"file_path": "/w/alpha.py"}, "1|alpha_line"),
        ], level=level)
        for kept in ("first_out", "second_out", "third_out", "alpha_line"):
            assert kept in transcript, (level, kept)


def test_a_long_run_of_quiet_calls_renders_each_call_a_fixed_number_of_times(monkeypatch):
    real = tool_display.render_exchange
    count = [0]

    def counting(*args, **kwargs):
        count[0] += 1
        return real(*args, **kwargs)

    monkeypatch.setattr(tool_display, "render_exchange", counting)

    def renders(calls: int) -> int:
        count[0] = 0
        _traced_on_screen([("read", {"file_path": f"/w/f{n}.py"}, f"1|line {n}") for n in range(calls)])
        return count[0]

    assert renders(32) <= 4 * renders(8) + 4


def test_a_quiet_call_shown_only_when_it_returns_unfolds_at_once():
    # A call made inside a kernel cell reaches the trace only with its result.

    scroll = screen_scrollback.Scrollback()
    scroll.toggle_key = "c-o"

    class Exchange:
        def open(self, rendered):
            self.span = scroll.exchange_open(rendered)

        def update(self, rendered, expanded=None):
            scroll.exchange_update(self.span, rendered, expanded)

        def close(self, rendered, expanded=None):
            scroll.exchange_close(self.span, rendered, expanded)

    telemetry = runtime.Telemetry(None)
    telemetry.exchange_factory = Exchange
    context = ToolContext(cwd="/tmp")
    context.config = SimpleNamespace(settings={"TOOLS_DISPLAY": 1})
    console.trace_result(telemetry, context, "read", "1|nested_line", args={"path": "/w/a.py"})
    assert scroll.toggle_all()
    assert "nested_line" in SGR.sub("", scroll.text)


def test_plain_stdout_keeps_what_tools_display_hides_and_shows_a_subagent_start():
    import contextlib

    log = io.StringIO()
    telemetry = runtime.Telemetry(None, transcript_log=TranscriptLogSink([log], []))
    context = ToolContext(cwd="/tmp")
    context.config = SimpleNamespace(settings={"TOOLS_DISPLAY": 1, "TOOLS_PREVIEW_LINES": 3})
    big = "\n".join(f"line {n}" for n in range(500))
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        opened = console.trace_call(telemetry, context, "fetch_all", {"url": "x"})
        console.trace_result(telemetry, context, "fetch_all", big, args={"url": "x"}, exchange=opened)
        tasks = {"tasks": ["review 9b142f1"]}
        opened = console.trace_call(telemetry, context, "coder", tasks)
        started = _plain(out.getvalue())
        console.trace_result(telemetry, context, "coder", "verdict: problem", args=tasks, exchange=opened)
        console.settle_tool_trace(telemetry)

    shown = _plain(out.getvalue())
    assert "line 2" in "\n".join(shown) and "line 3" not in "\n".join(shown)
    assert "line 499" in log.getvalue()
    assert any("coder" in row for row in started)


@pytest.mark.parametrize("rail", ["▌", "|"])
def test_a_fold_hint_never_splits_a_header_that_wraps(rail, monkeypatch):
    monkeypatch.setattr(text_layout, "block_width", lambda: 60)
    fset.bind_settings({"EXCHANGE_RAIL": rail})
    try:
        scroll = screen_scrollback.Scrollback()
        scroll.toggle_key = "F9"
        args = {"command": "echo ab " + "c" * 50}
        span = scroll.exchange_open(tool_display.render_exchange("shell", args, "ok", level=2, width=60))
        scroll.exchange_close(span, tool_display.render_exchange("shell", args, "ok", level=2, width=60),
                              tool_display.render_exchange("shell", args, "ok", level=3, width=60))
        header, following = SGR.sub("", scroll.text).strip("\n").split("\n")[:2]
    finally:
        fset.bind_settings(None)
    assert header.endswith("echo ab") and following.endswith("c" * 50)
