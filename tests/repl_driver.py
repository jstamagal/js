"""Run the REPL headless on a given Config: a stub screen feeds the lines.

`stub_screen` replaces the screen with one that hands each line to the REPL's
Enter handler and then sends EOF. `run_async` runs a `repl.Repl` over it and
returns the session's state; `type_into_js` starts js through `cli.main` over
it. `turn_stub` stands a plain function in for the turn the REPL awaits;
`record_turns` stands in one that records each turn. `live_screen` runs the
real screen instead, painted to a terminal that is not there, for a test
that presses its keys and reads what each frame showed; `run_on_screen` runs
the whole REPL on that screen at a terminal size, typed into key by key.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import inspect
import sys
import threading
from concurrent.futures import Future
from dataclasses import dataclass
from pathlib import Path

from prompt_toolkit.application import create_app_session
from prompt_toolkit.application.current import get_app_session
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.data_structures import Size
from prompt_toolkit.enums import DEFAULT_BUFFER
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.key_binding import KeyPress
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout import BufferControl, Layout, Window
from prompt_toolkit.output import DummyOutput

from js import (
    cli,
    demo,
    fset,
    keys,
    messages as msgs,
    owning_loop,
    persona as P,
    repl,
    repl_commands,
    routing,
    run_assembly,
    runtime,
    screen,
    screen_scrollback,
    turn_dispatch,
)
from js.config import Config
from js.repl_state import ReplState


def turn_stub(turn):
    """`turn(cfg, system, messages, telemetry, **kwargs)` as the coroutine the
    REPL awaits in place of `runtime.run_turn_async`."""
    async def run_turn_async(*args, **kwargs):
        return turn(*args, **kwargs)

    return run_turn_async


@dataclass
class TurnCall:
    """One turn the REPL started: the Config it ran on, a copy of the messages
    it was given (its own user message last), a copy of the live settings as
    it started, and its keyword arguments."""

    cfg: Config
    messages: list[dict]
    settings: dict
    kwargs: dict


def record_turns(monkeypatch) -> list[TurnCall]:
    """Each turn the REPL starts is recorded in the returned list and answers
    nothing."""
    turns: list[TurnCall] = []

    def turn(cfg, system, messages, *args, **kwargs):
        turns.append(TurnCall(cfg, list(messages), copy.deepcopy(cfg.settings), kwargs))

    monkeypatch.setattr(runtime, "run_turn_async", turn_stub(turn))
    return turns


def switched(cfg, model: str | None, **state_kwargs):
    """A REPL's live state on ``cfg`` after `/model MODEL`."""
    return ReplState(settings=dict(cfg.settings), typed=(routing.Ask("/model command", model=model, here=True),),
                     **state_kwargs)


def repl_state(cfg, **state_kwargs):
    """The state `main` would start the REPL with, and the agent's prompt spec."""
    prompt_spec = P.load_configured_prompt_spec(cfg)
    return repl.live_state(cfg, prompt_spec, **state_kwargs), prompt_spec


