"""The harness bench's scenarios, each run in a process of its own by ``run.py``.

    python bench/harness/scenarios.py NAME      # prints one JSON object of metrics

Every metric is a time in milliseconds unless its name says otherwise
(``_us`` microseconds, ``_s`` seconds, ``_mb``). A scenario builds what it
needs under the JS_HOME ``run.py`` gave it and touches nothing else.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import statistics
import sys
import time
import types
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _timed(fn, n: int) -> float:
    """Median wall microseconds of one ``fn()`` over ``n`` calls, after one warm call."""
    fn()
    samples = []
    for _ in range(n):
        start = time.perf_counter()
        fn()
        samples.append(time.perf_counter() - start)
    return statistics.median(samples) * 1e6


def _work() -> Path:
    work = Path(os.environ["JS_BENCH_WORK"])
    work.mkdir(parents=True, exist_ok=True)
    return work


def _quiet():
    """js's own stdout and stderr go nowhere; the metrics go to the real stdout."""
    real = sys.stdout
    sys.stdout = io.StringIO()
    sys.stderr = io.StringIO()
    return real


def _cfg(session: str | None = None, cwd: Path | None = None):
    from js import run_assembly
    from js.config import InvocationSources, from_env

    cfg = from_env(save_session=session is not None, sources=InvocationSources(), session=session,
                   cwd=cwd or _work())
    return run_assembly.settle(cfg, model="fake")


# ------------------------------------------------------------------ config

def config() -> dict:
    """Reading the layered settings and settling a run, as every agent start does."""
    from js import run_assembly
    from js.config import InvocationSources, from_env

    cwd = _work()
    load = lambda: from_env(save_session=False, sources=InvocationSources(), cwd=cwd)  # noqa: E731
    cfg = load()
    return {
        "from_env": _timed(load, 20) / 1000,
        "settle": _timed(lambda: run_assembly.settle(cfg, model="fake"), 20) / 1000,
    }


# ------------------------------------------------------------------- tools

