"""Reasoning has its own live display channel and remains in session history."""

import asyncio
import io
import json

import ai
import ai.types.events as events
import httpx2
import pytest
from repl_driver import pane_on
from turn_driver import js, one_turn

from js import (
    config,
    console,
    control_sequences,
    demo,
    history_record,
    keys,
    memory,
    model_client,
    output,
    run_assembly,
    runtime,
    screen,
    screen_scrollback,
    text_layout,
)
from js.toolkit import ToolContext

THOUGHT = " first thought\n  next thought: λ\n"


def scripted(monkeypatch, *, cancel=False, before_answer=None):
    def stream(**kwargs):
        async def generate():
            yield events.StreamStart()
            yield events.ReasoningStart(block_id="reason")
            yield events.ReasoningDelta(chunk=THOUGHT, block_id="reason")
            if before_answer:
                before_answer()
            if cancel:
                raise asyncio.CancelledError()
            yield events.ReasoningEnd(block_id="reason")
            yield events.TextStart(block_id="text")
            yield events.TextDelta(chunk="answer", block_id="text")
            yield events.TextEnd(block_id="text")
            yield events.StreamEnd()
        return ai.models.Stream(generate())
    monkeypatch.setattr(ai, "stream", stream)


def test_provider_stream_delivers_reasoning_before_answer(monkeypatch):
    seen = []
    scripted(monkeypatch)
    result = model_client.stream_model(
        model_id="qwen-test", provider_id="openai", provider_base_url="http://local.test/v1",
        provider_api_key="fixture", messages=[ai.user_message("first")], tools=None,
        max_output_tokens=None, reasoning_effort=None,
        on_reasoning=lambda chunk: seen.append(("reasoning", chunk)),
        on_text=lambda chunk: seen.append(("text", chunk)),
    )
    assert seen == [("reasoning", THOUGHT), ("text", "answer")]
    assert result.reasoning == THOUGHT
    assert result.text == "answer"


@pytest.mark.parametrize("debug", [False, True])
@pytest.mark.parametrize("suppressed", [False, True])
def test_display_is_separate_from_answer_and_session(monkeypatch, tmp_path, debug, suppressed):
    cfg = config.from_env(sources=config.InvocationSources(extras=(
        "MODEL=qwen-test", "PROVIDER=openai", "BASE_URL=http://local.test/v1",
        "API_KEY=fixture", "OUTPUT_TOKENS_MAX=64", "CONTEXT_SIZE=262144",
        "VISION=off", f"DEBUG={debug}",
    )))
    out, err = io.StringIO(), io.StringIO()
    monkeypatch.setattr(runtime.sys, "stdout", out)
    monkeypatch.setattr(runtime.sys, "stderr", err)

    def before_answer():
        assert (THOUGHT in control_sequences.clean(err.getvalue())) is (debug and not suppressed)
        assert THOUGHT not in out.getvalue()

    scripted(monkeypatch, before_answer=before_answer)
    messages = [{"role": "user", "content": "first"}]
    one_turn(
        cfg, "system", messages, runtime.Telemetry(),
        trace=False, suppress_output=suppressed, tool_context=ToolContext(cwd=tmp_path),
    )
    assert THOUGHT not in out.getvalue()
    assert messages[-1]["reasoning_content"] == THOUGHT
    memory.persist_messages(cfg.session_file, messages)
    saved = cfg.session_file.read_bytes()
    reloaded = memory.load_replay_messages(cfg.session_file)
    assert reloaded[-1]["reasoning_content"] == THOUGHT
    assert history_record.history_to_ai_messages("system", reloaded, provider_id="openai")[-1].reasoning == THOUGHT
    memory.persist_messages(cfg.session_file, reloaded)
    assert cfg.session_file.read_bytes() == saved


