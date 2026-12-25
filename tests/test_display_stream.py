"""Answer Display: finished Markdown blocks commit once, the last block is live,
and output that is not a terminal is plain text."""

from __future__ import annotations

import asyncio
import io
import re
from dataclasses import replace

from repl_driver import run_async
from wcwidth import wcswidth

from js import (
    control_sequences,
    display,
    fset,
    resume_view,
    rich_text,
    screen_scrollback,
    text_layout,
    tool_display,
)
from js.config import from_env

ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")

ANSWER = """Here are three snippets.

```python
alpha_one = 1
```

Then the second.

```python
beta_two = 2
```

```python
gamma_three = 3
```

Done.
"""


class RecordingLive:
    def __init__(self) -> None:
        self.events: list[tuple[str, str]] = []

    def width(self) -> int:
        return 60

    def update(self, rendered: str) -> None:
        self.events.append(("update", rendered))

    def commit(self, rendered: str) -> None:
        self.events.append(("commit", rendered))

    def shown(self) -> bool:
        return True


def _stream(text: str, sink: display.Display, size: int = 5) -> None:
    for start in range(0, len(text), size):
        sink.chunk(text[start:start + size])
    sink.finish()


def test_three_fenced_blocks_each_render_once_and_are_never_redrawn():
    live = RecordingLive()
    _stream(ANSWER, display.Display(lambda _text: None, live=live, refresh_s=0))

    commits = [text for kind, text in live.events if kind == "commit"]
    for name in ("alpha_one", "beta_two", "gamma_three"):
        holding = [text for text in commits if name in ANSI.sub("", text)]
        assert len(holding) == 1, name
        # Drawn by render_code_fence as received, in syntax colour.
        assert f"{name} = " in ANSI.sub("", holding[0]), name
        committed_at = live.events.index(("commit", holding[0]))
        later_updates = [text for kind, text in live.events[committed_at + 1:] if kind == "update"]
        assert not any(name in ANSI.sub("", text) for text in later_updates), name
    # Everything the stream carried ends up committed.
    plain = ANSI.sub("", "".join(commits))
    for words in ("Here are three snippets.", "Then the second.", "Done."):
        assert words in plain


def test_text_the_throttle_held_back_is_drawn_when_no_more_text_comes():
    live = RecordingLive()

    async def stream_then_go_quiet() -> None:
        sink = display.Display(lambda _text: None, live=live, refresh_s=0.02)
        sink.chunk("swarm-pick unt")
        sink.chunk("ouched.")
        await asyncio.sleep(0.2)

    asyncio.run(stream_then_go_quiet())

    assert "swarm-pick untouched." in ANSI.sub("", live.events[-1][1])


def test_an_answer_drawn_in_parts_is_the_one_drawn_at_its_end():
    code = "\n".join(f"def step_{n}(value):\n    return value + {n}\n" for n in range(400))
    paragraph = "Some **words** and `code` in it.\n\n- one\n- two\n\n"
    text = f"{paragraph * 9}```python\n{code}```\n\n{paragraph * 9}See [the docs][1].\n\n{paragraph}[1]: https://example.org/docs\n"

    async def steadily(sink: display.Display) -> None:
        for start in range(0, len(text), 200):
            sink.chunk(text[start:start + 200])
            await asyncio.sleep(0.001)
        sink.finish()

    whole, live = RecordingLive(), RecordingLive()
    display.Display(lambda _text: None, live=whole, refresh_s=60)._commit(text)
    asyncio.run(steadily(display.Display(lambda _text: None, live=live, refresh_s=0.003)))
    commits = [drawn for kind, drawn in live.events if kind == "commit"]

    assert "".join(commits) == whole.events[0][1]
    # What is finished is not drawn again: the live part stays short.
    assert max(drawn.count("\n") for kind, drawn in live.events if kind == "update") < len(text.split("\n")) / 2


def test_not_a_terminal_writes_plain_bytes_as_they_arrive():
    out = io.StringIO()
    sink = display.Display.for_stream(out)
    sink.chunk("**bold** and `code`\x1b[31m")
    assert out.getvalue() == "**bold** and `code`"
    sink.chunk(" end")
    sink.finish()

    assert out.getvalue() == "**bold** and `code` end\n"


def test_markdown_off_on_a_terminal_writes_plain_bytes():
    class Tty(io.StringIO):
        def isatty(self) -> bool:
            return True

    out = Tty()
    display.print_answer("# Title\n\ntext", out, markdown=False)

    assert out.getvalue() == "# Title\n\ntext\n"


def test_scrollback_live_answer_is_replaced_until_committed():
    scrollback = screen_scrollback.Scrollback()
    scrollback.append("before\n")
    reply = scrollback.reply()
    reply.update("a\n")
    reply.update("ab\n")
    reply.commit("AB\n")
    reply.update("next\n")
    reply.commit("NEXT\n")
    reply.end()
    scrollback.append("after\n")

    assert scrollback.text == "before\nAB\nNEXT\nafter\n"


