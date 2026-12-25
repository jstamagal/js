"""The kernel tool: Python cells that share one namespace.

Each ToolContext has a kernel of its own, a process (`kernel_process.py`)
that starts with the first cell. A thread here reads what it prints and what
it says over their socket pair, so a call only waits: a cell that outlives the
wait goes on and is come back to by its handle. When the socket closes, also
because js was killed, the kernel's guard process kills the kernel.
"""

from __future__ import annotations

import atexit
import base64
import contextlib
import contextvars
import copy
import fcntl
import functools
import importlib.util
import inspect
import json
import os
import secrets
import select
import shutil
import signal
import socket
import struct
import subprocess
import sys
import termios
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .. import events, jail, tool_result_messages
from ..capped_process import _StreamCapture, descendants, kill_pids, session_members
from . import subagents
from .core import (
    MESSAGE_WAIT_S,
    Output,
    StopScope,
    Tool,
    ToolContext,
    ToolOutput,
    ToolResult,
    as_output,
    call_scope,
    call_tool,
    current_observer,
    current_registry,
    registry_scope,
    view as _view,
)
from .descriptions import load_description, load_parameter_description
from .presentation import Presentation
from .sanitize import int_or_default, text_or_default
from .shell import shell_environment, stream_output

ACTIONS = ("run", "poll", "wait", "interrupt")
# How long a `wait` without a timeout waits.
WAIT_S = 120
# How long an interrupted cell has to end before the call that waits returns.
INTERRUPT_GRACE_S = 5.0
# How many pictures one result shows the model; the others are named.
PICTURES_MAX = 20
# How many finished cells can still be asked for.
KEEP_FINISHED_CELLS = 5
_EXTENSIONS = {"image/png": "png", "image/jpeg": "jpg", "image/gif": "gif", "image/webp": "webp"}


@functools.cache
def _has_ipython() -> bool:
    return importlib.util.find_spec("IPython") is not None


def missing() -> str:
    """The ERROR line of a js without the `kernel` extra, else ""."""
    return "" if _has_ipython() else (
        "ERROR: the kernel tool needs IPython, js's `kernel` extra, which is not installed here "
        "(`just install` installs it, except on Termux).")


# What a kernel that is gone says of its cell.
_NOTHING = {"error": "", "value": None, "names": {}}


@dataclass(eq=False)
class Cell:
    """A cell sent to the kernel, or a question of the toolbox's."""

    id: str
    code: str
    stream: _StreamCapture
    pictures: list[tuple[Path, str]] = field(default_factory=list)   # not given to the model yet
    started: float = field(default_factory=time.monotonic)
    ended: float | None = None
    delivered: int = 0        # bytes of its output the model has
    begun: bool = False       # it runs, and a SIGINT stops it
    unwanted: bool = False    # it is interrupted as soon as it begins
    left: bool = False        # a call has returned with it still running
    died: bool = False
    error: str = ""
    value: Any = None         # the answer to a question

    def age(self) -> float:
        return (self.ended or time.monotonic()) - self.started

    def first_line(self) -> str:
        return next((line.strip()[:80] for line in self.code.splitlines() if line.strip()), "(no code)")


def _shape(context: ToolContext) -> tuple:
    """What a jailed kernel is started with that a setting can change under it."""
    mapped: dict[str, str] = {}
    if jail.active() is not None:
        jail.apply_environment_map(mapped, context)
    return jail.shape(context), mapped


def _in_group(pid: int, group: int) -> bool:
    """Whether ``pid`` is in process group ``group`` and does not ignore SIGHUP."""
    try:
        ignored = Path(f"/proc/{pid}/status").read_text().partition("\nSigIgn:")[2].split()[0]
        return os.getpgid(pid) == group and not int(ignored, 16) & 1 << signal.SIGHUP - 1
    except (OSError, IndexError):
        return False


