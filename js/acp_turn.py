"""Run an ACP prompt through the installed js headless entry point."""

import asyncio
import functools
import io
import json
import os
import queue
import signal
import sys
import threading
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from pathlib import Path
from typing import Any

from .capped_process import descendants, kill_pids

# The exit code of a run that was interrupted, as a hold does to an idle one.
INTERRUPTED = 130

# Why a call was not run when the server is gone.
CLOSED = "Tool approval connection closed"

# What of a call's output the client is shown: its start and, since a command
# says how it went at the end, more of its end.
OUTPUT_HEAD_CHARS = 2_048
OUTPUT_TAIL_CHARS = 6_144
# The same for a client that takes outputs whole.
WHOLE_CHARS = 512 * 1024
# A file whose two texts together are longer is shown as changed, with no diff.
DIFF_MAX_CHARS = 1024 * 1024
# How often the client is shown what a running command has printed.
OUTPUT_EVERY_S = 1.0

Emit = Callable[[dict], Awaitable[None]]
Approve = Callable[[dict], Awaitable[str | None]]


def shown(text: str, whole: bool = False) -> str:
    """``text`` cut in the middle when it is long, or with ``whole`` when it is huge."""
    head, tail = (WHOLE_CHARS, WHOLE_CHARS) if whole else (OUTPUT_HEAD_CHARS, OUTPUT_TAIL_CHARS)
    left_out = len(text) - head - tail
    if left_out <= 0:
        return text
    return f"{text[:head]}\n[{left_out} characters not shown]\n{text[-tail:]}"


# Between a command and what the client put beside it in one prompt.
BESIDE = "\x1e"


class TurnError(RuntimeError):
    """The worker could not complete the turn."""


class LaterError(Exception):
    """An approval's answer while the turn is on hold: ask again once it goes on."""


class TurnInput:
    """What the client says to a turn while it runs. The worker adds a steer
    to the conversation at its next tool boundary and reports how many it
    took; ``waiting`` holds the ones no worker has taken. After `hold` the
    worker starts nothing more until a steer: ``held`` is set once it stands
    still with a tool or a subagent running, and a turn with neither ends."""

    def __init__(self) -> None:
        self.waiting: list[dict] = []
        self.holding = False
        self.held = asyncio.Event()
        self._stdin = None
        self._hold_line = b""

    async def steer(self, text: str, files: list[str] | None = None, typed: str | None = None) -> dict:
        """Say ``text`` to the turn, with ``files`` attached, and let it go on.
        ``typed`` is what of it the user typed, None for all of it. Returns
        what stands in ``waiting`` until it is taken."""
        steer = {"steer": text, "files": list(files or []), "typed": text if typed is None else typed}
        self.waiting.append(steer)
        self.holding, self._hold_line = False, b""
        self.held.clear()
        if self._stdin is not None:
            await _write_input(self._stdin, _json_line(steer))
        return steer

    async def hold(self, tools: int) -> None:
        """Start nothing more: ``tools`` tool calls are running now."""
        self.holding, self._hold_line = True, _json_line({"hold": True, "tools": tools})
        if self._stdin is not None:
            await _write_input(self._stdin, self._hold_line)

    def take_waiting(self) -> tuple[str, list[str], str]:
        """The steers no worker took, as the text and files of one prompt and
        what of it was typed. A command is a prompt of its own."""
        count = next((n for n, steer in enumerate(self.waiting) if n and "/" in (
            steer["steer"].lstrip()[:1], self.waiting[0]["steer"].lstrip()[:1])), len(self.waiting))
        taken, self.waiting = self.waiting[:count], self.waiting[count:]
        return ("\n\n".join(steer["steer"] for steer in taken if steer["steer"]),
                [path for steer in taken for path in steer["files"]],
                "\n\n".join(steer["typed"] for steer in taken))

    async def _attach(self, stdin) -> None:
        # Steers received during drain join the same backlog.
        for steer in self.waiting:
            await _write_input(stdin, _json_line(steer))
        if self._hold_line:
            await _write_input(stdin, self._hold_line)
        self._stdin = stdin

    def _taken(self, count: int) -> None:
        del self.waiting[:count]