def tools() -> dict:
    """One call of each local tool through the dispatcher a turn uses
    (argument repair, trace, the tool, result cap, console and transcript
    render), and the same call to the handler alone."""
    from js import runtime, transcript as transcript_mod, turn_dispatch
    from js.toolkit import ToolContext
    from js.toolkit.core import call_tool

    work = _work()
    settled = _cfg()
    cfg, registry = settled.config, settled.registry
    small = work / "small.py"
    small.write_text("def f(x):\n    return x + 1\n" * 20)
    big = work / "big.py"
    big.write_text("".join(f"def f{i}(x):\n    return x + {i}  # line of code number {i}\n" for i in range(1500)))
    tree = work / "tree"
    for i in range(200):
        d = tree / f"pkg{i % 10}"
        d.mkdir(parents=True, exist_ok=True)
        (d / f"mod{i}.py").write_text(f"import os\n\ndef handler_{i}():\n    return {i}\n")
    target = work / "edit.py"
    target.write_text("alpha = 1\nbeta = 2\ngamma = 3\n" * 30)
    context = ToolContext(cwd=work, config=cfg)
    telemetry = runtime.Telemetry(debug_log=None)
    transcript_mod.sync_transcript_sink(cfg, getattr(cfg, "settings", {}) or {}, telemetry)
    flip = [0]

    def patch_args() -> dict:
        flip[0] += 1
        old, new = ("alpha = 1", "alpha = 9") if flip[0] % 2 else ("alpha = 9", "alpha = 1")
        return {"file_path": str(target), "old_string": old, "new_string": new, "replace_all": True}

    doomed = work / "doomed.txt"

    def remove_args() -> dict:
        doomed.write_text("gone\n")
        return {"path": str(doomed), "permanent": True}

    notebook = work / "book.ipynb"
    notebook.write_text(json.dumps({"cells": [{"cell_type": "code", "id": "c1", "metadata": {}, "outputs": [],
                                               "execution_count": None, "source": "x = 1\n"}],
                                    "metadata": {}, "nbformat": 4, "nbformat_minor": 5}))
    skills = sorted(p.name for p in (HERE.parent.parent / "defaults" / "skills").iterdir() if p.is_dir())
    calls = {
        "read_small": ("read", lambda: {"file_path": str(small)}, 200),
        "read_big": ("read", lambda: {"file_path": str(big)}, 50),
        "write": ("write", lambda: {"file_path": str(work / "out.txt"), "content": "hello\n" * 50}, 100),
        "patch": ("patch", patch_args, 100),
        "fs_search_files": ("fs_search", lambda: {"pattern": "mod1*.py", "path": str(tree), "output_mode": "files"}, 50),
        "fs_search_content": ("fs_search", lambda: {"pattern": "def handler_1", "path": str(tree),
                                                    "output_mode": "content"}, 50),
        "shell_true": ("shell", lambda: {"command": "true"}, 30),
        "shell_echo": ("shell", lambda: {"command": "echo hello"}, 30),
        "plan": ("plan", lambda: {"plan_name": "bench", "version": 1, "content": "# plan\n\n- one\n- two\n"}, 100),
        "remove": ("remove", remove_args, 50),
        "notebook_edit": ("notebook_edit", lambda: {"file_path": str(notebook), "cell_id": "c1",
                                                    "new_source": f"x = {flip[0]}\n"}, 50),
        "skill": ("skill", lambda: {"name": skills[0] if skills else ""}, 50),
        "fetch_local": ("fetch", lambda: {"url": os.environ["JS_BASE_URL"] + "/models", "raw": True}, 20),
    }
    for seen in (target, notebook):  # patch and notebook_edit want the file read
        call_tool(registry.resolve("read"), {"file_path": str(seen)}, context)
    out: dict = {}
    for label, (name, args, n) in calls.items():
        tool = registry.resolve(name)
        if tool is None:
            continue
        try:
            first = call_tool(tool, args(), context)
        except Exception as exc:  # noqa: BLE001 - a tool this build cannot call is left out
            out[f"{label}_error"] = f"{type(exc).__name__}: {exc}"[:120]
            continue
        if isinstance(first, str) and first.startswith("ERROR"):
            out[f"{label}_error"] = first[:120]
            continue
        out[f"{label}_handler_us"] = round(_timed(lambda: call_tool(tool, args(), context), n))  # noqa: B023
        out[f"{label}_dispatch_us"] = round(_timed(
            lambda: turn_dispatch._dispatch(name, json.dumps(args()), telemetry, 200_000, True,  # noqa: B023
                                            None, registry, context), n))
    return out


# ----------------------------------------------------------------- session

def session() -> dict:
    """Saving into, replaying and listing sessions."""
    from js import memory

    work = _work()
    f = work / "sessions" / "big.jsonl"
    f.parent.mkdir(parents=True, exist_ok=True)
    blob = "line of tool output with some code in it\n" * 100
    messages: list[dict] = [{"role": "user", "content": "go"}]
    saves = []
    for i in range(300):
        messages.append({"role": "assistant", "content": "", "tool_calls": [
            {"id": f"c{i}", "type": "function", "function": {"name": "read", "arguments": "{\"file_path\": \"x\"}"}}]})
        messages.append({"role": "tool", "tool_call_id": f"c{i}", "content": blob})
        start = time.perf_counter()
        memory.persist_messages(f, messages)
        saves.append(time.perf_counter() - start)
    out = {
        "save_300_rounds_total": sum(saves) * 1000,
        "save_last": saves[-1] * 1000,
        "replay_1_4mb": _timed(lambda: memory.load_replay_messages(f), 10) / 1000,
    }
    try:
        from js import session_query

        for i in range(200):
            g = f.parent / f"s{i:03d}.jsonl"
            memory.persist_messages(g, [{"role": "user", "content": f"question {i}"},
                                        {"role": "assistant", "content": f"answer {i}"}])
        lister = getattr(session_query, "list_sessions", None)
        if lister is not None:
            out["list_200_sessions"] = _timed(lambda: lister(f.parent), 5) / 1000
    except Exception as exc:  # noqa: BLE001
        out["list_error"] = f"{type(exc).__name__}: {exc}"[:120]
    return out


# ------------------------------------------------------------------ budget