class Kernel:
    """The kernel process of one ToolContext."""

    def __init__(self, context: ToolContext, note: str) -> None:
        self.note = note                          # how the first result opens
        self.shape = _shape(context)
        self.caller = (contextvars.copy_context(), context)   # whose tools a cell calls
        self.cells: dict[str, Cell] = {}
        self.running: Cell | None = None
        self.names: dict[str, str] = {}           # what the cells defined, functions and classes with a signature
        self.told: set[str] = set()               # the names the model knows of
        self.changed = threading.Condition()      # held to begin and end a cell
        self.dead = False
        self.pid = 0
        self.count = 0
        self.calls: list[StopScope] = []          # of each js tool its cells wait for
        self._sending, self._serving = threading.Lock(), threading.Lock()
        self._begin_collecting()

        self.sock, theirs = socket.socketpair()
        _allowed, env = shell_environment(context)
        if jail.active() is None:
            env = {**os.environ, **env}   # a cell could read js's in /proc
        # `!cmd` runs in the shell tool's shell.
        env["SHELL"] = shutil.which(context.shell_program) or "/bin/sh"
        programs = (Path(__file__).with_name("kernel_process.py"), Path(__file__).with_name("toolbox_source.py"))
        with theirs:
            argv = jail.wrap([sys.executable, "-P", *map(str, programs)], context,
                             cwd=str(context.cwd), env=env, extra_ro=(*programs, Path(env["SHELL"])))
            self.process = jail.start(
                subprocess.Popen, argv, stdin=theirs, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                bufsize=0, cwd=str(context.cwd), env=env, start_new_session=True)
        self._reader = threading.Thread(target=self._read, daemon=True, name="js-kernel")
        self._reader.start()
        atexit.register(self.end)

    def _begin_collecting(self) -> None:
        """Where output and pictures go from now on: to the next cell, so what
        a thread or a server prints between two cells opens the second."""
        context = self.caller[1]
        self._files = f"{context.tool_results_dir}/kernel-{self.count + 1}-{secrets.token_hex(4)}"
        self.stream = _StreamCapture(max(context.max_tool_result_bytes, 1 << 16), Path(f"{self._files}.log"))
        self.pictures: list[tuple[Path, str]] = []

    def alive(self) -> bool:
        return not self.dead and self.process.poll() is None

    def take_note(self) -> str:
        note, self.note = self.note, ""
        return note

    def how_it_died(self) -> str:
        status = self.process.returncode
        killed_by = -status if status < 0 else status - 128   # bwrap adds 128
        with contextlib.suppress(ValueError):
            return f"killed by {signal.Signals(killed_by).name}"
        return f"exit {status}"

    # --- to the kernel -------------------------------------------------------

    def _send(self, message: dict) -> None:
        # The reader thread ends the cell of a kernel that is gone.
        with contextlib.suppress(OSError), self._sending:
            self.sock.sendall(json.dumps(message, default=str).encode() + b"\n")

    def _begin(self, cell: Cell, message: dict) -> Cell:
        with self.changed:
            self.running = cell
            if self.dead:
                self._over(_NOTHING, died=True)
        self._send(message)
        return cell

    def submit(self, code: str) -> Cell:
        self.count += 1
        cell = self.cells[str(self.count)] = Cell(str(self.count), code, self.stream, self.pictures)
        read = [old for old in self.cells.values() if old.ended is not None and old.delivered >= old.stream.total]
        for old in read[:-KEEP_FINISHED_CELLS]:
            del self.cells[old.id]
        return self._begin(cell, {"cell": code})

    def ask(self, name: str, *args: Any, timeout: float) -> Cell:
        """The question ``name``, a function of toolbox_source.py, answered; past ``timeout`` it is interrupted."""
        question = self._begin(Cell(name, f"toolbox {name}", self.stream, self.pictures), {"ask": name, "args": args})
        self.wait(question, timeout, listens=False)
        if question.ended is None:
            self.interrupt(question)
            self.wait(question, INTERRUPT_GRACE_S, listens=False)
        return question

    def interrupt(self, cell: Cell) -> None:
        """One SIGINT to the cell and the programs it runs; the js tools it waits for are stopped."""
        with self.changed:
            cell.unwanted = True
            if cell.begun and cell.ended is None:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(self._host_pid(), signal.SIGINT)
                self._stop_calls()

    def _host_pid(self) -> int:
        """The kernel's process id outside the jail, whose pid namespace gave it `pid`."""
        for pid, _group in descendants(self.process.pid):
            with contextlib.suppress(OSError):
                status = Path(f"/proc/{pid}/status").read_text()
                if int(status.partition("\nNSpid:")[2].partition("\n")[0].split()[-1]) == self.pid:
                    return pid
        raise ProcessLookupError

    def _stop_calls(self) -> None:
        for stops in list(self.calls):
            stops.stop()

    def wait(self, cell: Cell, seconds: float, *, listens: bool = True) -> bool:
        """Wait up to ``seconds`` for ``cell`` to end. A cancelled turn
        interrupts the cell. With ``listens`` a message for the turn ends the
        wait and the cell goes on; True when one did."""
        stops = self.caller[1].stops
        deadline = until = time.monotonic() + seconds

        def stop() -> None:
            nonlocal deadline, until
            self.interrupt(cell)
            with self.changed:
                deadline = until = time.monotonic() + INTERRUPT_GRACE_S
                self.changed.notify_all()

        def wake() -> None:
            nonlocal until
            with self.changed:
                until = 0.0
                self.changed.notify_all()

        with stops.stoppable(stop, None, wake if listens else None), self.changed:
            if listens and stops.message_waits():
                until = min(until, time.monotonic() + MESSAGE_WAIT_S)
            while cell.ended is None and (left := until - time.monotonic()) > 0:
                self.changed.wait(left)
        told = listens and cell.ended is None and time.monotonic() < deadline and stops.message_waits()
        cell.left = cell.ended is None
        if told:
            stops.cut.append(functools.partial(self.interrupt, cell))
        return told

    def end(self) -> None:
        """End the kernel and the process group it leads, as a terminal that
        closes would: what ignores SIGHUP (`nohup`) or left the group stays."""
        atexit.unregister(self.end)
        if self.process.poll() is None:
            with contextlib.suppress(ProcessLookupError):
                group = self._host_pid()
                os.killpg(group, signal.SIGHUP)
                kill_pids(pid for pid in session_members(group) if _in_group(pid, group))
        with contextlib.suppress(OSError):
            self.sock.shutdown(socket.SHUT_RDWR)
        self._reader.join(3)

    # --- from the kernel -----------------------------------------------------

    def _read(self) -> None:
        """Take in what the kernel prints and says until it is gone."""
        exited = os.pidfd_open(self.process.pid)
        try:
            self._listen(self.sock.fileno(), self.process.stdout.fileno(), exited)
            self._take_printed()
        finally:
            with contextlib.suppress(OSError):
                self.sock.shutdown(socket.SHUT_RDWR)
            self.process.wait()
            for opened in (self.sock, self.process.stdout):
                opened.close()
            os.close(exited)
            with self.changed:
                self.dead = True
                self._over(_NOTHING, died=True)
            self._stop_calls()

    def _listen(self, talk: int, pipe: int, exited: int) -> None:
        ready = select.poll()
        for fd in (talk, pipe, exited):
            ready.register(fd, select.POLLIN)
        line: list[bytes] = []
        while True:
            events_of = dict(ready.poll())
            if pipe in events_of:
                if chunk := os.read(pipe, 1 << 16):
                    self.stream.feed(chunk)
                else:
                    ready.unregister(pipe)
            if talk in events_of:
                try:
                    heard = self.sock.recv(1 << 20)
                except OSError:
                    return
                if not heard:
                    return
                first, *rest = heard.split(b"\n")
                line.append(first)
                for part in rest:
                    self._heard(json.loads(b"".join(line)))
                    line = [part]
            elif exited in events_of:
                return

    def _take_printed(self) -> None:
        """Read what the kernel had printed when it said what js reads now."""
        pipe = self.process.stdout.fileno()
        waiting = struct.unpack("i", fcntl.ioctl(pipe, termios.FIONREAD, b"\0" * 4))[0]
        while waiting > 0 and (chunk := os.read(pipe, waiting)):
            self.stream.feed(chunk)
            waiting -= len(chunk)

    def _heard(self, message: dict) -> None:
        if "begin" in message:
            with self.changed:
                self.pid, self.running.begun = message["begin"], True
            if self.running.unwanted:
                self.interrupt(self.running)
        elif "picture" in message:
            self._take_printed()
            self._add_picture(base64.b64decode(message["picture"]), message["mime"])
            self._send({"reply": message["call"]})
        elif "call" in message:
            threading.Thread(target=self._serve, args=(message,), daemon=True, name="js-kernel-call").start()
        else:
            self._take_printed()
            self._over(message)

    def _over(self, done: dict, *, died: bool = False) -> None:
        """The running cell ended, with the kernel when it ``died``."""
        with self.changed:
            cell, self.running, self.names = self.running, None, done["names"]
            if cell is not None:
                cell.error, cell.value, cell.died = done["error"], done["value"], died
                if cell.id in self.cells:
                    cell.stream.close()
                    self._begin_collecting()
                cell.ended = time.monotonic()
            self.changed.notify_all()

    def _add_picture(self, data: bytes, mime: str) -> None:
        """Keep a picture a cell showed, named where the output stands."""
        path = Path(f"{self._files}-{len(self.pictures) + 1}.{_EXTENSIONS.get(mime, 'bin')}")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        except OSError as exc:
            self.stream.feed(f"a picture could not be saved: {exc}\n".encode())
            return
        self.pictures.append((path, mime))
        self.stream.feed(f"IMAGE {path}\n".encode())

    # --- a cell's tool calls -------------------------------------------------

    def _serve(self, message: dict) -> None:
        stops = StopScope()
        self.calls.append(stops)
        with self._serving:
            scope, context = self.caller
            context = copy.copy(context)
            context.stops = stops   # its own: an interrupt stops no call of the turn
            try:
                reply = scope.copy().run(self._call, message, context)
            except Exception as exc:  # noqa: BLE001 - the cell gets it as a ToolError
                reply = {"error": f"ERROR running {message['tool']}: {type(exc).__name__}: {exc}"}
        self.calls.remove(stops)
        self._send({"reply": message["call"], **reply})

    def _call(self, message: dict, context: ToolContext) -> dict:
        """One `tools.NAME(...)` of a cell, held to what a call of the model's
        is held to: its arguments checked, the bans, the `on` handlers and the
        approval."""
        from .. import tool_calls  # it reads the registry, which reads this module

        registry, observer = current_registry(), current_observer()
        if registry is None:
            return {"error": "ERROR: this kernel was started by no tool call, so its cells have no js tools"}
        if not message["tool"]:
            return {"value": callable_tools(registry.tools)}
        tool = registry.resolve(message["tool"])
        if tool is None:
            return {"error": registry.unavailable_error(message["tool"])}
        if not _callable(tool):
            return {"error": f"ERROR: {tool.name} cannot be called from a cell; call it directly."}
        names = list(tool.openai_spec()["function"]["parameters"].get("properties", {}))
        arguments = message["kwargs"]
        if len(message["args"]) > len(names) or arguments.keys() & names[:len(message["args"])]:
            return {"error": f"ERROR: {tool.name} takes ({', '.join(names)}), each once"}
        arguments = {**dict(zip(names, message["args"])), **arguments}
        call_id = f"kernel-{secrets.token_hex(4)}"
        (call,), _stats = tool_calls.normalize_tool_call_batch(
            [tool_calls.PendingToolCall(call_id, tool.name, [json.dumps(arguments)])], registry, context)
        with call_scope(call_id, for_model=False), registry_scope(registry, observer):
            hooks = context.tool_call_hooks or events.EventHooks()
            if (refusal := call.validation_error) is None:
                asked = {"id": call_id, "name": tool.name, "arguments": call.arguments()}
                emission = hooks.emit("tool_call", **asked)
                refusal, rewritten = events.refusal_of(emission), events.arguments_of(emission)
                if refusal is None and rewritten is not None:
                    call = tool_calls.rewritten_call(call, rewritten, registry)
                    refusal, asked["arguments"] = call.validation_error, call.arguments()
                if refusal is None and context.tool_approval is not None:
                    refusal = context.tool_approval.refusal_from_thread(context.asked(asked))
            elif not call.refused:
                return {"error": f"ERROR: invalid arguments for {tool.name}: {refusal}"}
            arguments = call.parsed_arguments()
            if refusal is not None:
                if observer is not None:
                    observer(tool.name, arguments, refusal, 0.0, None, refused=True)
                hooks.forget(call_id)   # no tool_result comes to do it
                return {"error": refusal}
            started, failure = time.monotonic(), None
            try:
                result = as_output(call_tool(tool, arguments, context)).shown()
            except Exception as exc:  # noqa: BLE001 - a tool that raises is the cell's ToolError
                failure = f"{type(exc).__name__}: {exc}"
                result = jail.shown(f"ERROR running {tool.name}: {failure}")
            if observer is not None:
                observer(tool.name, arguments, result, time.monotonic() - started, failure)
            hooks.emit("tool_result", id=call_id, name=tool.name, result=result)
        text, files = tool_result_messages.text_and_media(result)
        pictures = [{mime: base64.b64encode(data).decode()} for data, mime in files if mime in _EXTENSIONS]
        failed = result.is_error if isinstance(result, ToolResult) else (
            text.startswith("ERROR") and not isinstance(result, Output))
        return {"error" if failed else "value": text, "pictures": pictures}