async def _write_input(stream, payload: bytes) -> None:
    try:
        stream.write(payload)
        await stream.drain()
    except (BrokenPipeError, ConnectionResetError):
        pass


async def _stderr_tail(stream) -> str:
    tail = b""
    while chunk := await stream.read(4096):
        tail = (tail + chunk)[-4096:]
    return tail.decode("utf-8", errors="replace").strip()


async def _stop(process, stderr: asyncio.Task) -> None:
    process.stdin.close()
    children = {pid for pid, _ in descendants(process.pid)}
    with suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGTERM)
    # Drain pipes while the worker handles SIGTERM and saves the session.
    async def drain_stdout():
        while await process.stdout.read(65536):
            pass

    drain = asyncio.create_task(drain_stdout())
    try:
        await asyncio.wait({drain, stderr}, timeout=1)
    finally:
        children.update(pid for pid, _ in descendants(process.pid))
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        kill_pids(children)
        await process.wait()
        await asyncio.gather(drain, stderr)


async def _decide(approve: Approve, call: dict) -> dict:
    """The answer to a worker that asks whether ``call`` may run."""
    try:
        refusal = await approve(call)
    except LaterError:
        return {"later": True}
    except Exception:  # noqa: BLE001 - a failed decision refuses the call
        refusal = "Tool approval failed"
    if refusal is not None and not isinstance(refusal, str):
        refusal = "Invalid tool approval decision"
    return {"refusal": refusal}


async def _while_running(process, step: Awaitable[Any]) -> Any:
    """What ``step`` comes to, or None when ``process`` ends before it does."""
    task, ended = asyncio.ensure_future(step), asyncio.ensure_future(process.wait())
    try:
        await asyncio.wait({task, ended}, return_when=asyncio.FIRST_COMPLETED)
        return task.result() if task.done() else None
    finally:
        task.cancel()
        ended.cancel()


async def run_turn(
    *,
    cwd: Path,
    session_id: str,
    text: str,
    options: list[str],
    mcp_servers: dict,
    emit: Emit,
    approve: Approve | None = None,
    steers: TurnInput | None = None,
    files: list[str] | None = None,
    typed: str | None = None,
    subagents: bool = False,
    whole: bool = False,
) -> None:
    """Emit js JSON-stream records for a saved session. Cancel the task to stop.
    ``files`` are attached to the prompt, and ``typed`` is what of ``text`` the
    user typed, None for all of it. ``steers`` reaches the worker for as long
    as it runs. With ``subagents`` the words of each subagent are emitted too,
    and with ``whole`` its use of tokens and each output uncut."""
    payload = _json_line({"prompt": text, "typed": text if typed is None else typed, "mcp_servers": mcp_servers,
                          "approval": approve is not None, "subagents": subagents, "whole": whole,
                          "server": os.getpid()})
    launch = asyncio.create_task(asyncio.create_subprocess_exec(
        sys.executable, "-I", "-m", "js.acp_turn",
        *options, *(f"--file={path}" for path in files or ()),
        "--session=" + session_id, "--json-stream", "-p", "-",
        cwd=cwd, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE, start_new_session=True, limit=16 * 1024 * 1024,
    ))
    try:
        process = await asyncio.shield(launch)
    except asyncio.CancelledError:
        process = await launch
        await _stop(process, asyncio.create_task(_stderr_tail(process.stderr)))
        raise
    except OSError as exc:
        raise TurnError(f"Could not start js worker: {exc}") from exc

    stderr = asyncio.create_task(_stderr_tail(process.stderr))
    end = None
    error = None
    try:
        await _write_input(process.stdin, payload)
        if steers is not None:
            await steers._attach(process.stdin)
        while True:
            try:
                line = await process.stdout.readline()
                if not line:
                    break
                event = json.loads(line)
                if not isinstance(event, dict) or not isinstance(event.get("type"), str):
                    raise ValueError("expected a typed object")
                if end is not None:
                    raise ValueError("event after end")
            except ValueError as exc:
                raise TurnError("Invalid js worker JSON stream") from exc
            if event["type"] == "approval":
                if approve is None or not isinstance(event.get("call"), dict):
                    raise TurnError("Unexpected js worker approval request")
                decision = await _while_running(process, _decide(approve, event["call"]))
                if decision is None:
                    break
                await _write_input(process.stdin, _json_line({"id": event.get("id"), **decision}))
                continue
            if event["type"] == "steered":
                if steers is not None:
                    steers._taken(int(event.get("count", 0)))
                continue
            if event["type"] == "held":
                if steers is not None and steers.holding:
                    await emit(event)
                    steers.held.set()
                continue
            if event["type"] == "error":
                error = event.get("message") or error
            if event["type"] == "end":
                end = event
            await emit(event)
        code = await process.wait()
        diagnostic = await asyncio.shield(stderr)
        if code == INTERRUPTED and steers is not None and steers.holding:
            return
        if code or end is None or end.get("ok") is not True:
            detail = error or diagnostic or f"js worker exited with status {code} and said nothing"
            raise TurnError(detail)
    finally:
        if steers is not None:
            steers._stdin = None
        if process.returncode is None or not stderr.done():
            cleanup = asyncio.create_task(_stop(process, stderr))
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                await cleanup
                raise
        process.stdin.close()