def test_cancel_during_reasoning_retains_partial_history(monkeypatch, tmp_path):
    cfg = config.from_env(sources=config.InvocationSources(extras=(
        "MODEL=qwen-test", "PROVIDER=openai", "BASE_URL=http://local.test/v1",
        "API_KEY=fixture", "OUTPUT_TOKENS_MAX=64", "CONTEXT_SIZE=262144",
        "VISION=off", "DEBUG=off",
    )))
    scripted(monkeypatch, cancel=True)
    messages = [{"role": "user", "content": "first"}]
    with pytest.raises(asyncio.CancelledError):
        one_turn(
            cfg, "system", messages, runtime.Telemetry(None), trace=False,
            suppress_output=True, tool_context=ToolContext(cwd=tmp_path),
        )
    assert len(messages) == 2
    assert messages[-1]["reasoning_content"] == THOUGHT
    assert messages[-1]["incomplete_reason"] == "cancelled"
    memory.persist_messages(cfg.session_file, messages)
    assert memory.load_replay_messages(cfg.session_file)[-1] == messages[-1]


def test_a_fold_of_the_thinking_and_back_loses_no_other_output():
    scroll = screen_scrollback.Scrollback()
    scroll.append("before\n")
    block = scroll.reasoning()
    block.append(THOUGHT)
    assert THOUGHT in control_sequences.clean(scroll.text)
    scroll.append("queued input\n")
    block.answer_started()
    scroll.append("answer\n")
    block.finish(17)
    visible = control_sequences.clean(scroll.text)
    assert THOUGHT in visible
    assert visible.index("before\n") < visible.index("queued input\n") < visible.index("answer\n")
    scroll.toggle_all()
    assert THOUGHT not in control_sequences.clean(scroll.text)
    scroll.toggle_all()
    assert control_sequences.clean(scroll.text) == visible
    assert block.text == THOUGHT


def test_the_fold_toggle_key_keeps_input_intact_and_restores_reasoning():
    from prompt_toolkit.application import create_app_session
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    async def drive():
        def on_line(_line):
            pass

        with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
            app, scroll = screen.build_app(
                prompt="> ", history=None, completer=None, on_line=on_line,
                on_interrupt=lambda: None, on_eof=lambda: None,
                keymap={**keys.default_keymap(), "fold_toggle": (("c-t",),)},
            )
            ready, toggled = asyncio.Event(), asyncio.Event()
            original = scroll.toggle

            def toggle(block):
                original(block)
                toggled.set()

            scroll.toggle = toggle
            task = asyncio.create_task(app.run_async(pre_run=ready.set))
            try:
                await asyncio.wait_for(ready.wait(), 2)
                app.current_buffer.text = "unfinished input"
                block = scroll.reasoning()
                block.append(THOUGHT)
                block.answer_started()
                assert THOUGHT in control_sequences.clean(scroll.text)
                for visible in (False, True):
                    toggled.clear()
                    pipe.send_bytes(b"\x14")  # Ctrl-T
                    await asyncio.wait_for(toggled.wait(), 2)
                    assert (THOUGHT in control_sequences.clean(scroll.text)) is visible
                    assert app.current_buffer.text == "unfinished input"
            finally:
                if app.is_running:
                    app.exit()
                await task
    asyncio.run(drive())


def test_screen_reasoning_shares_stdout_ordering_without_losing_queued_input():
    async def drive():
        scroll = screen_scrollback.Scrollback()
        loop = asyncio.get_running_loop()
        pane = screen.Pane(loop, scroll, demo.Unseen(80))
        output = screen._ScreenStdout(pane, io.StringIO())
        display = pane.reasoning()
        output.write("before\n")
        display.append("first\n")
        output.write("queued input\n")
        display.append("second\n")
        display.answer_started()
        output.write("answer\n")
        display.finish(7)
        await asyncio.sleep(0)
        visible = control_sequences.clean(scroll.text)
        order = [visible.index(text) for text in ("before\n", "first\nsecond\n", "queued input\n", "answer\n")]
        assert order == sorted(order)
        scroll.toggle_all()
        hidden = control_sequences.clean(scroll.text)
        assert "first\nsecond\n" not in hidden
        assert hidden.index("queued input\n") < hidden.index("answer\n")
        scroll.toggle_all()
        assert control_sequences.clean(scroll.text) == visible
    asyncio.run(drive())