def _callable(tool: Tool) -> bool:
    """Whether a cell can call ``tool``: not one that runs in the kernel, nor
    one that runs on js's own loop."""
    return not (tool.name in ("kernel", "toolbox") or subagents.is_fan_out_handler(tool.handler)
                or inspect.iscoroutinefunction(tool.handler))


def callable_tools(tools: tuple[Tool, ...]) -> list[str]:
    """The names a cell finds in `tools`."""
    return sorted(tool.name for tool in tools if _callable(tool))


def session(context: ToolContext, *, restart: bool = False) -> tuple[Kernel | None, str]:
    """The context's kernel, or None and the ERROR line that says why there is
    none. It is started when there is none, when the last one died, when a
    setting it was started with changed, and with ``restart``."""
    if missing():
        return None, missing()
    kernel, why = context.kernel, "the namespace is empty"
    if kernel is not None:
        kernel.caller = (contextvars.copy_context(), context)
        gone = "so everything defined before is gone"
        if restart:
            pass
        elif not kernel.alive():
            why = f"the last one died ({kernel.how_it_died()}), {gone}"
        elif kernel.shape != _shape(context):
            why = f"the jail settings changed, {gone}"
        else:
            return kernel, ""
        context.kernel = None
        kernel.end()
    try:
        context.kernel = Kernel(context, f"kernel started (cwd {context.cwd}): {why}")
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"ERROR: the kernel did not start: {exc}"
    return context.kernel, ""