def _screen(lines, wait, screen_parts, session):
    """A `build_screen` for `repl.Repl.run` that types `lines` (see
    `stub_screen`) into the `repl.Repl` that `session()` returns."""

    async def enter(line):
        """Send `line`, and return once the command in it is over."""
        chat = session()
        chat._on_line(line)
        await settled()
        while any(isinstance(item, repl._Command) for item in chat.turns.waiting):
            await asyncio.sleep(0)

    class AppStub:
        def __init__(self, on_ex):
            self._on_ex = on_ex
            self._exited = False
            # What the real app draws on: its size is all the REPL reads of it.
            self.output = DummyOutput()
            # The input line, which gets the lines no turn took.
            self.input = Buffer(name=DEFAULT_BUFFER)
            self.layout = Layout(Window(BufferControl(self.input)))

        async def run_async(self):
            # The real app draws its first frame before it reads a key, by
            # which time the loop has run the startup output queued on it.
            await asyncio.sleep(0)
            if callable(lines):
                handlers = (enter, self._on_ex)
                await lines(*handlers[:len(inspect.signature(lines).parameters)])
            else:
                for line in lines:
                    if self._exited:
                        break
                    await enter(line.strip())
                    if wait:
                        await session().idle()
            await session().idle()
            if not self._exited:
                # A quit key would ask first about what runs in the background.
                await session()._on_eof()

        def exit(self):
            self._exited = True

        def invalidate(self):
            pass

    class VisibleScrollback(screen_scrollback.Scrollback):
        """What the screen would show, mirrored to the test's stdout in the
        order the screen receives it: the real `capture_stdio` routes stdout
        through the loop the same way the live answer arrives."""

        def __init__(self, out) -> None:
            super().__init__()
            self._out = out

        def append(self, text: str) -> None:
            self._out.write(text)
            super().append(text)

        def reply(self, thought: str = "") -> screen_scrollback.Reply:
            reply = super().reply(thought)
            commit = reply.commit

            def shown(text: str) -> None:
                self._out.write(text)
                commit(text)

            reply.commit = shown
            return reply

    def build_screen(*, on_line, on_eof, on_ex, **kwargs):
        if screen_parts is not None:
            screen_parts.update(kwargs, on_line=enter, on_eof=on_eof, on_ex=on_ex)
        app = AppStub(on_ex)
        if screen_parts is not None:
            screen_parts["input"] = app.input
        return app, VisibleScrollback(sys.stdout)

    return build_screen


_run = repl.Repl.run


def pane_on(scrollback: screen_scrollback.Scrollback, columns: int = 80) -> screen.Pane:
    """The pane of ``scrollback`` in a window ``columns`` wide; what it is
    sent is drawn at once, on this thread."""
    return screen.Pane(demo.Now(), scrollback, demo.Unseen(columns))


def stub_screen(monkeypatch, lines, *, wait: bool = False, screen_parts: dict | None = None) -> None:
    """Each line reaches the REPL's Enter handler in order, then EOF once
    every turn they started has ended (EOF cancels a running turn). The lines
    arrive back to back, so one typed behind a turn queues or steers; with
    `wait` each line is sent once the turns before it have ended, as at an
    idle prompt.

    Once the REPL closes its screen, as `exit` or a chosen `/session` does,
    no further line is typed and no EOF follows.

    `lines` may instead be an async function; it is called with the Enter
    handler, and with the ex line's handler `on_ex(line, editor)` as well
    when it takes two arguments. EOF follows when it returns and the turns
    have ended."""
    sessions: list[repl.Repl] = []

    async def run(session, build_screen=None):
        sessions.append(session)
        return await _run(session, build_screen)

    monkeypatch.setattr(repl.Repl, "run", run)
    monkeypatch.setattr(screen, "build_app", _screen(lines, wait, screen_parts, lambda: sessions[-1]))


def run_async(monkeypatch, cfg, lines, *, wait: bool = False, screen_parts: dict | None = None,
              trace_to: Path | None = None, model: str | None = None, **state_kwargs) -> dict:
    """Run the REPL over `lines` (see `stub_screen`) and return its state.
    ``model`` is the run's --model."""
    cfg = run_assembly.route(cfg, model)
    state, prompt_spec = repl_state(cfg, **state_kwargs)
    state.debug_file = trace_to
    session = repl.Repl(cfg, state)
    return owning_loop.run_owning_loop(session.run(_screen(lines, wait, screen_parts, lambda: session)))


def handled_while_a_turn_runs(monkeypatch, cfg, lines, **state_kwargs) -> list[str]:
    """Type a prompt, then each of `lines` while the turn it started still
    runs; the ones that were not refused because it does, in order."""
    started, release = asyncio.Event(), asyncio.Event()
    refused: list[str] = []

    async def turn(*args, **kwargs):
        if not started.is_set():
            started.set()
            await release.wait()

    run_command = repl_commands.run_command

    def recording(line, state, cfg, depth=0, **kwargs):
        ran, outcome = run_command(line, state, cfg, depth, **kwargs)
        if isinstance(outcome, msgs.Said) and outcome.message is msgs.TURN_RUNNING:
            refused.append(line)
        return ran, outcome

    async def typing(enter):
        await enter("go")
        await within(started.wait(), "the turn to start")
        for line in lines:
            await enter(line)
        release.set()

    monkeypatch.setattr(runtime, "run_turn_async", turn)
    monkeypatch.setattr(repl_commands, "run_command", recording)
    run_async(monkeypatch, cfg, typing, **state_kwargs)
    return [line for line in lines if line not in refused]