def _json_line(value: dict) -> bytes:
    return (json.dumps(value) + "\n").encode()


def _input_lines(fd: int):
    """Each line the server writes to ``fd``. A raw read: a thread blocked in
    it holds nothing that the exit of the worker waits for."""
    rest = b""
    while chunk := os.read(fd, 65536):
        *lines, rest = (rest + chunk).split(b"\n")
        yield from lines


class _Client:
    """The server's side of a worker's run: its lines after the request, which
    are a steer or a hold at any time and an answer to each approval asked
    for, by the number it was asked with."""

    def __init__(self, subagents: bool = False, whole: bool = False) -> None:
        # Whether the client is told what each subagent says, and gets outputs whole.
        self.subagents, self.whole = subagents, whole
        self._answers: dict[int, queue.SimpleQueue[dict]] = {}
        self._asked = 0
        self._closed = False
        self.steers: list[dict] = []
        self.held = False
        # Clear while held, for the threads that wait to ask again.
        self._going = threading.Event()
        self._going.set()
        # The subagents a hold paused.
        self._paused: list[Any] = []
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._go_on = asyncio.Event()
        self._turn: asyncio.Future | None = None
        self._context: Any = None
        self._state: Any = None
        # Why a compaction a command asked for was skipped, while one runs.
        self.skipped: str | None = None
        self._cut = False

    def read(self, lines) -> None:
        for line in lines:
            message = json.loads(line)
            if "steer" in message:
                self.steers.append(message)
                self.held = False
                self._going.set()
                self._call(self._release)
            elif "hold" in message:
                self.held = True
                self._going.clear()
                self._call(self._hold, message["tools"])
            else:
                self._answers.pop(message["id"]).put(message)
        # Set first: a question that comes after the last answer sees it.
        self._closed = True
        self._going.set()
        for answer in list(self._answers.values()):
            answer.put({"refusal": CLOSED})

    def _call(self, step, *args) -> None:
        # With no loop, before the first turn and after the last, `held` says it all.
        if self._loop is None:
            return
        try:
            self._loop.call_soon_threadsafe(step, *args)
        except RuntimeError:  # the last turn is over; the run only tidies up
            if self.held:
                self._emit("held")

    def _emit(self, kind: str, **fields) -> None:
        from . import headless

        with self._lock:
            if (stream := headless.active) is not None:
                stream.emit(kind, **fields)

    def _hold(self, tools: int) -> None:
        """Stand still. A running tool goes on, and the turn waits at the
        boundary after it (`steer`); with none, the model's reply is cut."""
        if not self.held:
            return
        from .toolkit import task_jobs

        for job in task_jobs.jobs(self._context.task_owner) if self._context is not None else ():
            self._paused += task_jobs.pause_tree(job, True)
        if tools or self._turn is None or self._turn.done():
            self._emit("held")
        else:
            self._cut = True
            self._turn.cancel()

    def _release(self) -> None:
        if self.held:  # again, since the steer
            return
        while self._paused:
            self._paused.pop().pause(False)
        self._go_on.set()
        if self._message_waits():
            self._context.stops.wake()

    def _message_waits(self) -> bool:
        """Whether something the user said is for the model: js answers a command itself."""
        from . import acp_commands

        return any(steer.get("files") or acp_commands.for_model(
            steer["steer"].partition(BESIDE)[0], steer["typed"], self._state.settings)[0] for steer in self.steers)

    def subagent_began(self, worker) -> None:
        """One that starts while the turn is held waits with the others."""
        if self.held and not worker.paused:
            worker.pause(True)
            self._paused.append(worker)

    async def run_turn(self, turn, context) -> None:
        """Run ``turn`` on ``context``. One a hold cut returns when a subagent is
        still running, so the run waits for the steer with it, and else ends the run."""
        from .toolkit import core, task_jobs

        self._loop = asyncio.get_running_loop()
        self._context = context
        context.stops.message_waits = self._message_waits
        # The next turn has a worker of its own.
        context.stops.message_came = (f"{core.MESSAGE_CAME} What you waited on is killed when your turn "
                                      "ends: if it has to finish, wait for it again first.")
        self._cut = False
        self._turn = asyncio.ensure_future(turn)
        # Its message is in the chat from its first step on: a hold keeps that.
        await asyncio.sleep(0)
        if self.held:
            self._hold(0)
        try:
            await self._turn
        except asyncio.CancelledError:
            if not self._cut or asyncio.current_task().cancelling() or not task_jobs.outstanding(context.task_owner):
                raise
            self._emit("held")

    def _replied(self, used: int, worker: Any = None) -> None:
        """The model's reply is over, and the chat, or subagent ``worker``'s,
        fills ``used`` tokens of its context."""
        from . import context_window, usage

        cfg, size = getattr(self._context if worker is None else worker.context, "config", None), 0
        if cfg is None:
            return
        with suppress(Exception):  # a reply is a reply without the size of its model's window
            size = context_window.configured_context_window(
                cfg, lambda: context_window.resolve_context_window(cfg.model, cfg.provider_id, cfg.provider_base_url))
        session_file = cfg.session_file if worker is None else worker.session_file
        self._emit("reply", used=used, size=size, cost=usage.totals(session_file).cost,
                   **({} if worker is None else {"worker": worker.handle}))

    async def approve(self, call: dict) -> str | None:
        return await asyncio.to_thread(self._ask, call)

    def _ask(self, call: dict) -> str | None:
        from . import headless

        while True:
            answer: queue.SimpleQueue[dict] = queue.SimpleQueue()
            with self._lock:
                stream = headless.active
                if stream is None:
                    return "Tool approval stream unavailable"
                self._asked += 1
                self._answers[self._asked] = answer
                if self._closed:
                    return CLOSED
                stream.emit("approval", id=self._asked, call=call)
            decision = answer.get()
            if not decision.get("later"):
                return decision["refusal"]
            self._going.wait()

    async def expand(self, typed: str, text: str, state, cfg) -> str | None:
        """The message ``text``, of which the user typed ``typed``, is for the
        model; None for a command, which has run and whose answer the client
        has got."""
        from . import acp_commands, session_catalog

        self._state = state
        running = self._turn is not None and not self._turn.done()
        titled, self.skipped = session_catalog.session_title(cfg.session_file), None
        message, answer = await acp_commands.run(text, typed, state, cfg, turn_running=running)
        if message is not None:
            return message
        self._emit("reply")
        self._emit("text", delta=answer or self.skipped)
        self._emit("reply")
        if (title := session_catalog.session_title(cfg.session_file)) != titled:
            self._emit("title", title=title)
        return None

    async def steer(self, cfg, room) -> dict | None:
        """What the user said since the last call; while held, once they do."""
        from . import attach

        while self.held:
            self._go_on.clear()
            await self._go_on.wait()
        taken = [self.steers.pop(0) for _ in range(len(self.steers))]
        if not taken:
            return None
        self._emit("steered", count=len(taken))
        said = [await self.expand(steer["typed"], steer["steer"], self._state, cfg) if steer["steer"] else None
                for steer in taken]
        text = "\n\n".join(each for each in said if each)
        files = [path for steer in taken for path in steer.get("files", ())]
        if not files and not text:
            return None
        if not files:
            return {"role": "user", "content": text}
        return attach.build_user_message(text, files, cfg, missing_ok=True, room=room(),
                                         reference_over=cfg.attachment_inline_max)