def test_scrollback_eviction_discards_fold_handles_not_recent_output(monkeypatch):
    screen.fset.bind_settings({"SCROLLBACK_LINES_MAX": 8})
    scroll = screen_scrollback.Scrollback()
    block = scroll.reasoning()
    block.append(THOUGHT)
    block.answer_started()
    tail = "".join(f"tail {i}\n" for i in range(12))
    scroll.append(tail)
    before = scroll.text
    block.finish(17)
    assert scroll.text == before
    assert scroll.toggle_all() is False
    assert scroll.text == before
    assert scroll.line_count <= 8
    latest = scroll.reasoning()
    latest.append("latest thought\n")
    scroll.append("latest answer\n")
    scroll.toggle_all()
    scroll.toggle_all()
    visible = control_sequences.clean(scroll.text)
    assert visible.index("latest thought\n") < visible.index("latest answer\n")
    assert scroll.toggle_all()
    assert scroll.line_count <= 8


def test_reasoning_to_stderr_that_is_not_a_terminal_is_plain_text():
    from js.reasoning_display import StderrReasoning

    class Terminal(io.StringIO):
        def isatty(self) -> bool:
            return True

    plain, terminal = io.StringIO(), Terminal()
    for stream in (plain, terminal):
        display = StderrReasoning(stream)
        for fragment in ("weigh", "ing the ", "options\nthen pick"):
            display.append(fragment)
        display.answer_started()
        display.finish(tokens=7)

    assert "\x1b" not in plain.getvalue()
    for stream in (plain, terminal):
        assert "weighing the options\nthen pick" in control_sequences.clean(stream.getvalue())


def test_http_reasoning_streams_on_screen_before_answer_and_survives_a_fold(monkeypatch, tmp_path):
    cfg = config.from_env(sources=config.InvocationSources(extras=(
        "MODEL=qwen-test", "PROVIDER=openai", "BASE_URL=http://local.test/v1",
        "API_KEY=fixture", "OUTPUT_TOKENS_MAX=64", "CONTEXT_SIZE=262144",
        "VISION=off", "DEBUG=on",
    )))
    scroll = screen_scrollback.Scrollback()
    received_before_answer = []

    def sse(delta, finish=None):
        chunk = {"id": "offline", "object": "chat.completion.chunk", "created": 1,
                 "model": "qwen-test", "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
        return f"data: {json.dumps(chunk)}\n\n".encode()

    class Body(httpx2.AsyncByteStream):
        closed = False

        async def __aiter__(self):
            yield sse({"role": "assistant", "reasoning_content": THOUGHT})
            await asyncio.sleep(0)
            visible = control_sequences.clean(scroll.text)
            # A mock transport may iterate the body again after the response
            # ends; only the pass the turn streamed from counts.
            if not received_before_answer:
                received_before_answer.append(THOUGHT in visible and "answer" not in visible)
            yield sse({"content": "answer"})
            yield sse({}, "stop") + b"data: [DONE]\n\n"

        async def aclose(self):
            self.closed = True

    body = Body()

    async def drive():
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(
            lambda _request: httpx2.Response(200, headers={"Content-Type": "text/event-stream"}, stream=body),
        )) as client:
            monkeypatch.setattr(model_client, "_shared_http_client", lambda _sdk: client)
            loop = asyncio.get_running_loop()
            telemetry = runtime.Telemetry(None, pane=screen.Pane(loop, scroll, demo.Unseen(80)))
            messages = [{"role": "user", "content": "first"}]
            with screen.capture_stdio(telemetry.pane):
                await runtime.run_turn_async(
                    cfg, "system", messages, telemetry, trace=False,
                    tool_context=ToolContext(cwd=tmp_path),
                )
            await asyncio.sleep(0)
            assert received_before_answer == [True]
            assert body.closed
            assert THOUGHT in control_sequences.clean(scroll.text)
            scroll.toggle_all()
            assert THOUGHT not in control_sequences.clean(scroll.text)
            assert "answer" in control_sequences.clean(scroll.text)
            memory.persist_messages(cfg.session_file, messages)
            assert memory.load_replay_messages(cfg.session_file)[-1]["reasoning_content"] == THOUGHT
            scroll.toggle_all()
            assert THOUGHT in control_sequences.clean(scroll.text)
    asyncio.run(drive())