WAIT_TIMEOUT = 10


async def within(awaitable, what: str, timeout: float = WAIT_TIMEOUT):
    """The result of `awaitable`; the test fails naming `what` when it has
    not finished within `timeout` seconds. Something only a turn's model call
    produces is waited for this way, so a turn that fails fails the test
    instead of hanging it."""
    try:
        return await asyncio.wait_for(awaitable, timeout)
    except TimeoutError:
        raise AssertionError(f"waited {timeout}s for {what}") from None


async def thread_event(event: threading.Event, what: str, timeout: float = WAIT_TIMEOUT) -> None:
    """Wait off the loop for `event`, set on a tool's thread; the test fails
    as with `within` when it is not set within `timeout` seconds."""
    if not await asyncio.to_thread(event.wait, timeout):
        raise AssertionError(f"waited {timeout}s for {what}")


async def settled() -> None:
    """Let the screen writes a command queued on the loop land."""
    await asyncio.sleep(0)


async def output_of(enter, capsys, line: str) -> str:
    """What typing `line` into the Enter handler `enter` printed (see
    `stub_screen` for a `lines` function). A line typed before it may still
    have writes queued (`settled`); they land before the capture starts."""
    await settled()
    capsys.readouterr()
    await enter(line)
    await settled()
    return capsys.readouterr().out


class LiveScreen:
    """The screen `screen.build_app` makes, running: ``windows``, window 1's
    ``scrollback``, and the keys ``keymap`` binds."""

    def __init__(self, app, windows: screen.Windows, scrollback: screen_scrollback.Scrollback, keymap) -> None:
        self.app, self.windows, self.scrollback, self.keymap = app, windows, scrollback, keymap

    def press(self, action: str, *, paint: bool = True) -> None:
        """Press the first key sequence bound to ``action`` and normally paint."""
        for name in self.keymap[action][0]:
            self.app.key_processor.feed(KeyPress(Keys(name) if name in Keys._value2member_map_ else name))
        self.app.key_processor.process_keys()
        if paint:
            self.paint()

    def paint(self) -> None:
        """Paint frames until one changes nothing: a frame can move the fold
        mark, which asks for the next one."""
        for _ in range(5):
            text = self.scrollback.text
            self.app._redraw()
            if self.scrollback.text == text:
                return

    def shown(self) -> tuple[int, int]:
        """The first and last line of window 1 on screen at the last paint."""
        return self.windows.shown_lines(self.windows.view(1))

    def row_of_line(self, line: int) -> int | None:
        """The screen row line ``line`` was on at the last paint; None off screen."""
        lines = self.windows.view(1).window.lines
        return lines.index(line) if line in lines else None


def painted_rows(app) -> list[str]:
    """The text of every row of the terminal at the last paint, plain."""
    data = app.renderer.last_rendered_screen.data_buffer
    size = app.output.get_size()
    return ["".join(data[y][x].char for x in range(size.columns)).rstrip() for y in range(size.rows)]


@contextlib.asynccontextmanager
async def live_screen(**build_kwargs):
    """The real screen running on a terminal of 80 columns and 40 rows that
    nothing reads (`LiveScreen`); keyword arguments go to `screen.build_app`."""
    keymap = build_kwargs.pop("keymap", None) or keys.default_keymap()
    windows = screen.Windows()

    def on_line(_line):
        pass

    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        app, scrollback = screen.build_app(
            prompt="> ", history=None, completer=None, on_line=on_line, on_interrupt=lambda: None,
            on_eof=lambda: None, windows=windows, keymap=keymap, **build_kwargs)
        ready = asyncio.Event()
        task = asyncio.create_task(app.run_async(pre_run=ready.set))
        try:
            await within(ready.wait(), "the screen to start")
            live = LiveScreen(app, windows, scrollback, keymap)
            live.paint()
            yield live
        finally:
            if app.is_running:
                app.exit()
            await task


class _SizedOutput(DummyOutput):
    """A terminal that is not there, ``columns`` wide and ``rows`` tall."""

    def __init__(self, columns: int, rows: int) -> None:
        self._size = Size(rows=rows, columns=columns)

    def get_size(self) -> Size:
        return self._size