class _Follower:
    """The sink that tells the server what js's own screen shows and the public
    JSON stream does not: how each call came out, a subagent's too, what a
    running command prints, where each subagent stands and how full the
    context is."""

    def __init__(self, server: _Client) -> None:
        self.server = server
        self._commands: dict[tuple, dict] = {}
        # The `task` calls whose subagents are still to start, and each
        # started job's call.
        self._tasks: list[tuple[str | None, str, list]] = []
        self._jobs: dict[str, str] = {}
        self._changed = threading.Event()
        self._thread: threading.Thread | None = None

    def emit(self, event) -> None:
        step = getattr(self, f"_on_{event.name}", None)
        if step is not None:
            step(**event.fields)

    @staticmethod
    def _by(context) -> str | None:
        return getattr(getattr(context, "task_worker", None), "handle", None)

    def _on_tool_call(self, *, name, args, context, call_id, **_) -> None:
        if name == "task" and isinstance(args, dict) and isinstance(args.get("tasks"), list):
            self._tasks.append((self._by(context), call_id, args["tasks"]))
        if name != "shell" or not isinstance(args, dict) or not args.get("command"):
            return
        self._commands[self._by(context), call_id] = {"context": context, "command": args["command"], "said": None}
        if self._thread is None:
            self._thread = threading.Thread(target=self._print, daemon=True)
            self._thread.start()

    def _print(self) -> None:
        """Say what each running command has printed since it was last said."""
        from .toolkit.shell import live_tail

        while True:
            time.sleep(OUTPUT_EVERY_S)
            for (worker, call_id), running in list(self._commands.items()):
                printed = live_tail(running["context"], running["command"], OUTPUT_TAIL_CHARS)
                text = "\n".join(printed[0]) if printed else None
                if text and text != running["said"] and (worker, call_id) in self._commands:
                    running["said"] = text
                    self.server._emit("call_output", id=call_id, worker=worker, text=shown(text))

    def _on_tool_result(self, *, name, args, result, context, view, call_id, **_) -> None:
        from . import headless

        worker, view = self._by(context), view or {}
        self._commands.pop((worker, call_id), None)
        text, _failed = headless.result_text(result)
        changed = isinstance(view.get("after"), str) and "path" in view
        if changed and len(view.get("before") or "") + len(view["after"]) <= DIFF_MAX_CHARS:
            diffs = [{key: view.get(key) for key in ("path", "before", "after")}]
        else:
            diffs = None
        self.server._emit(
            "call_done", id=call_id, worker=worker, ok=headless.tool_result_summary(result, name, args)["ok"],
            text=shown(text, self.server.whole),
            output=shown(view["stdout"], self.server.whole) if isinstance(view.get("stdout"), str) else None,
            exit_code=view.get("exit_code"), diffs=diffs)

    def _subagent(self, state: str, launch: dict) -> None:
        from . import usage
        from .toolkit.task_jobs import CURRENT_WORKER

        worker = CURRENT_WORKER.get()
        if worker is None:
            return
        if state == "running":
            self.server.subagent_began(worker)
        parent = worker.parent.handle if worker.parent is not None else None
        if worker.job.id not in self._jobs:
            # Its job does not know the call that started it.
            for task in self._tasks:
                by, call_id, prompts = task
                if by == parent and len(prompts) == launch["total"] and str(prompts[launch["index"] - 1]) == worker.prompt:
                    self._jobs[worker.job.id] = call_id
                    self._tasks.remove(task)
                    break
        self.server._emit("subagent", handle=worker.handle, call=self._jobs.get(worker.job.id), state=state,
                          parent=parent, label=launch["label"], agent=launch["agent"], index=launch["index"],
                          model=worker.model, cost=usage.totals(worker.session_file).cost)

    def _says(self, kind: str, text: str) -> None:
        """What a subagent says: the public stream has the main agent's words."""
        from .toolkit.task_jobs import CURRENT_WORKER

        if self.server.subagents and text and (worker := CURRENT_WORKER.get()) is not None:
            self.server._emit(kind, delta=text, worker=worker.handle)

    def _on_answer(self, *, text, **_) -> None:
        self._says("text", text)

    def _on_reasoning(self, *, text="", **_) -> None:
        self._says("reasoning", text)

    def _on_call_stats(self, *, label, prompt_tokens, tokens, **_) -> None:
        """A reply of the model is over: what it had read and said is the context."""
        from .toolkit.task_jobs import CURRENT_WORKER

        worker = CURRENT_WORKER.get()
        if not label if worker is None else self.server.whole:
            # The call is charged right after this event, and the reply tells what the chat cost with it.
            asyncio.get_running_loop().call_soon(self.server._replied, prompt_tokens + tokens, worker)

    def _on_network(self, *, line, debug, fallback) -> None:
        """What `js -p` says too, like a move to the role's next model."""
        from . import messages as msgs, network_display

        if fallback and not debug:
            self.server._emit("notice", text=msgs.words_of(network_display.said_line(line)))

    def _on_notice(self, *, message, fields, **_) -> None:
        """The chat's file lost something; or a compaction of the chat, a
        subagent's aside, begins, ends or is skipped."""
        from . import messages as msgs
        from .toolkit.task_jobs import CURRENT_WORKER

        if message in msgs.SESSION_LOSSES:
            self.server._emit("loss", text=message.words(**fields))
        if message is not msgs.COMPACTION_NOTICE or CURRENT_WORKER.get() is not None:
            return
        detail = msgs.words_of(fields["detail"])
        if fields["stage"] == "skipped":
            self.server.skipped = detail
        self.server._emit("compaction", id=fields["id"], stage=fields["stage"], detail=detail)

    def _on_subagent_start(self, **launch) -> None:
        self._subagent("running", launch)

    def _on_subagent_end(self, *, outcome, **launch) -> None:
        self._subagent({"ok": "done", "cancelled": "stopped"}.get(outcome, "failed"), launch)


