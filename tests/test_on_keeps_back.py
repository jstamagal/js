"""`on ^EVENT command`: the command runs, and what js prints for the event is kept back."""

from __future__ import annotations

import asyncio
import re
from dataclasses import replace

import pytest
from repl_driver import repl_state, run_on_screen, until
from turn_driver import config, js, one_turn, reply

from js import (
    compaction,
    compaction_summary,
    console,
    conversation,
    display,
    events,
    messages as msgs,
    output,
    repl,
    runtime,
    setcmd,
)
from js.config import from_env
from js.repl_commands import handle_command
from js.repl_state import ReplState
from js.toolkit.core import Tool, ToolContext
from js.toolkit.registry import ToolRegistry

WORKS, FAILS = "what the tool found", "ERROR: the disk is gone"


def table(*lines: str) -> tuple[events.EventHooks, list[str]]:
    """An `on` table with ``lines`` registered, and the events its handlers ran for."""
    ran: list[str] = []

    def dispatch(hook, emission):
        ran.append(emission.event)
        if hook.handler == "refuse":
            return events.EventHandlerResult(hook, refusal="ERROR: not today")
        return events.EventHandlerResult(hook)

    hooks = events.EventHooks(dispatch)
    for line in lines:
        assert setcmd.on_command(hooks, line).error is None
    return hooks, ran


@pytest.fixture
def turn(tmp_path, monkeypatch, capsys):
    """Run one traced turn under an `on` table: the model calls `good` and
    `bad`, then streams its reply. Returns what it printed and its history."""
    tools = tuple(Tool(name, name, lambda result=result: result, {}) for name, result in (("good", WORKS), ("bad", FAILS)))

    def run(hooks, **options) -> tuple[str, list[dict]]:
        batches = iter([reply(("1", "good", "{}"), ("2", "bad", "{}")), None])

        async def model(**kwargs):
            if (made := next(batches)) is not None:
                return made
            kwargs["on_text"]("the whole reply")
            return reply(text="the whole reply")

        monkeypatch.setattr(runtime.model_client, "stream_model_async", model)
        messages = [{"role": "user", "content": "go"}]
        one_turn(config(tmp_path, {"DEBUG": True}), "SYS", messages, runtime.Telemetry(None),
                 tool_registry=ToolRegistry(tools=tools, aliases={tool.name: tool.name for tool in tools}),
                 tool_context=ToolContext(cwd=tmp_path), event_hooks=hooks, **options)
        shown = capsys.readouterr()
        return shown.out + shown.err, messages

    return run


RUN_LINE = "offline-test"  # the model the run line names


@pytest.mark.parametrize("event, gone", [
    ("prompt", {RUN_LINE}),
    ("stream", {"the whole reply"}),
    ("response", {"the whole reply"}),
    ("tool_call", {"good", WORKS}),
    ("tool_result", {WORKS}),
    ("turn_start", set()),
    ("error", set()),
])
def test_a_turn_prints_all_but_what_the_event_prints(turn, event, gone):
    everything = {RUN_LINE, "the whole reply", "good", WORKS, "bad", FAILS}
    plain, ran_plain = table(f"{event} note")
    quiet, ran_quiet = table(f"^{event} note")

    shown, history = turn(plain)
    held, same_history = turn(quiet)

    assert {part for part in everything if part in shown} == everything
    assert {part for part in everything if part not in held} == gone
    assert ran_quiet == ran_plain
    assert [m["content"] for m in same_history] == [m["content"] for m in history]


@pytest.mark.parametrize("event", ["turn_end", "cancel", "session_start", "session_end", "pre_compact",
                                   "post_compact", "prompt", "stream", "response", "tool_call", "tool_result"])
