"""`on EVENT "PATTERN" { ... }`: how a jsrc reads one, which handler runs, and
what the handlers of a refused or slow turn do to the chat."""

from __future__ import annotations

import asyncio
from dataclasses import replace

import ai
import pytest
from repl_driver import run_on_screen, until
from turn_driver import config, reply

from js import (
    conversation,
    events,
    messages as msgs,
    model_roles,
    repl,
    runtime,
    setcmd,
    settings_save,
)
from js.config import from_env
from js.repl_commands import run_rc_commands
from js.repl_state import ReplState

BLOCK = """\
on ^error "*content*filter*" {
    # Don't stop at this }, nor at this {
    first one; second ${#two}
    exec awk '{ print $1; print $2 }' it\\;s {
    } ;
    on turn_end { third; fourth }
}
"""


def _table(*lines: str) -> tuple[events.EventHooks, list[str]]:
    """An `on` table with ``lines`` registered, and the commands its handlers ran."""
    ran: list[str] = []
    hooks = events.EventHooks(lambda hook, emission: ran.append(hook.handler) or events.EventHandlerResult(hook))
    for line in lines:
        assert setcmd.on_command(hooks, line).error is None
    return hooks, ran


def test_a_jsrc_block_holds_commands_and_the_lines_after_it_run(tmp_path):
    jsrc = tmp_path / "jsrc"
    jsrc.write_text(BLOCK + "alias x stats\non turn_end { stats\n", encoding="utf-8")
    state = ReplState()

    errors = run_rc_commands(state, config(tmp_path), [jsrc])

    assert len(errors) == 1 and f"{jsrc}:9" in errors[0]  # the block nothing closes, by the line it opens on
    assert state.aliases == {"x": "stats"}
    ran: list[str] = []
    state.events.set_dispatcher(lambda hook, emission: ran.append(hook.handler) or events.EventHandlerResult(hook))
    state.events.emit("error", error="stopped by our CONTENT\nmanagement (content_filter)")
    assert ran == ["first one", "second ${#two}", "exec awk '{ print $1; print $2 }' it;s {\n    }",
                   "on turn_end { third; fourth }"]
    # What /on lists and /save writes is the same handler again, and is not written twice.
    [line] = setcmd.event_lines(state.events)
    assert setcmd.event_lines(_table(line.removeprefix("on "))[0]) == [line]
    assert settings_save.save_settings(tmp_path / "settings.json", jsrc, {}, keys=(), extra_lines=[line]).lines == 0


@pytest.mark.parametrize("text, ran", [
    ("the content was filtered", ["every", "longest"]),
    ("other content", ["every", "short"]),
    ("a[b] x", ["every", "brackets"]),
    ("nothing of it", ["every"]),
])
def test_of_the_patterns_that_fit_only_the_best_runs(text, ran):
    hooks, commands = _table("error every", 'error "*content*" replaced', 'error "*CONTENT*filter*" longest',
                             'error "*content*" short', 'error "z*content*" longer but does not fit', 'error "a[b]*" brackets')

    hooks.emit("error", error=text)

    assert commands == ran