def _worker() -> int:
    from . import cli, loading, output, prompt_run

    loading.start()
    lines = _input_lines(os.dup(0))
    with open(os.devnull, "rb") as null:
        os.dup2(null.fileno(), 0)
        request = json.loads(next(lines))
        sys.stdin = io.TextIOWrapper(io.BytesIO(request["prompt"].encode("utf-8", "replace")), encoding="utf-8")
        # A server still running from before an update does not say.
        server = _Client(request.get("subagents", False), request.get("whole", False))

        def serve() -> None:
            server.read(lines)
            # A server that stops the turn says so with a signal. One that was
            # killed says nothing, and leaves this process to another parent.
            while os.getppid() == request["server"]:
                time.sleep(0.1)
            os.kill(os.getpid(), signal.SIGTERM)

        threading.Thread(target=serve, daemon=True).start()
        client = prompt_run.PromptClient(request["mcp_servers"], server.approve if request["approval"] else None,
                                         server.steer, server.run_turn,
                                         functools.partial(server.expand, request["typed"]))
        output.follower.set(_Follower(server))
        token = prompt_run.prompt_client.set(client)
        try:
            return cli.main()
        finally:
            prompt_run.prompt_client.reset(token)
            kill_pids(pid for pid, _ in descendants(os.getpid()))


if __name__ == "__main__":
    sys.exit(_worker())