def test_scrollback_live_answer_follows_a_reasoning_block_being_folded():
    scrollback = screen_scrollback.Scrollback()
    block = scrollback.reasoning()
    block.append("thinking hard\nstill thinking\n")
    reply = scrollback.reply()
    reply.update("x\n")
    scrollback.toggle(block)
    reply.update("xy\n")
    reply.commit("XY\n")

    text = scrollback.text
    assert text.endswith("XY\n")
    assert "still thinking" not in text
    assert text.count("XY") == 1
    assert "xy" not in text and "\nx\n" not in text


def test_tty_live_redraws_only_the_rows_it_wrote():
    written: list[str] = []
    live = display.TtyLive(written.append)

    live.update("one\ntwo\n")
    live.commit("final\n")

    # The commit moves up over exactly the two live rows and erases below them.
    assert written[-2] == "\x1b[2F\x1b[J"
    assert written[-1] == "final\n"


def test_print_answer_to_a_pipe_is_plain_bytes():
    out = io.StringIO()

    display.print_answer("# Heading\n\n```python\nx = 1\n```\n\x1b]0;title\x07tail", out)

    assert out.getvalue() == "# Heading\n\n```python\nx = 1\n```\ntail\n"


class _Tty(io.StringIO):
    def isatty(self) -> bool:
        return True


class _Log:
    def __init__(self) -> None:
        self.text = ""

    def emit(self, event) -> None:
        self.text += dict(event.fields)["text"]

    def flush(self) -> None:
        pass


def test_line_separator_in_a_paragraph_does_not_cut_the_block():
    """U+2028 survives clean(); markdown-it numbers lines by \\n only, so the
    commit must slice by \\n too or a block is cut in the middle."""
    live = RecordingLive()
    text = "First para has\u2028a line separator\u2028in it.\n\nSecond para.\n\nThird.\n"
    _stream(text, display.Display(lambda _text: None, live=live, refresh_s=0), size=3)
    commits = [ANSI.sub("", t) for kind, t in live.events if kind == "commit"]
    holding = [t for t in commits if "First para" in t]
    assert len(holding) == 1
    assert "in it." in holding[0]
    plain = "".join(commits)
    for words in ("Second para.", "Third."):
        assert plain.count(words) == 1


def test_a_tools_name_is_cleaned_wherever_it_is_drawn():
    evil = "evil\x1b]0;PWNED\x07\x1b[2J"
    out = (tool_display.render_exchange(evil, {}, width=80) + tool_display.render_exchange(evil, {}, "ok", width=80)
           + tool_display.render_run([tool_display.RunCall(evil, {})]))
    assert "PWNED" not in out and "\x1b[2J" not in out and "\x07" not in out
    assert "evil" in out


def test_a_tool_message_without_an_id_is_not_shown_under_a_call_without_one(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    cfg = replace(from_env(), session_file=tmp_path / "session.jsonl")
    cfg.settings["RESUME_EXCHANGES"] = 1
    cfg.settings["DEBUG"] = True
    messages = [
        {"role": "user", "content": "RESUMED_PROMPT"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": None, "function": {"name": "shell", "arguments": "{\"command\": \"ls\"}"}}]},
        {"role": "tool", "tool_call_id": None, "content": "ORPHAN_RESULT"},
    ]
    exchanges: list[str] = []
    for name in ("update", "close"):
        def record(self, *args, _real=getattr(screen_scrollback.Exchange, name)):
            exchanges.extend(arg for arg in args if isinstance(arg, str))
            return _real(self, *args)
        monkeypatch.setattr(screen_scrollback.Exchange, name, record)
    run_async(monkeypatch, cfg, [], messages=messages)
    shown = capsys.readouterr().out + "".join(exchanges)
    assert "RESUMED_PROMPT" in shown
    assert "ORPHAN_RESULT" not in shown


# One of every class of sequence the escape parser knows, some cut short.


def test_an_open_tool_exchange_is_redrawn_where_it_stands_after_later_text():
    scrollback = screen_scrollback.Scrollback()
    scrollback.append("before\n")
    span = scrollback.exchange("running\n")
    scrollback.append("after\n")

    span.update("running\nits output\n")
    scrollback.flush()
    assert scrollback.text == "before\nrunning\nits output\nafter\n"

    span.close("finished\n")
    scrollback.flush()
    assert scrollback.text == "before\nfinished\nafter\n"


def test_streaming_reasoning_rewraps_only_its_open_paragraph(monkeypatch):
    wrapped: list[int] = []
    real = text_layout.wrap_words

    def counting(text: str, width: int) -> str:
        wrapped.append(len(text))
        return real(text, width)

    monkeypatch.setattr(text_layout, "wrap_words", counting)
    scroll = screen_scrollback.Scrollback()
    block = scroll.reasoning()
    text = "".join(f"paragraph {n} " + "x" * 30 + "\n" for n in range(200))
    for start in range(0, len(text), 10):
        block.append(text[start:start + 10])
    assert sum(wrapped) < 8 * len(text), (sum(wrapped), len(text))
    assert control_sequences.clean(scroll.text).count("paragraph") == 200