# --- what the model gets -----------------------------------------------------


def _footer(kernel: Kernel, cell: Cell) -> list[str]:
    """The lines that end a result: what the cell defined and all there is,
    or the handle of a cell that still runs."""
    if cell.died:
        return ["NAMESPACE (none)"]
    if cell.ended is None:
        return [f"HANDLE {cell.id} RUNNING"]
    names = kernel.names
    lines = []
    if added := sorted(names.keys() - kernel.told):
        lines.append("DEFINED " + ", ".join(names[name] or name for name in added))
    if gone := sorted(kernel.told - names.keys()):
        lines.append("GONE " + ", ".join(gone))
    kernel.told = set(names)
    return [*lines, namespace(kernel)]


def namespace(kernel: Kernel) -> str:
    """The line that names every function and class the cells defined."""
    return "NAMESPACE " + (", ".join(sorted(name for name, signature in kernel.names.items() if signature)) or "(none)")


def _report(kernel: Kernel, cell: Cell, context: ToolContext, head: list[str]) -> Any:
    """What ``cell`` printed and showed since the model last heard of it, and
    how it stands."""
    if cell.error:
        # The model reads a traceback as output; the screen marks the cell failed.
        _view(error=cell.error)
    if cell.died:
        head = [f"ERROR: the kernel died ({kernel.how_it_died()}) in cell {cell.id}. Everything defined is gone; "
                "the next call starts a new kernel.", *head]
    total = cell.stream.total
    pictures, cell.pictures[:] = list(cell.pictures), []
    tail = _footer(kernel, cell)
    if len(pictures) > PICTURES_MAX:
        tail = [f"the first {PICTURES_MAX} of {len(pictures)} pictures are shown; their IMAGE lines name them all", *tail]
    if pictures and not context.vision_enabled:
        tail = ["this model gets no pictures; the IMAGE lines name their files", *tail]
    attached = pictures[:PICTURES_MAX]
    lines = [f"IMAGE {path}" for path, _mime in attached]
    # js adds a line for each picture it attaches.
    frame = "\n".join([*head, *lines, *tail]) + " " * 64 * len(attached)
    text, whole = stream_output(cell.stream, cell.delivered, total, context, frame)
    cell.delivered = total

    def framed(printed: str) -> str:
        lost = [line for line in lines if line not in printed]
        return jail.shown("\n".join([*head, printed.rstrip("\n") or "(no output)", *lost, *tail]))

    shown = framed(text)
    if pictures and context.vision_enabled:
        blocks = [{"type": "text", "text": shown}]
        for path, mime in attached:
            with contextlib.suppress(OSError):   # the cell can delete it
                blocks.append({"type": "image", "data": base64.b64encode(path.read_bytes()).decode(), "mimeType": mime})
        return ToolOutput(ToolResult(blocks), framed(whole or text))
    given = shown if cell.died else Output(shown)
    return given if whole is None else ToolOutput(given, framed(whole))


