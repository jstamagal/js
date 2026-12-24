"""Tool exchanges as the screen draws them, and control-byte cleaning."""

from __future__ import annotations

import gc
import io
import re
import weakref
from types import SimpleNamespace

import pytest
from repl_driver import pane_on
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

SGR = re.compile(r"\x1b\[[0-9;]*m")

RESULT_292 = "\n".join(f"{index}|row {index} of the file" for index in range(1, 293))


def _plain(text: str) -> list[str]:
    """The rows of `text` without colour or the exchange rail; blank rows dropped."""
    rows = [row.removeprefix(fset.setting_value("EXCHANGE_RAIL")).removeprefix(" ") for row in SGR.sub("", text).splitlines()]
    return [row for row in rows if row.strip()]


def _shown(name: str, result, *, args=None, **options) -> str:
    """A finished exchange."""
    return tool_display.render_exchange(name, args, result, **options)


def _running(name: str, args, **options) -> str:
    """An exchange whose call has not returned."""
    return tool_display.render_exchange(name, args, **options)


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
        rows = _plain(_shown(f"pi_{name}", "ok"))
        assert rows[0].split()[1] == f"pi:{name}"
    assert _plain(_running("fs_search", {}))[0].split()[1] == "fs_search"


def test_a_long_result_is_drawn_whole():
    shown = "\n".join(_plain(_shown("read", RESULT_292, width=200)))
    assert all(f"row {index} of the file" in shown for index in range(1, 293))