@pytest.mark.parametrize("called", [False, True])
def test_hidden_thinking_unfolds_with_the_calls_or_the_answer_it_led_to(called):
    scroll = screen_scrollback.Scrollback()
    sink = console.ConsoleSink(runtime.Telemetry(None, pane=pane_on(scroll)))
    stream = output.Key()
    sink.emit(output.event("stream_open", stream=stream))
    sink.emit(output.event("reasoning", stream=stream, text=THOUGHT, debug=False, suppressed=False))
    sink.emit(output.event("reasoning_end", stream=stream, tokens=9))
    if called:
        call, context = output.Key(), ToolContext()
        sink.emit(output.event("tool_call", call=call, name="shell", args={"command": "make"}, malformed=False, context=context))
        sink.emit(output.event("tool_result", call=call, name="shell", args={"command": "make"}, result="built\n[exit 0, 0.1s]",
                               malformed=False, context=context, view=None))
    sink.emit(output.event("answer", stream=stream, text="All built.\n", markdown=True, suppressed=False))
    sink.emit(output.event("answer_end", stream=stream, suppressed=False))
    scroll.flush()

    def shown() -> str:
        return control_sequences.clean(scroll.text)

    folded = shown()
    assert THOUGHT.strip() not in folded and folded.count("All built.") == 1
    assert not called or "1" in folded  # the count of its calls
    assert scroll.toggle_all()
    assert shown().count(THOUGHT.strip()) == shown().count("All built.") == 1
    assert shown().index(THOUGHT.strip()) < shown().index("All built.") and ("make" in shown()) is called
    assert scroll.toggle_all()
    assert shown() == folded


def test_the_thinking_of_a_stopped_turn_is_not_in_the_next_ones_answer():
    scroll = screen_scrollback.Scrollback()
    sink = console.ConsoleSink(runtime.Telemetry(None, pane=pane_on(scroll)))
    for text, answer in (("STOPPED", ""), ("kept", "Done.\n")):
        stream = output.Key()
        sink.emit(output.event("stream_open", stream=stream))
        sink.emit(output.event("reasoning", stream=stream, text=text, debug=False, suppressed=False))
        if answer:
            sink.emit(output.event("answer", stream=stream, text=answer, markdown=True, suppressed=False))
            sink.emit(output.event("answer_end", stream=stream, suppressed=False))
    scroll.toggle_all(False)
    assert "kept" in scroll.text and "STOPPED" not in scroll.text


@pytest.mark.parametrize(("debug", "cancel"), [(False, False), (True, False), (True, True)])
def test_prompt_mode_displays_reasoning_separately_and_persists_it(monkeypatch, tmp_path, capsys, debug, cancel):
    prompts = tmp_path / ".js" / "etc" / "agents" / "reason-ui"
    prompts.mkdir(parents=True)
    (prompts / "01-prompt.md").write_text("system\n")
    cfg = config.from_env(agent_id="reason-ui", sources=config.InvocationSources(extras=(
        "MODEL=qwen-test", "PROVIDER=openai", "BASE_URL=http://local.test/v1",
        "API_KEY=fixture", "OUTPUT_TOKENS_MAX=64", "CONTEXT_SIZE=262144",
        "VISION=off", f"DEBUG={debug}",
    )))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(run_assembly, "from_env", lambda *a, **kw: cfg)
    scripted(monkeypatch, cancel=cancel)
    assert js(monkeypatch, "-p", "first") == (130 if cancel else 0)
    displayed = capsys.readouterr()
    assert (THOUGHT in control_sequences.clean(displayed.err)) is debug
    assert THOUGHT not in displayed.out
    messages = memory.load_replay_messages(cfg.session_file)
    assert messages[-1]["reasoning_content"] == THOUGHT
    if cancel:
        assert messages[-1]["incomplete_reason"] == "cancelled"
    else:
        assert messages[-1]["content"] == "answer"
        assert "answer" in displayed.out