def test_plain_streaming_shows_each_full_row_of_an_unbroken_run_as_it_arrives(monkeypatch):
    monkeypatch.setattr(text_layout, "terminal_width", lambda: 40)
    for char in ("漢", "x"):
        out = io.StringIO()
        sink = display.Display(out.write)
        sink.speaker(*display.agent_speaker())
        for _ in range(120):
            sink.chunk(char)
        shown = ANSI.sub("", out.getvalue())
        assert shown.count(char) >= 60, (char, shown)  # the full rows are out before the turn ends
        sink.finish()
        assert ANSI.sub("", out.getvalue()).count(char) == 120


def test_a_markdown_table_cell_wraps_instead_of_losing_its_tail(monkeypatch):
    monkeypatch.setattr(text_layout, "terminal_width", lambda: 40)
    live = RecordingLive()
    live.width = lambda: 39
    sink = display.Display(lambda _text: None, live=live, refresh_s=0)
    sink.speaker(*display.agent_speaker())
    _stream("| a | b |\n|---|---|\n| short | " + "x" * 26 + "TAIL |\n", sink, size=200)
    shown = "".join(text for kind, text in live.events if kind == "commit")
    assert "TAIL" in "".join(ANSI.sub("", shown).split()) and "…" not in ANSI.sub("", shown)
    # A terminal draws an emoji of several characters as one, and the columns after it stay in line.
    out: list[str] = []
    sink = display.Display(out.append, live=display.TtyLive(out.append))
    _stream("| a | b |\n|---|--:|\n| ⚠️ | END |\n| 👩‍💻 | END |\n| 1 | ⚠️ END |\n", sink, size=200)
    rows = [row for row in ANSI.sub("", "".join(out)).split("\n") if "END" in row]
    assert rows and len({wcswidth(row[:row.index("END")]) for row in rows}) == 1, rows
    # So do they beside a column narrowed to several rows of them.
    for width in range(12, 40):
        drawn = rich_text.render_markdown(f"| a | b |\n|---|---|\n| {'⚠️' * 12} | END |\n", width,
                                          measure=text_layout.joined_cells)
        rows = ANSI.sub("", drawn).split("\n")
        assert max(map(wcswidth, rows)) <= width, (width, drawn)


def test_rendered_prose_shows_every_character_of_its_source():
    # A command copied off the screen must run as the model wrote it.
    for source in (
        'case "$out" in *FLIPPED*|"choice "*" conf=0."[0-6]*) echo a;; esac',
        "a *b* _d_ ~~e~~ x_y_z",
        "ls **/*.py **/*.md",
        r"grep \. \* \\ \$HOME",
        "a &amp; b &lt;",
        "use <program> to run <foo/>",
        "<div>\nhi\n</div>",
    ):
        assert ANSI.sub("", rich_text.render_markdown(source, 400)).rstrip("\n") == source


def test_a_style_rich_cannot_read_is_no_style():
    names = ("MARKDOWN_HEADING_TWO_STYLE", "EXCHANGE_HEADER_STYLE", "EXCHANGE_ARGUMENT_STYLE")
    drawn = []
    try:
        for style in ("", "underlined"):
            fset.bind_settings(dict.fromkeys(names, style))
            drawn.append((rich_text.render_markdown("## a", 40), tool_display.render_exchange("shell", {"command": "ls"}, "x", width=40)))
    finally:
        fset.bind_settings(None)
    assert drawn[0] == drawn[1]


def test_strong_emphasis_keeps_its_words():
    rendered = rich_text.render_markdown("**js:** done", 400)
    assert ANSI.sub("", rendered).replace("*", "").rstrip("\n") == "js: done"


def test_the_resumed_tail_leaves_out_jss_own_request_to_go_on():
    messages = [
        {"role": "user", "content": "write the report"},
        {"role": "assistant", "content": "part one"},
        {"role": "user", "content": "NUDGE", "resume_nudge": True},
        {"role": "assistant", "content": "part two"},
        {"role": "user", "content": "a task finished: WAKE", "author": "js"},
        {"role": "assistant", "content": "part three"},
    ]
    shown = "".join(text for kind, text in resume_view.resume_parts(messages, 2) if kind != "call")
    assert "write the report" in shown and all(f"part {n}" in shown for n in ("one", "two", "three"))
    assert "NUDGE" not in shown and "WAKE" not in shown


def test_a_line_of_its_own_waits_for_the_answers_that_stream():
    out = io.StringIO()
    first, second = (display.Display.for_stream(out, markdown=False) for _ in range(2))
    first.chunk("one ")
    second.chunk("two ")
    display.between_answers(lambda: out.write("LINE\n"))
    first.end()
    second.chunk("more")
    second.end()
    display.between_answers(lambda: out.write("LATER\n"))
    assert out.getvalue().splitlines()[-2:] == ["LINE", "LATER"]