def kernel(
    code: str = "",
    action: str = "run",
    handle: str = "",
    timeout: int | None = None,
    restart: bool = False,
    context: ToolContext | None = None,
) -> Any:
    assert context is not None
    code, action = text_or_default(code), (text_or_default(action, "run") or "run").strip().lower()
    if action not in ACTIONS:
        return f"ERROR: unknown action {action!r}; expected {', '.join(ACTIONS)}"
    live, problem = session(context, restart=restart)
    if live is None:
        return problem
    head = [note] if (note := live.take_note()) else []

    if action == "run" and live.running is None:
        if not code.strip():
            return "\n".join([*head, namespace(live)])
        cell = live.submit(code)
        seconds = int_or_default(timeout, int(context.kernel_wait_seconds), minimum=1)
    elif action == "run":
        busy = live.running
        return (f"ERROR: cell {busy.id} is still running ({busy.first_line()}): poll it, wait for it or interrupt it "
                f"first\nHANDLE {busy.id} RUNNING")
    else:
        # The cell named, else the one that runs, else the last.
        name = text_or_default(handle).strip() or (live.running.id if live.running else str(live.count))
        cell = live.cells.get(name)
        if cell is None:
            return "\n".join([*head, f"ERROR: no cell {name} to {action}"])
        seconds = 0 if action == "poll" else int_or_default(timeout, WAIT_S, minimum=1)
        if action == "interrupt":
            live.interrupt(cell)
            seconds = INTERRUPT_GRACE_S
    begun = time.monotonic()
    told = live.wait(cell, seconds) if seconds else False
    if action == "wait" and cell.ended is None and not told and time.monotonic() - begun >= seconds:
        live.interrupt(cell)
        live.wait(cell, INTERRUPT_GRACE_S, listens=False)
        head.append(f"INTERRUPTED after {seconds}s: the wait ran out, and everything defined is still there")
    if cell.ended is None or action != "run":
        head.append(f"cell {cell.id} {'is still running' if cell.ended is None else 'ended'} after {cell.age():.1f}s"
                    + (": it does not stop, restart=true ends it" if action in ("wait", "interrupt") and cell.ended is None and not told else ""))
    if told:
        head.append(context.stops.message_came)
    return _report(live, cell, context, head)


def tools() -> tuple[Tool, ...]:
    return (
        Tool(
            "kernel",
            load_description("kernel"),
            kernel,
            {
                "code": {"type": "string", "description": load_parameter_description("kernel", "code")},
                "action": {"type": "string", "enum": list(ACTIONS), "default": "run"},
                "handle": {"type": "string", "description": load_parameter_description("kernel", "handle")},
                "timeout": {"type": "integer", "description": load_parameter_description("kernel", "timeout")},
                "restart": {"type": "boolean", "default": False,
                            "description": load_parameter_description("kernel", "restart")},
            },
            presentation=Presentation(key=("code",), body="code", lexer="python", counts="cell"),
        ),
    )