def budget() -> dict:
    """What a model call spends before it sends anything, on a long history:
    the tool specs, the token estimate and the conversion to SDK messages."""
    from js import context_budget, model_client

    settled = _cfg()
    registry = settled.registry
    blob = "line of tool output with some code in it\n" * 100
    messages: list[dict] = [{"role": "system", "content": settled.system}, {"role": "user", "content": "go"}]
    for i in range(300):
        messages.append({"role": "assistant", "content": "", "tool_calls": [
            {"id": f"c{i}", "type": "function", "function": {"name": "read", "arguments": "{\"file_path\": \"x\"}"}}]})
        messages.append({"role": "tool", "tool_call_id": f"c{i}", "content": blob})
    specs = registry.openai_specs()
    out = {
        "openai_specs": _timed(registry.openai_specs, 50) / 1000,
        "specs_to_ai_tools": _timed(lambda: model_client.tool_specs_to_ai_tools(specs), 50) / 1000,
        "estimate_request_tokens_600_messages": _timed(
            lambda: context_budget.estimate_request_tokens(messages=messages, tools=specs), 10) / 1000,
    }
    state = context_budget.TokenState()
    usage = types.SimpleNamespace(input_tokens=400_000, output_tokens=50)

    def record() -> None:
        state.record_provider_usage(usage, message_count=len(messages), messages=messages,
                                    system=settled.system, tools=specs)

    out["record_usage_600_messages"] = _timed(record, 10) / 1000
    out["budget_status_600_messages"] = _timed(
        lambda: state.budget_status(system=settled.system, messages=messages, tools=specs,
                                    context_window=1_000_000), 10) / 1000
    return out


# -------------------------------------------------------------------- turn

def turn() -> dict:
    """One turn of 40 tool rounds and a 2000-token reply against the fake
    model, in this process: js's CPU for the whole turn, with the console
    drawing to a discarded stdout as `-p` does."""
    from js import runtime, transcript as transcript_mod
    from js.conversation import Conversation
    from js.toolkit import ToolContext

    work = _work()
    settled = _cfg(session="bench-turn")
    cfg = settled.config
    context = ToolContext(cwd=work, config=cfg)
    telemetry = runtime.Telemetry(debug_log=cfg.debug_log)
    transcript_mod.sync_transcript_sink(cfg, getattr(cfg, "settings", {}) or {}, telemetry)
    chat = Conversation(cfg, settled.system, registry=settled.registry, context=context, telemetry=telemetry)
    kwargs = settled.turn_kwargs()

    async def go() -> None:
        await chat.turn({"role": "user", "content": "bench turn go"}, **kwargs)

    cpu, wall = time.process_time(), time.perf_counter()
    asyncio.run(go())
    cpu, wall = time.process_time() - cpu, time.perf_counter() - wall
    rounds = sum(1 for m in chat.messages if m.get("role") == "tool")
    return {"turn_cpu_s": cpu, "turn_wall_s": wall, "tool_rounds": rounds,
            "cpu_per_round": cpu / max(1, rounds) * 1000}


# ------------------------------------------------------------------ redraw

REDRAW_WORKERS = 8           # subagent windows streaming, each hidden
REDRAW_CHUNK_S = 0.01        # a chunk from each stream this often
REDRAW_SECONDS = 6.0
REDRAW_SIZE = (60, 200)      # rows, columns
REDRAW_KEY_S = 0.1           # a key typed at the prompt this often

_WORDS = ("the quick **brown** fox jumps over a `lazy` dog while seven agents argue about tabs and "
          "spaces in a terminal, then one of them writes a long sentence that wraps across the row ").split(" ")


def _coloured_line(n: int) -> str:
    """A scrollback row as js draws one: colour escapes around words, every
    seventh row wider than the screen so it wraps."""
    words = " ".join(_WORDS[(n + i) % len(_WORDS)] for i in range(12 if n % 7 else 48))
    return f"\x1b[38;2;120;160;220m●\x1b[39m row {n} \x1b[1m{words}\x1b[0m \x1b[38;2;90;90;90m({n % 97} ms)\x1b[39m\n"