def test_result_with_escape_sequences_and_nul_bytes_leaves_the_terminal_sane():
    hostile = "ok\x1b]0;pwned\x07\x1b[2J\x1bc\x00\x0e\x9b1mdone\n\x1b(0lqk\x1b[?1049h"

    failed = tool_display.RunCall("shell", {"command": hostile})
    failed.finish(tool_screen.tool_output("shell", hostile + "[exit 1, 0.1s]"), None)
    for out in (_shown("shell", hostile), tool_display.render_run([failed])):
        # Only the renderer's own colour sequences remain.
        stripped = SGR.sub("", out)
        assert "\x1b" not in stripped
        assert not re.search(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", stripped)
    assert "okdone" in SGR.sub("", _shown("shell", hostile))


def test_escape_sequences_in_tool_arguments_do_not_reach_the_terminal():
    args = {"command": "echo \x1b]0;x\x07hi\x1b[2J", "cwd": "/tmp\x1bc"}

    assert "\x1b" not in SGR.sub("", _running("shell", args))


def test_shell_exit_line_is_dropped_and_exit_shown_only_when_nonzero():
    ok = "hello\nworld\n[exit 0, 0.2s]"
    failed = "hello\nboom\n[exit 2, 0.2s]"

    shown = SGR.sub("", _shown("shell", ok))
    assert "hello" in shown and "world" in shown
    assert "exit" not in shown

    assert re.search(r"\bexit 2\b", SGR.sub("", _shown("shell", failed)))


def test_a_long_program_is_drawn_whole():
    script = "python3 - <<'EOF'\n" + "\n".join(f"print({n})" for n in range(30)) + "\nEOF"
    assert sum("print(" in line for line in _plain(_running("shell", {"command": script}))) == 30


def _registry() -> ToolRegistry:
    def lines(**_kwargs):
        return "a\nb\nc"

    def fail(**_kwargs):
        return "ERROR: no such thing"

    tools = (Tool("lines", "lines", lines, {}), Tool("fail", "fail", fail, {}))
    return ToolRegistry(tools=tools, aliases={"lines": "lines", "fail": "fail"})


def test_a_call_is_counted_and_while_debugging_drawn_whole(capsys, tmp_path, monkeypatch):
    def shown(debug: bool) -> str:
        turn = run(tmp_path, monkeypatch, _registry(), [[("c1", "lines", "{}")]],
                   cfg=config(tmp_path, {"DEBUG": debug}), sink=ExchangeConsole(), trace=True)
        assert turn.results() == {"c1": "a\nb\nc"}
        return SGR.sub("", capsys.readouterr().out)

    assert len(_plain(shown(False))) == 1
    assert len(_plain(shown(True))) > 3


def test_a_read_highlights_the_file_text_and_keeps_it_all():
    result = '1|def f(x):\n2|    return "s"\n3|\n[9 total lines; continue with {}]'

    rendered = _shown("read", result, args={"file_path": "x.py"}, width=80)

    shown = SGR.sub("", rendered)
    assert "def f(x):" in shown and 'return "s"' in shown
    code_row = next(row for row in rendered.splitlines() if "def" in SGR.sub("", row))
    assert SGR.search(code_row[code_row.index("def"):])


def test_a_failed_call_saved_with_a_retry_note_shows_the_error_without_it():
    # js no longer writes the note; chats saved while it did still carry it.
    result = "ERROR: You must read the file first.\n\n<retry>attempts_left=3, allowed_max_attempts=4</retry>"

    shown = _shown("write", result, width=80)
    assert "<retry>" not in shown and "attempts_left" not in shown
    assert "You must read the file first." in shown


def _traced(calls) -> list[str]:
    """Trace `(name, args, result)` calls one after another on plain stdout;
    returns the header rows shown."""
    import contextlib

    telemetry = runtime.Telemetry(None)
    context = ToolContext(cwd="/tmp")
    context.config = SimpleNamespace(settings={"DEBUG": True})
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        for name, args, result in calls:
            opened = console.trace_call(telemetry, context, name, args)
            console.trace_result(telemetry, context, name, result, args=args, exchange=opened)
        console.settle_tool_trace(telemetry)
    return _headers(_plain(out.getvalue()))


def _traced_on_screen(calls) -> list[str]:
    """Trace `(name, args, result)` calls one after another on the screen's
    scrollback; returns the header rows it shows."""

    scroll = screen_scrollback.Scrollback()
    scroll.toggle_key = ""

    telemetry = runtime.Telemetry(None)
    telemetry.pane = pane_on(scroll)
    context = ToolContext(cwd="/tmp")
    context.config = SimpleNamespace(settings={})
    for name, args, result in calls:
        opened = console.trace_call(telemetry, context, name, args)
        console.trace_result(telemetry, context, name, result, args=args, exchange=opened)
    console.settle_tool_trace(telemetry)
    scroll.flush()
    return _headers(_plain(scroll.text))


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
        context.stops.stop()
        worker.join(10)
    assert shell.live_tail(context, command, 6) is None


def test_ctrl_o_unfolds_a_folded_tool_row_and_folds_it_back():

    scroll = screen_scrollback.Scrollback()
    shell = "\n".join(f"out {n}" for n in range(8)) + "\n[exit 0, 0.1s]"
    folded = "  ran 1 command\n"
    whole = tool_display.render_exchange("shell", {"command": "make"}, shell, width=60)
    span = scroll.exchange(folded)
    span.close(folded, expanded=whole)
    scroll.append("after\n")
    scroll.mark_on_screen(0, scroll.line_count)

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
        def update(self, rendered, expanded=None):
            pass

        def close(self, rendered, expanded=None):
            closed.append(expanded)

    def parse(*call):
        screen = tool_screen.tool_output(*call)
        parsed.append(weakref.ref(screen))
        return screen

    monkeypatch.setattr(console, "tool_output", parse)
    telemetry = runtime.Telemetry(None)
    telemetry.pane = SimpleNamespace(exchange=Exchange)
    context = ToolContext(cwd="/tmp")
    context.config = SimpleNamespace(settings={})
    args = {"command": "make"}
    result = "".join(f"line {n}\n" for n in range(500)) + "[exit 0, 0.1s]"
    opened = console.trace_call(telemetry, context, "shell", args)
    console.trace_result(telemetry, context, "shell", result, args=args, exchange=opened)
    console.settle_tool_trace(telemetry)
    gc.collect()

    assert parsed and all(screen() is None for screen in parsed)
    assert "line 499" in SGR.sub("", str(closed[0]))


def test_a_run_hands_the_screen_its_whole_form(monkeypatch):
    closed: list[tuple[str, str | None]] = []

    class Exchange:
        def open(self, rendered):
            pass

        def update(self, rendered, expanded=None):
            pass

        def close(self, rendered, expanded=None):
            closed.append((rendered, expanded))

    telemetry = runtime.Telemetry(None)
    telemetry.pane = SimpleNamespace(exchange=Exchange)
    context = ToolContext(cwd="/tmp")
    context.config = SimpleNamespace(settings={})
    result = "one\ntwo\nthree\n[exit 0, 0.1s]"
    opened = console.trace_call(telemetry, context, "shell", {"command": "make"})
    console.trace_result(telemetry, context, "shell", result, args={"command": "make"}, exchange=opened)
    for name in ("read", "read"):
        opened = console.trace_call(telemetry, context, name, {"path": "/w/a.py"})
        console.trace_result(telemetry, context, name, "1|alpha_line", args={"path": "/w/a.py"}, exchange=opened)
    console.settle_tool_trace(telemetry)
    assert closed and all(expanded for _, expanded in closed)
    assert "one" in SGR.sub("", str(closed[0][1])) and "alpha_line" in SGR.sub("", str(closed[-1][1]))


def test_a_quiet_call_still_running_when_a_loud_one_starts_keeps_its_whole_form():
    closed: list[tuple[str, str | None]] = []

    class Exchange:
        def open(self, rendered):
            pass

        def update(self, rendered, expanded=None):
            pass

        def close(self, rendered, expanded=None):
            closed.append((SGR.sub("", rendered), expanded and SGR.sub("", str(expanded))))

    telemetry = runtime.Telemetry(None)
    telemetry.pane = SimpleNamespace(exchange=Exchange)
    context = ToolContext(cwd="/tmp")
    context.config = SimpleNamespace(settings={})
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
            closed.append(expanded and SGR.sub("", str(expanded)))

    telemetry = runtime.Telemetry(None)
    telemetry.pane = SimpleNamespace(exchange=Exchange)
    context = ToolContext(cwd="/tmp")
    context.config = SimpleNamespace(settings={})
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
    monkeypatch.setattr(screen.Pane, "exchange", lambda _pane: Exchange())
    assert type_into_js(monkeypatch, [], "--session", "resumed") == 0
    assert closed and closed[0] and all(f"line {n}" in SGR.sub("", str(closed[0])) for n in range(20))
    shown = SGR.sub("", capsys.readouterr().out)
    assert "build it" in shown and "done" in shown


def test_a_finished_call_unfolds_before_its_run_ends(monkeypatch):

    scroll = screen_scrollback.Scrollback()
    scroll.toggle_key = "c-o"

    telemetry = runtime.Telemetry(None)
    telemetry.pane = pane_on(scroll)
    context = ToolContext(cwd="/tmp")
    context.config = SimpleNamespace(settings={})
    for _ in range(2):
        opened = console.trace_call(telemetry, context, "read", {"path": "/w/a.py"})
        console.trace_result(telemetry, context, "read", "1|alpha_line", args={"path": "/w/a.py"}, exchange=opened)
    assert scroll.toggle_all()
    assert "alpha_line" in SGR.sub("", scroll.text)


def test_a_long_run_of_calls_renders_each_call_a_fixed_number_of_times(monkeypatch):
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


def test_a_call_shown_only_when_it_returns_unfolds_at_once():
    # A call made inside a kernel cell reaches the trace only with its result.

    scroll = screen_scrollback.Scrollback()
    scroll.toggle_key = "c-o"

    telemetry = runtime.Telemetry(None)
    telemetry.pane = pane_on(scroll)
    context = ToolContext(cwd="/tmp")
    context.config = SimpleNamespace(settings={})
    console.trace_result(telemetry, context, "read", "1|nested_line", args={"path": "/w/a.py"})
    assert scroll.toggle_all()
    assert "nested_line" in SGR.sub("", scroll.text)


def test_plain_stdout_gets_one_row_for_the_calls_of_each_reply():
    import contextlib

    telemetry = runtime.Telemetry(None)
    stats = dict(label="", elapsed_s=1.0, finish="tool_calls", tool_calls=2, tokens=9, first_token_s=None, generation_s=0.5,
                 prompt_tokens=9, cached_tokens=0, debug=False)
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        for name, args, result in (("fetch", {"url": "x"}, "page"), ("task", {"agent_id": "coder", "tasks": ["a"]}, "ERROR: no such agent")):
            call = console.trace_call(telemetry, ToolContext(cwd="/tmp"), name, args)
            console.trace_result(telemetry, ToolContext(cwd="/tmp"), name, result, args=args, exchange=call)
        assert out.getvalue() == ""
        console.emit_event(telemetry, "call_stats", **stats)  # the next reply is in
        first = _plain(out.getvalue())
        call = console.trace_call(telemetry, ToolContext(cwd="/tmp"), "fetch", {"url": "y"})
        console.trace_result(telemetry, ToolContext(cwd="/tmp"), "fetch", "page", args={"url": "y"}, exchange=call)
        console.settle_tool_trace(telemetry)

    assert "1 page" in first[0] and "1 subagent" in first[0] and "1 failed" in first[0]
    assert "no such agent" in first[-1] and len(first) == 3
    [second] = _plain(out.getvalue())[3:]
    assert "1 page" in second


@pytest.mark.parametrize("rail", ["▌", "|"])
def test_a_fold_hint_never_splits_a_header_that_wraps(rail, monkeypatch):
    monkeypatch.setattr(text_layout, "block_width", lambda: 60)
    fset.bind_settings({"EXCHANGE_RAIL": rail})
    try:
        scroll = screen_scrollback.Scrollback()
        scroll.toggle_key = "F9"
        args = {"command": "echo ab " + "c" * 50}
        span = scroll.exchange(tool_display.render_exchange("shell", args, "ok", width=60))
        span.close(tool_display.render_exchange("shell", args, "ok", width=60), "the whole form\n")
        header, following = SGR.sub("", scroll.text).strip("\n").split("\n")[:2]
    finally:
        fset.bind_settings(None)
    assert header.endswith("echo ab") and following.endswith("c" * 50)


def test_rows_are_drawn_the_same_once_the_working_directory_is_gone(tmp_path, monkeypatch):
    """js-vkpw: a command may delete the directory js was started in."""
    here = tmp_path / "gone"
    here.mkdir()
    monkeypatch.chdir(here)
    monkeypatch.setattr(tool_display.STOCK_CONTEXT, "cwd", here)
    monkeypatch.setattr(fset, "LOOKUP_S", 0.0)

    def drawn() -> list[str]:
        return [_shown("read", "1|x = 1", args={"path": str(here / "notes.py")}), msgs.NO_JOBS.line()]

    before = drawn()
    assert "notes.py" in before[0] and str(here) not in before[0]
    here.rmdir()
    assert drawn() == before