# --- a broken stderr -------------------------------------

from js.reasoning_display import StderrReasoning  # noqa: E402


class _Broken(io.StringIO):
    def __init__(self, error: BaseException) -> None:
        super().__init__()
        self.error = error
        self.writes = 0

    def write(self, text):
        self.writes += 1
        raise self.error


@pytest.mark.parametrize("error", [BrokenPipeError(32, "Broken pipe"), ValueError("I/O operation on closed file")])
def test_a_broken_stderr_stops_reasoning_and_never_raises(error):
    stream = _Broken(error)
    view = StderrReasoning(stream)
    view.append("thinking")
    view.append("more")
    view.answer_started()
    view.finish(tokens=5)
    assert view.broken
    assert stream.writes == 1


def test_stderr_reasoning_shows_every_word_once_when_the_window_is_resized(monkeypatch):
    from js.reasoning_display import StderrReasoning

    class Terminal(io.StringIO):
        def isatty(self) -> bool:
            return True

    words = [f"word{n}" for n in range(60)]
    for first, then in ((20, 40), (40, 20)):
        width = [first]
        monkeypatch.setattr("js.reasoning_display.terminal_width", lambda width=width: width[0])
        stream = Terminal()
        view = StderrReasoning(stream)
        for index, word in enumerate(words):
            if index == 30:
                width[0] = then
            view.append(word + " ")
        view.answer_started()
        shown = control_sequences.clean(stream.getvalue())
        assert [w for w in shown.split() if w.startswith("word")] == words, (first, then, shown)


def test_unfolding_long_reasoning_and_folding_it_back_loses_no_scrollback(monkeypatch):
    screen.fset.bind_settings({"SCROLLBACK_LINES_MAX": 10})
    scroll = screen_scrollback.Scrollback()
    scroll.toggle_key = "c-o"
    for n in range(5):
        scroll.append(f"early {n}\n")
    scroll.flush()
    block = scroll.reasoning()
    block.append("".join(f"thought {n}\n" for n in range(30)))
    block.finish(42)
    assert "early 0" in scroll.text
    scroll.toggle(block)

    assert scroll.toggle_all()
    unfolded = control_sequences.clean(scroll.text)
    assert "early 0" in unfolded and all(f"thought {n}\n" in unfolded for n in range(30))
    assert scroll.toggle_all()
    assert "early 0" in scroll.text


def test_open_reasoning_rewraps_only_its_last_row_as_it_streams(monkeypatch):
    # A long line streamed in small chunks costs work in step with its length.
    monkeypatch.setattr(text_layout, "terminal_width", lambda: 80)
    measured = [0]
    cut_points = text_layout.cut_points

    def counting(plain, *args, **kwargs):
        measured[0] += len(plain)
        return cut_points(plain, *args, **kwargs)

    monkeypatch.setattr(text_layout, "cut_points", counting)

    def stream(words: int) -> int:
        measured[0] = 0
        line = " ".join(f"word{n}" for n in range(words))
        scroll = screen_scrollback.Scrollback()
        block = scroll.reasoning()
        for start in range(0, len(line), 4):
            block.append(line[start:start + 4])
        wrapped = text_layout.wrap_words(line, text_layout.block_width())
        assert "\n" + wrapped + "\n" in control_sequences.clean(scroll.text)
        return measured[0]

    assert stream(400) < 3 * stream(200)