async def _stream(writers, write, stop: asyncio.Event, counts: list[int], tag: str) -> None:
    """One agent's output, flat out until ``stop``: reasoning, a Markdown
    answer, a tool exchange redrawn while it runs, and printed rows, in the
    order a tool round draws them. ``writers`` is (reasoning_factory,
    display_factory, exchange_factory) as `runtime.Telemetry` holds them."""
    reasoning_factory, display_factory, exchange_factory = writers
    n = 0

    async def tick() -> None:
        counts[0] += 1
        await asyncio.sleep(REDRAW_CHUNK_S)

    while not stop.is_set():
        thinking = reasoning_factory(2)
        for i in range(15):
            thinking.append(f"{_WORDS[(n + i) % len(_WORDS)]} ")
            await tick()
        thinking.answer_started()
        thinking.finish(300 + n)
        answer = display_factory(True)
        for i in range(60):
            word = _WORDS[(n + i) % len(_WORDS)]
            answer.chunk("text", word + ("\n\n" if i % 20 == 19 else " "))
            await tick()
        answer.finish()
        exchange = exchange_factory()
        head = f"\x1b[38;2;120;200;120m●\x1b[39m read {tag}/file{n}.py"
        exchange.open(head + "\n")
        for i in range(5):
            exchange.update(head + "".join(f"\n  │ line {j}" for j in range(i + 1)) + "\n")
            await tick()
        exchange.close(head + "  (40 lines)\n", head + "".join(f"\n  │ line {j}" for j in range(40)) + "\n")
        for i in range(5):
            write(_coloured_line(n + i))
            await tick()
        n += 1


def redraw() -> dict:
    """The REPL screen while subagents stream: ``REDRAW_WORKERS`` hidden
    subagent windows with output arriving every ``REDRAW_CHUNK_S``, first
    with window 1 idle, then with window 1 streaming too. Each case is a
    screen of its own on a ``REDRAW_SIZE`` terminal that writes to
    /dev/null, run for ``REDRAW_SECONDS``: renders a second, the time they
    took, the main thread's CPU, how late a 5 ms timer fires (the loop's
    lag), and how long a key typed at the prompt takes to reach the screen."""
    out: dict = {}
    for case in ("hidden", "visible"):
        out.update({f"{case}_{k}": v for k, v in asyncio.run(_redraw_case(case == "visible")).items()})
    return out