def test_a_handler_with_an_unknown_command_says_so_and_gives_the_output_back(monkeypatch, cfg, tmp_path, capsys, turn, event):
    # What js prints with no handler is what it prints once the handler failed.
    failed = msgs.ON_HANDLER_FAILED.words(event=event, command="frob hi", error=msgs.EVENT_HANDLER_COMMAND_UNSUPPORTED.words(value="frob"))

    def shown(handler: str) -> str:
        state, _spec = repl_state(cfg)
        if handler:
            assert setcmd.on_command(state.events, handler).error is None
        capsys.readouterr()
        telemetry = state.telemetry = runtime.Telemetry(None, hooks=state.events)
        if event in ("prompt", "stream", "response", "tool_call", "tool_result"):
            text = turn(state.events)[0]
        elif event == "session_start":
            text = repl._startup_banner(cfg, state, [], [])
            state.events.emit(event)
        elif event == "session_end":
            state.messages = [{"role": "user", "content": "go"}]
            state.events.emit(event)
            repl.print_exit_summary(cfg, state)
            text = ""
        elif event in ("pre_compact", "post_compact"):
            async def summary(*args, **kwargs):
                return "short"

            monkeypatch.setattr(compaction_summary, "summarize", summary)
            state.messages = [{"role": role, "content": "long " * 9000} for role in ("user", "assistant") * 4]
            keep = config(tmp_path, {"COMPACTION_KEEP_RECENT_TOKENS": 10})
            with output.using_sink(output.sink_of(telemetry)):
                asyncio.run(conversation.compact_and_say(keep, "", state.messages, **compaction.compact_hooks(state, keep)))
            text = ""
        else:
            state.events.emit(event)
            name, fields = {"turn_end": ("turn_rule", {}), "cancel": ("notice", {
                "message": msgs.TURN_ABORTED, "fields": {}, "stderr": False, "flush": False})}[event]
            console.emit_event(telemetry, name, **fields)
            text = ""
        text += "".join(capsys.readouterr())
        return re.sub(r"\b[0-9a-f]{12}\b|\d+(\.\d+)?(ms| tok/s)", "N", text)

    plain, gave_back = shown(""), shown(f"^{event} frob hi")

    assert failed in gave_back
    said = [line for line in gave_back.splitlines() if failed not in line]
    assert sorted(filter(None, said)) == sorted(filter(None, plain.splitlines()))


def test_the_repl_shows_the_reply_a_failed_handler_kept_back(monkeypatch, cfg):
    async def model(**kwargs):
        kwargs["on_text"]("the whole reply")
        return reply(text="the whole reply")

    monkeypatch.setattr(runtime.model_client, "stream_model_async", model)
    failed = msgs.ON_HANDLER_FAILED.words(event="response", command="frob hi",
                                          error=msgs.EVENT_HANDLER_COMMAND_UNSUPPORTED.words(value="frob"))

    async def script(live):
        for event in ("input", "response"):
            await live.enter(f"/on ^{event} frob hi")
        live.scrollback.clear()
        for count in (1, 2):
            await live.enter("hello there")
            shown = live.scrollback.text
            assert shown.count("the whole reply") == shown.count("hello there") == count
            assert shown.count(failed) == count

    run_on_screen(monkeypatch, cfg, script)


def test_a_refused_call_shows_whatever_is_kept_back(turn):
    hooks, _ran = table("^tool_call refuse", "^tool_result note")

    shown, _history = turn(hooks)

    assert shown.count("ERROR: not today") == 2


def test_a_subagents_turn_keeps_back_only_what_its_handlers_run_for(turn):
    hooks, ran = table("^tool_call note", "^tool_result note", "^stream note", "^prompt note")

    shown, _history = turn(events.RefusableOnly(hooks))

    assert ran == ["tool_call", "tool_call"]
    assert "the whole reply" in shown and RUN_LINE in shown
    assert WORKS not in shown


@pytest.mark.parametrize("event", ["tool_call", "tool_result"])
def test_a_kernel_cell_kept_back_shows_only_what_it_raised(capsys, event):
    hooks, _ran = table(f"^{event} note")
    telemetry = runtime.Telemetry(None, hooks=hooks)
    context = ToolContext(cwd="/")

    for error in ("", "ZeroDivisionError: division by zero"):
        call = console.trace_call(telemetry, context, "kernel", {"code": "1 / 0"}, call_id="1")
        console.trace_result(telemetry, context, "kernel", f"so far\n{error}", args={"code": "1 / 0"}, exchange=call,
                             view={"error": error}, call_id="1")
        console.settle_tool_trace(telemetry)

    shown = "".join(capsys.readouterr())
    assert "so far" not in shown
    assert shown.count("ZeroDivisionError") == 1


def test_nothing_is_kept_back_from_what_a_handler_itself_does(capsys):
    hooks, _ran = table("^turn_end note")
    seen: list[bool] = []
    hooks.set_dispatcher(lambda hook, emission: seen.append(hooks.keeps_back("turn_rule")) or events.EventHandlerResult(hook))

    hooks.emit("turn_end")

    assert seen == [False] and hooks.keeps_back("turn_rule")


def test_every_name_in_the_table_is_one_js_prints_under():
    known = {name.removeprefix("_on_") for name in dir(console.ConsoleSink)} | set(msgs.ENTRIES)
    known |= {"banner", "exit_summary", "refusal", "summary start", "summary success"}

    assert set().union(*events.DEFAULT_OUTPUT.values()) <= known
    assert set(events.DEFAULT_OUTPUT) <= set(events.CANONICAL_EVENT_NAMES)


def test_help_on_says_of_every_event_what_is_kept_back(capsys, tmp_path):
    assert handle_command("/help on", ReplState(), config(tmp_path)) is True

    shown = capsys.readouterr().out
    assert set(msgs.ON_KEEPS_BACK) == set(events.DEFAULT_OUTPUT)
    for event in events.CANONICAL_EVENT_NAMES:
        assert event in shown