@pytest.fixture
def cfg(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    return replace(from_env(), session_file=tmp_path / "session.jsonl")


def _on(monkeypatch, *lines: str) -> list[str]:
    """Start each REPL with the `on` lines ``lines``; the events it raises."""
    live_state, raised = repl.live_state, []

    def with_handlers(*args, **kwargs):
        state = live_state(*args, **kwargs)
        for line in lines:
            assert setcmd.on_command(state.events, line).error is None
        state.events.observe(lambda event, payload: raised.append(event))
        return state

    monkeypatch.setattr(repl, "live_state", with_handlers)
    return raised


@pytest.mark.parametrize("as_error", [True, False])
@pytest.mark.parametrize("command, refusals, sent, banners, own_lines", [
    ("compact; say go on", 1, ["hi", "go on"], 1, 0),
    ("say go on", 9, ["hi", "go on"], 1, 1),  # what the handler said is refused too: it does not answer that
    ("exec false", 1, ["hi"], 1, 1),  # a handler that fails holds nothing back
])
def test_a_refusal_runs_its_block_in_place_of_js_s_line(monkeypatch, cfg, as_error, command, refusals, sent, banners, own_lines):
    asked: list[str] = []

    async def model(**request):
        asked.append(request["messages"][-1].text)
        if len(asked) > refusals:
            return reply(text="fine")
        if as_error:
            raise ai.ProviderAPIError("stopped", provider="test", is_retryable=False,
                                      body={"error": {"code": "content_filter", "message": "stopped"}})
        return replace(reply(text="I was"), incomplete_reason="content_filter")

    async def script(live):
        await live.enter("hi")
        shown = live.scrollback.text
        assert shown.count("BANNER") == banners
        assert shown.count(msgs.FAILED.words(error="stopped")) + shown.count("content_filter") == own_lines

    monkeypatch.setattr(runtime.model_client, "stream_model_async", model)
    _on(monkeypatch, f'^error "*content*filter*" {{ xecho -b BANNER; {command} }}')
    run_on_screen(monkeypatch, cfg, script)
    assert asked == sent


@pytest.mark.parametrize("command", ["say go on", "compact"])
def test_only_a_typed_line_lets_a_limited_login_be_asked_again(monkeypatch, cfg, command):
    limited: list[bool] = []

    async def asked(*_args, **_options):
        limited.append(bool(model_roles.limited))
        model_roles.limited["Claude", "http://server"] = "slow down"
        raise ValueError("limited")

    async def script(live):
        await live.enter("hi")
        await live.enter("again")

    monkeypatch.setattr(model_roles, "limited", {})
    monkeypatch.setattr(runtime.model_client, "stream_model_async", asked)
    monkeypatch.setattr(conversation, "compact_and_say", asked)
    _on(monkeypatch, f"error {command}")
    run_on_screen(monkeypatch, cfg, script)
    assert limited[:3] == [False, True, False]


@pytest.mark.parametrize("event", ["session_start", "input", "stream", "error", "turn_end", "cancel", "session_end"])
def test_the_input_line_lives_while_a_handlers_command_runs(monkeypatch, tmp_path, cfg, event):
    """The command ends well only once the loop, which draws the typed keys, has run."""
    (tmp_path / "hook").write_text(
        "touch began; n=0\n"
        "while [ ! -e loop-ran ] && [ $n -lt 100 ]; do sleep 0.05; n=$((n+1)); done\n"
        "if [ -e loop-ran ]; then touch ended; else touch blocked; fi\n")

    async def loop_runs() -> None:
        while not (tmp_path / "began").exists():
            await asyncio.sleep(0.01)
        (tmp_path / "loop-ran").touch()

    async def model(**request):
        if (waits := request["on_text"]("some")) is not None:
            await waits
        if event == "cancel":
            await asyncio.Event().wait()
        raise ValueError("no more")

    async def script(live):
        beside.append(asyncio.create_task(loop_runs()))
        if event == "session_end":
            return
        live._pipe.send_text("hi\r")
        if event == "cancel":
            await until(lambda: "some" in live.scrollback.text, "the answer")
            live.press("interrupt")
        await until((tmp_path / "ended").exists, "the handler's command")
        await live.idle()

    beside: list[asyncio.Task] = []
    monkeypatch.setattr(runtime.model_client, "stream_model_async", model)
    _on(monkeypatch, f"{event} exec cd {tmp_path}; . ./hook")
    run_on_screen(monkeypatch, cfg, script)
    assert (tmp_path / "ended").exists() and not (tmp_path / "blocked").exists()


def test_handlers_that_say_more_than_one_turn_takes_do_not_set_each_other_off(monkeypatch, cfg):
    asked: list[str] = []

    async def model(**request):
        asked.append(request["messages"][-1].text)
        assert len(asked) < 9
        return reply(text="fine")

    async def script(live):
        await live.enter("hi")
        assert asked == ["hi", "one", "two", "three"]
        await live.enter("again")

    monkeypatch.setattr(runtime.model_client, "stream_model_async", model)
    _on(monkeypatch, "input set STEER_MODE one", "response say one", 'turn_end "stop*" { say two; say three }')
    run_on_screen(monkeypatch, cfg, script)
    assert asked[4:] == ["again", "one", "two", "three"]


@pytest.mark.parametrize("handler", ["{ exec while [ ! -e TYPED ]\\; do sleep 0.02\\; done; new; compact }", "compact"])
def test_a_compaction_at_the_start_and_a_line_typed_meanwhile_take_turns(monkeypatch, tmp_path, cfg, handler):
    """Beside a turn it replaces the history under it, and the result of a tool that runs is lost."""
    did: list[str] = []

    async def takes_its_time(what: str) -> None:
        did.append(f"{what} began")
        await asyncio.sleep(0.1)
        did.append(f"{what} ended")

    async def model(**request):
        await takes_its_time("turn")
        return reply(text="fine")

    async def script(live):
        live._pipe.send_text("hi\r")
        await until(lambda: "hi" in live.scrollback.text, "the line")
        (tmp_path / "typed").touch()
        await live.idle()

    monkeypatch.setattr(runtime.model_client, "stream_model_async", model)
    monkeypatch.setattr(conversation, "compact_and_say", lambda *args, **options: takes_its_time("compaction"))
    _on(monkeypatch, f"session_start {handler}".replace("TYPED", str(tmp_path / "typed")))
    run_on_screen(monkeypatch, cfg, script)
    assert did in (["turn began", "turn ended", "compaction began", "compaction ended"],
                   ["compaction began", "compaction ended", "turn began", "turn ended"])


def test_a_press_ends_the_command_the_first_line_or_an_error_line_waits_on(monkeypatch, tmp_path, cfg):
    async def model(**request):
        raise ValueError("no more")

    async def script(live):
        live._pipe.send_text("hi\r")
        for event in ("session_start", "error"):  # the second one shows that the line went out
            await until((tmp_path / event).exists, event)
            live.press("interrupt")
        await live.idle()
        assert "no more" in live.scrollback.text

    monkeypatch.setattr(runtime.model_client, "stream_model_async", model)
    _on(monkeypatch, *(f"^{event} exec touch {tmp_path / event}; sleep 60" for event in ("session_start", "error")))
    run_on_screen(monkeypatch, cfg, script)


def test_quitting_ends_the_command_a_stopped_turn_waits_on(monkeypatch, tmp_path, cfg):
    raised = _on(monkeypatch, f"turn_end exec cd {tmp_path}; touch began; sleep 60", "cancel exec sleep 60")

    async def model(**request):
        await asyncio.Event().wait()

    async def script(live):
        live._pipe.send_text("hi\r")
        await until(lambda: "prompt" in raised, "the request")
        live.press("interrupt")
        await until((tmp_path / "began").exists, "the handler's command")
        # `run_on_screen` quits, and waits no 60 seconds for it.

    monkeypatch.setattr(runtime.model_client, "stream_model_async", model)
    run_on_screen(monkeypatch, cfg, script)
    assert raised[-3:] == ["turn_end", "cancel", "session_end"]