async def _redraw_case(visible: bool) -> dict:
    from prompt_toolkit.application import create_app_session
    from prompt_toolkit.data_structures import Size
    from prompt_toolkit.history import InMemoryHistory
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output.vt100 import Vt100_Output

    from js import display, repl, screen, status_bar, subagent_windows, supervisor

    loop = asyncio.get_running_loop()
    rows, cols = REDRAW_SIZE
    os.environ["COLUMNS"] = str(cols)  # what blocks are wrapped to (`text_layout.terminal_width`)
    sink = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115 - closed below
    output = Vt100_Output(sink, lambda: Size(rows=rows, columns=cols), term="xterm-256color")
    sup = supervisor.Supervisor(loop)
    windows = screen.Windows()
    children = subagent_windows.SubagentWindows(windows, sup)
    chat = _work() / "sessions" / "bench" / "chat-bench"
    chat.mkdir(parents=True, exist_ok=True)
    (chat / "session.jsonl").touch()
    cfg = types.SimpleNamespace(provider_id="fake", model="fake-model", agent_id="coder",
                                session_file=chat / "session.jsonl")
    state = types.SimpleNamespace(provider_id=None, model=None, windows=children)
    stop = asyncio.Event()
    counts = [0]
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=output):
        app, scrollback = screen.build_app(
            prompt="> ", history=InMemoryHistory(), completer=None, on_line=lambda line: asyncio.sleep(0),
            on_interrupt=lambda: None, on_eof=lambda: None, turn_active=lambda: True,
            status=lambda width: repl._status_bar_line(cfg, state, True, width), windows=windows)
        children.attach(app)
        scrollback.append("".join(_coloured_line(n) for n in range(3000)))
        scrollback.flush()
        main = (lambda level: screen.ScreenReasoningDisplay(loop, scrollback, level),
                lambda markdown: display.Display(sys.stdout.write, live=screen.ScreenLive(loop, scrollback, app),
                                                 flush=sys.stdout.flush),
                lambda: screen.ScreenExchange(loop, scrollback))
        renders: list[tuple[float, float]] = []  # (start, end) of each render
        render = app.renderer.render

        def timed_render(*args, **kwargs):
            start = time.perf_counter()
            try:
                return render(*args, **kwargs)
            finally:
                renders.append((start, time.perf_counter()))

        app.renderer.render = timed_render
        lags: list[float] = []
        keys: list[float] = []

        async def probe() -> None:
            while not stop.is_set():
                start = time.perf_counter()
                await asyncio.sleep(0.005)
                lags.append(time.perf_counter() - start - 0.005)

        async def typist() -> None:
            # A key is on screen when the first render that starts after the
            # input buffer took it ends.
            buffer = app.layout.current_buffer
            landed: list[float] = []
            buffer.on_text_changed += lambda _buffer: landed.append(time.perf_counter())
            while not stop.is_set():
                await asyncio.sleep(REDRAW_KEY_S)
                if len(buffer.text) > 60:
                    buffer.reset()
                landed.clear()
                typed = time.perf_counter()
                pipe.send_text("x")
                shown = None
                while shown is None and not stop.is_set():
                    await asyncio.sleep(0.001)
                    shown = next((end for start, end in renders[-10:] if start >= landed[0]), None) if landed else None
                if shown is not None:
                    keys.append(shown - typed)

        async def driven() -> dict:
            await asyncio.sleep(0.5)
            streams = []
            with screen.capture_stdio(loop, scrollback):
                for i in range(REDRAW_WORKERS):
                    window = children.open({"agent": f"worker-{i}", "provider": "fake", "model": "fake-model",
                                            "session_file": ""})
                    window.scrollback.append("".join(_coloured_line(n) for n in range(1500)))
                    window.scrollback.flush()
                    telemetry = window.telemetry(None)

                    async def run(window=window, telemetry=telemetry, i=i) -> None:
                        window.running(None)
                        with window.writing():
                            await _stream((telemetry.reasoning_factory, telemetry.display_factory,
                                           telemetry.exchange_factory), sys.stdout.write, stop, counts, f"w{i}")
                    streams.append(loop.create_task(run()))
                if visible:
                    streams.append(loop.create_task(_stream(main, sys.stdout.write, stop, counts, "main")))
                tasks = [loop.create_task(probe()), loop.create_task(typist()),
                         loop.create_task(status_bar.tick(app, lambda: True))]
                await asyncio.sleep(0.5)
                del renders[:], lags[:], keys[:]
                counts[0] = 0
                drawn_before = app.render_counter
                cpu, wall = time.thread_time(), time.perf_counter()
                await asyncio.sleep(REDRAW_SECONDS)
                cpu, wall = time.thread_time() - cpu, time.perf_counter() - wall
                result = {
                    "renders_per_s": round((app.render_counter - drawn_before) / wall, 1),
                    "render_ms_mean": statistics.mean(end - start for start, end in renders) * 1000 if renders else 0.0,
                    "render_cpu_pct": sum(end - start for start, end in renders) / wall * 100,
                    "main_thread_cpu_pct": cpu / wall * 100,
                    "chunks_per_s": round(counts[0] / wall),
                    "loop_lag_p50_ms": statistics.median(lags) * 1000 if lags else 0.0,
                    "loop_lag_p99_ms": sorted(lags)[int(len(lags) * 0.99)] * 1000 if lags else 0.0,
                    "key_to_screen_p50_ms": statistics.median(keys) * 1000 if keys else 0.0,
                    "key_to_screen_max_ms": max(keys) * 1000 if keys else 0.0,
                }
                stop.set()
                for task in [*streams, *tasks]:
                    task.cancel()
                await asyncio.gather(*streams, *tasks, return_exceptions=True)
            return result

        app_task = loop.create_task(app.run_async())
        try:
            result = await driven()
        finally:
            if app.future is not None and not app.future.done():
                app.exit()
            await asyncio.gather(app_task, return_exceptions=True)
            sink.close()
    return result


SCENARIOS = {"config": config, "tools": tools, "session": session, "budget": budget, "turn": turn,
             "redraw": redraw}


if __name__ == "__main__":
    name = sys.argv[1]
    real = _quiet()
    from js import paths

    paths.configure_home()
    result = SCENARIOS[name]()
    real.write(json.dumps({k: (round(v, 3) if isinstance(v, float) else v) for k, v in result.items()}) + "\n")