@pytest.fixture
def cfg(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    return replace(from_env(), session_file=tmp_path / "session.jsonl")


@pytest.mark.parametrize("kept_back", [False, True])
def test_the_repl_keeps_back_the_echo_the_rule_and_the_interrupted_line(monkeypatch, cfg, kept_back):
    mark = "^" if kept_back else ""
    ran: list[str] = []
    interrupted = {msgs.TURN_ABORTED.words(), msgs.TURN_INTERRUPTED_KEPT.words()}

    async def turn(_cfg, _system, messages, *args, **kwargs):
        ran.append(messages[-1]["content"])
        if messages[-1]["content"] == "wait":
            await asyncio.Event().wait()

    monkeypatch.setattr(runtime, "run_turn_async", turn)
    monkeypatch.setattr(display, "turn_rule", lambda: "the rule\n")

    async def script(live):
        for event in ("input", "turn_end", "cancel"):
            await live.enter(f"/on {mark}{event} set SESSION_TEXT_AUTO_REFRESH on")
        live.scrollback.clear()
        await live.enter("hello there")
        live._pipe.send_text("wait\r")
        await until(lambda: "wait" in ran, "the turn to run")
        live.press("interrupt")
        await live.idle()
        live.app.current_buffer.reset()  # the line came back
        shown = live.scrollback.text
        assert ("hello there" in shown) is not kept_back
        assert ("the rule" in shown) is not kept_back
        assert any(line in shown for line in interrupted) is not kept_back

    run_on_screen(monkeypatch, cfg, script)
    assert ran == ["hello there", "wait"]


def test_the_opening_lines_go_and_the_errors_stay(cfg):
    state = ReplState()
    opening = msgs.STARTUP_TITLE.line(model=state.route(cfg).model, agent=cfg.agent_id)
    assert opening in repl._startup_banner(cfg, state, ["a notice"], ["a bad jsrc line"])
    state.events.add("^session_start", "stats")

    kept = repl._startup_banner(cfg, state, ["a notice"], ["a bad jsrc line"])

    assert opening not in kept
    assert "a notice" in kept and "a bad jsrc line" in kept


def test_the_exit_prints_nothing_when_session_end_is_kept_back(cfg, capsys):
    state = ReplState(messages=[{"role": "user", "content": "go"}])
    repl.print_exit_summary(cfg, state)
    assert repl.resume_command(cfg, state) in capsys.readouterr().out
    state.events.add("^session_end", "stats")

    repl.print_exit_summary(cfg, state)

    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("lines, start, done", [
    ((), True, True), (("^pre_compact note",), False, True), (("^post_compact note",), True, False)])
def test_a_compaction_says_what_no_handler_keeps_back(monkeypatch, tmp_path, capsys, lines, start, done):
    async def summary(*args, **kwargs):
        return "short"

    monkeypatch.setattr(compaction_summary, "summarize", summary)
    hooks, ran = table(*lines, "pre_compact note", "post_compact note")
    state = ReplState(events=hooks, telemetry=runtime.Telemetry(None, hooks=hooks),
                      messages=[{"role": role, "content": "long " * 9000} for role in ("user", "assistant") * 4])
    cfg = config(tmp_path, {"COMPACTION_KEEP_RECENT_TOKENS": 10})

    async def compact():
        with output.using_sink(output.sink_of(state.telemetry)):
            await conversation.compact_and_say(cfg, "SYS", state.messages, **compaction.compact_hooks(state, cfg))
            await conversation.compact_and_say(cfg, "SYS", [], **compaction.compact_hooks(state, cfg))

    asyncio.run(compact())

    shown = "".join(capsys.readouterr())
    assert {"pre_compact", "post_compact"} <= set(ran)
    assert (msgs.COMPACTION_START.words(compact_model=cfg.model, value="manual", original_len=8) in shown) is start
    assert (msgs.COMPACTED.words(keep_from=7, total=8, model=cfg.model) in shown) is done
    # Why nothing was compacted is no post_compact: it always shows.
    assert msgs.COMPACT_SKIPPED_NO_PREFIX.words() in shown


def test_a_p_run_prints_its_answer_and_keeps_back_the_continue_line(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".js").mkdir()
    (tmp_path / ".js" / "jsrc").write_text(
        "on ^stream exec true\non ^response exec true\non ^session_end exec true\n", encoding="utf-8")

    async def model(**kwargs):
        await kwargs["on_text"]("the answer")
        return reply(text="the answer")

    monkeypatch.setattr(runtime.model_client, "stream_model_async", model)

    for debug in ([], ["--debug"]):
        assert js(monkeypatch, *debug, "-u", "openai+http://offline-test@127.0.0.1:9/v1", "-p", "look") == 0
        shown = capsys.readouterr()
        assert shown.out.count("the answer") == 1
        assert msgs.CONTINUE_HINT.text(command="") not in shown.err