async def until(condition, what: str, timeout: float = WAIT_TIMEOUT) -> None:
    """Return once ``condition()`` holds; the test fails naming ``what`` when
    it has not within ``timeout`` seconds."""
    async def poll():
        while not condition():
            await asyncio.sleep(0.01)
    await within(poll(), what, timeout)


class ReplScreen:
    """The REPL running on its real screen (`run_on_screen`): type into it,
    press its keys, paint a frame and read what window 1 shows."""

    def __init__(self, session: repl.Repl, app, pipe) -> None:
        self.session, self.app, self._pipe = session, app, pipe

    @property
    def windows(self) -> screen.Windows:
        return self.session.state.windows.windows

    @property
    def scrollback(self) -> screen_scrollback.Scrollback:
        return self.windows.view(1).scrollback

    async def enter(self, line: str) -> None:
        """Type ``line`` and Enter, and wait for the turns it started to end."""
        buffer = self.app.current_buffer
        self._pipe.send_text(line)
        await until(lambda: buffer.text == line, f"{line!r} on the input line")
        self._pipe.send_text("\r")
        await until(lambda: buffer.text == "", f"{line!r} to be sent")
        await settled()
        await self.idle()

    async def idle(self) -> None:
        """Wait for every queued turn to end, and the writes it queued to land."""
        await self.session.idle()
        for _ in range(3):
            await settled()

    def press(self, action: str) -> None:
        """Press the first key sequence the keymap binds to ``action``, and paint."""
        for name in (self.session.state.keymap or keys.default_keymap())[action][0]:
            self.app.key_processor.feed(KeyPress(Keys(name) if name in Keys._value2member_map_ else name))
        self.app.key_processor.process_keys()
        self.paint()

    def paint(self) -> None:
        """Paint frames until one changes nothing (one can move the fold mark)."""
        for _ in range(5):
            text = self.scrollback.text
            self.app._redraw()
            if self.scrollback.text == text:
                return

    def shown(self) -> tuple[int, int]:
        """The first and last line of window 1 on screen at the last paint."""
        return self.windows.shown_lines(self.windows.view(1))

    def rows(self) -> list[str]:
        """The text of the lines window 1 showed at the last paint, plain."""
        top, bottom = self.shown()
        return [fset.plain(self.scrollback.line(n)) for n in range(top, bottom + 1)]

    def screen_rows(self) -> list[str]:
        return painted_rows(self.app)

    def status(self) -> str:
        """The status bar as it reads now."""
        return fset.plain(self.session.status(self.app.output.get_size().columns))


def run_on_screen(monkeypatch, cfg, script, *, columns: int = 200, rows: int = 50, history=None, **state_kwargs):
    """Run the REPL on its real screen, on a terminal ``columns`` by ``rows``
    that nothing reads, and ``await script(ReplScreen)`` once it is up; then
    it is closed. Returns the session's state."""
    # Quitting sets it for the whole process, which goes on with the next test.
    monkeypatch.setattr(turn_dispatch, "_ABANDON", Future())
    state, prompt_spec = repl_state(cfg, **state_kwargs)
    session = repl.Repl(cfg, state, history=history)

    async def main():
        with create_pipe_input() as pipe, create_app_session(input=pipe, output=_SizedOutput(columns, rows)):
            run = asyncio.ensure_future(session.run())
            app_session = get_app_session()
            await until(lambda: run.done() or (app_session.app is not None and app_session.app.is_running),
                        "the screen to start")
            if not run.done():
                live = ReplScreen(session, app_session.app, pipe)
                try:
                    await settled()
                    live.paint()
                    await script(live)
                finally:
                    session._on_eof()
            return await within(run, "the REPL to close")

    return owning_loop.run_owning_loop(main())


def type_into_js(monkeypatch, lines, *argv: str, wait: bool = True, screen_parts: dict | None = None) -> int:
    """The exit code of `js ARGV` started at a terminal, its REPL fed `lines`
    (see `stub_screen`), each once the turns before it have ended."""
    stub_screen(monkeypatch, lines, wait=wait, screen_parts=screen_parts)
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    return cli.main(list(argv))
