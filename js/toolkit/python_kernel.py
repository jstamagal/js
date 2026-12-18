"""A persistent IPython kernel as a tool, and nothing else.

This is the other side of js from the curated tool surface. An agent given one
stateful Python REPL plus a shell can build whatever else it needs mid-session:
define `parse_log` in turn 3, call it in turn 20. Two properties make that work
rather than being `exec` with extra steps.

STATE SURVIVES. One kernel per ToolContext, held for the life of the session.
A cell that hangs is interrupted with SIGINT — exactly what Ctrl-C does in a
notebook — never restarted. A runaway loop must not cost the agent the tools it
spent the session building.

A CALL NEVER INHERITS THE KERNEL'S STATE. The kernel is an external process
talked to over a socket, like an MCP server: a cell is submitted with a bounded
wait and a cell still running when that wait elapses comes back as a handle to
poll. A turn cancelled mid-cell interrupts the cell before the worker running
the tool is abandoned, so the next call never queues behind a cell nobody is
watching anymore.

THE AGENT CAN STILL SEE WHAT IT BUILT. After compaction the transcript that
defined `parse_log` may be gone while the kernel still holds the function. So
every result carries a NAMESPACE line listing the functions and classes the
session defined, re-derived from the kernel on every call. Never a remembered
record — the kernel is the ground truth and the listing is regenerated from it.

This module has no opinion about tool persistence. It does not save, load, or
version anything, and it does not import `toolbox`. The learning layer sits on
top in `toolbox.py` and depends on this; the dependency never points back.
"""

from __future__ import annotations

import atexit
import base64
import json
import math
import os
import queue
import re
import shutil
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .. import (
    board,
    jail,
    messages as msgs,
    output,
    paranoid,
    paths,
    setting_choices,
    settings as _settings,
)
from ..text_bytes import byte_prefix, byte_size, byte_suffix
from . import python_kernel_bridge
from .core import Tool, ToolContext, ToolOutput, current_observer, current_registry
from .descriptions import load_description
from .presentation import Presentation
from .results import spill_oversized_result, truncate
from .sanitize import text_or_default

_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")

MISSING_DEPS = (
    "ERROR: the kernel tool cannot run: the {missing} package{plural} {verb} not installed in js's environment; `just sync` in the js checkout installs the `kernel` extra. Every other tool works."
)

# Names IPython and js put in the user namespace themselves (`tools` is the js
# tool bridge). Reporting these as things the agent built would bury the two
# functions it actually wrote under a dozen REPL artifacts.
_IPYTHON_NOISE = frozenset({
    "In", "Out", "get_ipython", "exit", "quit", "open", "tools",
})

# Probes run with store_history=False so they never land in `In` and never
# become part of what the agent sees. Each one deletes its own helper.
_NAMESPACE_PROBE = """
def __js_probe():
    import inspect, json
    noise = %(noise)r
    callables = {}
    names = []
    for name, value in list(globals().items()):
        if name.startswith('_') or name in noise:
            continue
        names.append(name)
        if not (inspect.isfunction(value) or inspect.isclass(value)):
            continue
        if getattr(value, '__module__', None) not in (None, '__main__'):
            continue
        try:
            callables[name] = name + str(inspect.signature(value))
        except (ValueError, TypeError):
            callables[name] = name + '(...)'
    return json.dumps({'callables': callables, 'names': sorted(names)}, sort_keys=True)
print('__JS_NS__' + __js_probe())
del __js_probe
"""

VERBOSITY_LEVELS = setting_choices.KERNEL_VERBOSITIES
# One read of the iopub queue, in seconds. Short enough that a poll that finds
# nothing feels immediate, long enough not to spin the CPU.
POLL_SLICE = 0.25
# How long a drain of the shell socket waits for one more reply. A cell's
# reply is sent before the kernel reports idle, so it is normally queued by
# the time the cell is finished; one that arrives later is drained by the
# next call instead of held up for.
DRAIN_SLICE = 0.02
# After SIGINT, how long to keep reading for the KeyboardInterrupt. A CPU-bound
# C extension only checks signals between chunks, so the first polls after the
# signal routinely return nothing.
INTERRUPT_GRACE = 10.0
# How long a signalled cell may keep running before it is signalled again. The
# kernel can record a SIGINT without acting on it: Python runs signal handlers
# on the main thread only when that thread next checks for them, and a cell
# blocked in a system call such as time.sleep makes no such check until the call
# returns. A further signal interrupts the call, and the recorded one is handled.
RESIGNAL_INTERVAL = 1.0

KERNEL_ACTIONS = ("run", "poll", "interrupt", "wait")

# Handles for finished cells are kept only so the agent can still poll output it
# has not read. A session that submits hundreds of cells should not accumulate
# hundreds of message lists, so the table holds the most recent few.
KEEP_FINISHED_HANDLES = 5

# Kernels are subprocesses. Nothing in the tool protocol runs when js exits, so
# without this every session that touched the kernel would leave a live Python
# process behind holding its zmq ports. terminal.py keeps its PTY children the
# same way.
_LIVE_SESSIONS: set[Any] = set()


@atexit.register
def _shutdown_live_kernels() -> None:
    for session in list(_LIVE_SESSIONS):
        session.shutdown()


def resolve_verbosity(context: Any, override: str = "") -> str:
    """Per-call parameter beats the setting beats its stock value.

    `KERNEL_VERBOSITY` sets the level for the session, read as it is drawn
    (`settings.display_value`), so a `/set` reaches every running agent's
    next render; the per-call parameter changes it for one cell, so a noisy
    cell can be quieted or one cell made verbose without changing the setting.
    """
    chosen = str(override or "").strip().lower()
    if chosen in VERBOSITY_LEVELS:
        return chosen
    agent_settings = getattr(getattr(context, "config", None), "settings", None)
    configured = str(_settings.display_value(agent_settings if isinstance(agent_settings, dict) else None,
                                             "KERNEL_VERBOSITY") or "").strip().lower()
    if configured in VERBOSITY_LEVELS:
        return configured
    return _settings.default_value("KERNEL_VERBOSITY")


# Each render_* takes ``level``, the call's own verbosity ("" for none), and
# resolves it (`resolve_verbosity`) as it emits.


def render_execution(context: Any, *, level: str = "", **fields: Any) -> None:
    """Emit the execution's fields for the sink to render."""
    output.emit(output.event("kernel_execution", context=context, level=resolve_verbosity(context, level),
                             **fields))


def render_event(context: Any, level: str, message: str, *, style: str = "COLOR_ACCENT",
                 verbose_only: bool = False) -> None:
    """Emit a lifecycle or activity note as text."""
    output.emit(output.event("kernel_note", context=context, kind="event", level=resolve_verbosity(context, level),
                             content=message, style=style, verbose_only=verbose_only))


def render_entry(context: Any, level: str, runs: list, *, style: str = "COLOR_ACCENT",
                 verbose_only: bool = False) -> None:
    """Emit a catalogue entry's colour runs."""
    output.emit(output.event("kernel_note", context=context, kind="entry", level=resolve_verbosity(context, level),
                             content=runs, style=style, verbose_only=verbose_only))


def render_note(context: Any, level: str, lines: list, *, style: str = "COLOR_ACCENT",
                verbose_only: bool = False) -> None:
    """Emit a note's lines of colour runs."""
    output.emit(output.event("kernel_note", context=context, kind="note", level=resolve_verbosity(context, level),
                             content=lines, style=style, verbose_only=verbose_only))


# --------------------------------------------------------------------------
# Kernel session
# --------------------------------------------------------------------------


@dataclass
class CellHandle:
    """One submitted cell and the iopub messages the kernel produced for it.

    A handle outlives the call that made it. Output keeps arriving into
    `messages` while the agent is off doing something else, and a poll delivers
    whatever arrived since the last one.
    """

    id: str
    msg_id: str
    code: str
    started: float
    messages: list[dict] = field(default_factory=list)
    delivered: int = 0
    finished: bool = False
    died: bool = False
    timed_out: bool = False
    elapsed: float = 0.0
    # `running` turns true on the cell's execute_input, which the kernel publishes
    # after it has armed its SIGINT handler. A SIGINT sent before that is ignored
    # by the kernel, so `resignal` asks record() to send it again at that point.
    running: bool = False
    resignal: bool = False
    # When the last SIGINT for this cell was sent (time.monotonic), 0.0 if never.
    signalled_at: float = 0.0
    signal_lock: threading.Lock = field(default_factory=threading.Lock, repr=False,
                                        compare=False)

    def first_line(self) -> str:
        for line in self.code.strip().splitlines():
            if line.strip():
                return line.strip()[:80]
        return "(no code)"

    def age(self) -> float:
        return self.elapsed if self.finished else time.monotonic() - self.started


def _jailed_environment(session: KernelSession) -> dict[str, str] | None:
    """Under a jail, the environment ``session``'s kernel starts with: all of
    js's with `JAIL_ENV` on top with PARANOID_MODE off, else only the names
    `SHELL_ENV_KEEP` lists. Without a jail, None: the kernel gets js's own."""
    if jail.active() is None:
        return None
    env = paranoid.tool_environment(session, session.env_allow)
    jail.apply_environment_map(env, session)
    env.update(session.board_env)
    # Done here, not left to `jail.wrap`: this is the environment a later
    # call compares, so it must be the one the kernel starts with.
    jail.drop_hidden_preloads(env, session)
    return env


@dataclass(eq=False)   # identity hash: sessions live in the _LIVE_SESSIONS set
class KernelSession:
    """One long-lived IPython kernel plus the artifacts dir for its rich output."""

    cwd: Path
    artifacts: Path
    manager: Any = None
    client: Any = None
    executions: int = 0
    artifact_seq: int = 0
    sequence: int = 0
    handles: dict[str, CellHandle] = field(default_factory=dict)
    current: str = ""      # the handle the kernel is executing, "" when idle
    last: str = ""         # the most recent handle, for poll/interrupt/wait
    namespace: dict[str, str] = field(default_factory=dict)
    visible_names: set[str] = field(default_factory=set)
    log_handle: Any = None
    socket_dir: Path | None = None
    # Serves the `tools.<name>(...)` calls cells make; its socket is in socket_dir.
    bridge: python_kernel_bridge.ToolBridge | None = None
    # Under `js -C` the kernel runs in the jail with these binds and the
    # environment PARANOID_MODE and SHELL_ENV_KEEP give it; taken from the
    # ToolContext that started it.
    jail_bind: tuple[str, ...] = ()
    jail_hide: tuple[str, ...] | None = None
    jail_env: tuple[tuple[str, str], ...] = ()
    jail_root: str = "full"   # the root view (`jail.root_view`) of the context that started it
    env_allow: tuple[str, ...] = ()
    paranoid_mode: str = "off"
    # A subagent's: what has its commits, pushes and file changes posted to its board.
    board_env: dict[str, str] = field(default_factory=dict, repr=False)
    launch_env: dict[str, str] | None = field(default=None, init=False, repr=False)
    # Why this kernel replaced an earlier one in the same context: "died",
    # "jail" (the jail settings changed), or "" for the first kernel.
    replaced: str = ""

    @property
    def log_path(self) -> Path:
        return self.artifacts / "kernel.log"

    def start(self) -> None:
        from jupyter_client.manager import KernelManager

        self.artifacts.mkdir(parents=True, exist_ok=True)
        # The kernel process writes its own chatter to stderr. Inherited, that
        # lands on the operator's terminal ahead of the render and buries it.
        # It goes to a file instead: still there when a kernel fails to boot,
        # never on screen.
        self.log_handle = self.log_path.open("ab")
        # The kernel's sockets are unix sockets in a directory private to this
        # session. TCP ports are picked by binding port 0 and closing it before
        # the kernel binds again, so two processes starting kernels at once can
        # be handed the same port and one kernel dies with "Address already in
        # use". A unix socket path is never shared. The directory sits in the
        # temp dir rather than the artifacts dir because a socket path is
        # limited to about 100 bytes.
        self.socket_dir = Path(tempfile.mkdtemp(prefix="js-kernel-"))
        self.bridge = python_kernel_bridge.ToolBridge(self.socket_dir / "tools.sock")
        self.manager = KernelManager(
            kernel_name="python3",
            transport="ipc",
            connection_file=str(self.socket_dir / "kernel.json"),
        )
        launch: dict[str, Any] = {}
        self.launch_env = _jailed_environment(self)
        if self.launch_env is not None:
            self._jail_kernel_command(self.launch_env)
            launch["env"] = self.launch_env
        elif self.board_env:
            launch["env"] = {**os.environ, **self.board_env}
        self.manager.start_kernel(cwd=str(self.cwd), stdout=self.log_handle,
                                  stderr=self.log_handle, **launch)
        self.client = self.manager.blocking_client()
        self.client.start_channels()
        self.client.wait_for_ready(timeout=60)
        _LIVE_SESSIONS.add(self)
        self.install_tools()

    def install_tools(self) -> None:
        """Bind `tools` in the kernel's namespace, pointed at this session's bridge.
        A failure goes to the kernel log; the kernel runs on without `tools`."""
        if self.bridge is None:
            return
        cell = python_kernel_bridge.install_cell(self.bridge.socket_path, self.bridge.token)
        result = run_cell(self, cell, timeout=60, store_history=False)
        problem = result.error or ("timed out" if result.timed_out else "")
        if problem and self.log_handle is not None:
            self.log_handle.write(f"js: could not bind `tools` in the kernel: {problem}\n".encode())
            self.log_handle.flush()

    def _jail_kernel_command(self, env: dict[str, str]) -> None:
        """Make the manager launch (and relaunch) the kernel in the jail."""
        runtime = (Path(sys.executable), Path(sys.prefix), Path(sys.base_prefix))
        socket_dir = self.socket_dir
        format_command = self.manager.format_kernel_cmd

        def jailed_command(extra_arguments: list[str] | None = None) -> list[str]:
            return jail.wrap(format_command(extra_arguments), self, cwd=self.cwd, env=env,
                             extra_ro=runtime, extra_rw=(socket_dir,), ignore_sigint=True, map_env=False)

        self.manager.format_kernel_cmd = jailed_command

    def alive(self) -> bool:
        return self.manager is not None and self.manager.is_alive()

    def shutdown(self) -> None:
        try:
            if self.client is not None:
                self.client.stop_channels()
            if self.manager is not None:
                self.manager.shutdown_kernel(now=True)
        except Exception:  # noqa: BLE001 - teardown must never raise into a tool result
            pass
        if self.bridge is not None:
            self.bridge.close()
            self.bridge = None
        if self.log_handle is not None:
            try:
                self.log_handle.close()
            except OSError:
                pass
            self.log_handle = None
        if self.socket_dir is not None:
            shutil.rmtree(self.socket_dir, ignore_errors=True)
            self.socket_dir = None
        self.manager = None
        self.client = None
        _LIVE_SESSIONS.discard(self)

    def restart(self) -> None:
        if self.manager is None:
            self.start()
            return
        self.manager.restart_kernel(now=True)
        if self.client is not None:
            self.client.stop_channels()
        self.client = self.manager.blocking_client()
        self.client.start_channels()
        self.client.wait_for_ready(timeout=60)
        self.namespace = {}
        self.visible_names = set()
        self.handles = {}
        self.current = ""
        self.last = ""
        # IPython's own `In[n]` counter restarts too. Letting ours run on would
        # print "kernel cell 9" beside a traceback that says "Cell In[1]".
        self.executions = 0
        if self.bridge is not None:
            self.bridge.revive()
        self.install_tools()

    def submit(self, code: str, *, store_history: bool = True, label: str = "") -> CellHandle:
        """Send one cell and return its handle. Does not wait for the cell."""
        msg_id = self.client.execute(code, store_history=store_history, allow_stdin=False)
        self.sequence += 1
        handle = CellHandle(id=label or f"p{self.sequence}", msg_id=msg_id, code=code,
                            started=time.monotonic())
        self.handles[handle.id] = handle
        self.current = handle.id
        self.last = handle.id
        return handle

    def record(self, msg: dict) -> None:
        """File one iopub message under the cell that produced it."""
        msg_id = (msg.get("parent_header") or {}).get("msg_id")
        for handle in self.handles.values():
            if handle.msg_id != msg_id:
                continue
            if handle.finished:
                return
            handle.messages.append(msg)
            if msg["header"]["msg_type"] == "execute_input":
                with handle.signal_lock:
                    handle.running = True
                    resend, handle.resignal = handle.resignal, False
                    if resend:
                        handle.signalled_at = time.monotonic()
                if resend:
                    self.interrupt()
            if (msg["header"]["msg_type"] == "status"
                    and msg["content"].get("execution_state") == "idle"):
                handle.finished = True
                handle.elapsed = time.monotonic() - handle.started
                if self.current == handle.id:
                    self.current = ""
            return

    def interrupt(self) -> None:
        """SIGINT the executing cell. Signals the process, so any thread may call it."""
        if self.manager is not None:
            self.manager.interrupt_kernel()

    def forget(self, handle: CellHandle) -> None:
        """Drop a handle whose whole result was already delivered."""
        self.handles.pop(handle.id, None)
        if self.current == handle.id:
            self.current = ""

    def prune(self) -> None:
        """Keep the handle table proportional to the live session, not its history."""
        finished = sorted((h for h in self.handles.values()
                           if h.finished and h.delivered >= len(h.messages)),
                          key=lambda h: h.started)
        for handle in finished[:-KEEP_FINISHED_HANDLES]:
            self.forget(handle)


def missing_dependencies() -> str:
    """'' when the kernel can run, else the ERROR string naming what is absent."""
    import importlib.util

    missing = [name for name in ("jupyter_client", "ipykernel")
               if importlib.util.find_spec(name) is None]
    if not missing:
        return ""
    return MISSING_DEPS.format(
        missing=" and ".join(missing),
        plural="" if len(missing) == 1 else "s",
        verb="is" if len(missing) == 1 else "are",
    )


def get_session(context: Any) -> tuple[KernelSession | None, str, bool]:
    """(session, error, started_now). Never raises; a failure comes back as text."""
    problem = missing_dependencies()
    if problem:
        return None, problem, False
    session = getattr(context, "kernel_session", None)
    if session is not None and session.alive() and jail.shape(session) == jail.shape(context):
        if session.launch_env == _jailed_environment(session):
            _attach_tools(session, context)
            return session, "", False
    replaced = ""
    if session is not None:
        replaced = "died" if not session.alive() else "jail"
        # Release the old kernel's bridge, sockets and log before starting
        # a kernel with the current jail and environment.
        session.shutdown()
        context.kernel_session = None
    artifacts = paths.kernel_dir(getattr(context, "chat_dir", None)) / f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:8]}"
    session = KernelSession(cwd=Path(context.cwd), artifacts=artifacts,
                            jail_bind=tuple(getattr(context, "jail_bind", ()) or ()),
                            jail_hide=getattr(context, "jail_hide", None),
                            jail_env=tuple(getattr(context, "jail_env", ()) or ()),
                            jail_root=jail.root_view(context),
                            env_allow=tuple(getattr(context, "shell_env_allow", ()) or ()),
                            paranoid_mode=paranoid.read(getattr(context, "paranoid_mode", None)),
                            board_env=board.tool_env(getattr(context, "seat", None)),
                            replaced=replaced)
    try:
        session.start()
    except Exception as exc:  # noqa: BLE001 - a dead start is a tool result, not a crash
        session.shutdown()
        return None, f"ERROR: could not start the IPython kernel: {type(exc).__name__}: {exc}", False
    context.kernel_session = session
    _attach_tools(session, context)
    return session, "", True


def started_note(session: KernelSession) -> str:
    """The line a call that started a kernel opens its result with."""
    if session.replaced == "died":
        return (f"kernel started (cwd {session.cwd}): the previous kernel died, so everything "
                "defined before is gone and no earlier cell handle exists")
    if session.replaced == "jail":
        return (f"kernel started (cwd {session.cwd}): the jail settings changed, so the previous "
                "kernel was replaced and everything defined before is gone")
    return f"kernel started (cwd {session.cwd}); the namespace is empty"


def _attach_tools(session: KernelSession, context: Any) -> None:
    """Point the session's tool bridge at the registry and context of the
    running call, so cells call tools as the agent running them."""
    bridge = getattr(session, "bridge", None)
    if bridge is not None:
        bridge.revive()
        bridge.attach(current_registry(), context, current_observer())


# --------------------------------------------------------------------------
# Message plumbing
# --------------------------------------------------------------------------


def _drain_shell(session: KernelSession, deadline: float) -> None:
    """Read the shell replies nothing else is waiting for.

    Executing a cell leaves a shell reply queued behind the iopub messages. Left
    there, it is the next call's problem; draining it keeps the sockets empty.
    """
    while time.monotonic() < deadline:
        try:
            session.client.get_shell_msg(timeout=min(DRAIN_SLICE, deadline - time.monotonic()))
        except queue.Empty:
            return


def collect_until(session: KernelSession, handle: CellHandle, deadline: float) -> None:
    """Read iopub into `handle` until the cell finishes, the kernel dies, or the deadline.

    One quiet slice is not the end of a cell: a CPU-bound C extension only
    checks signals periodically, so a poll that comes back empty keeps polling
    to the deadline instead of treating silence as an answer.
    """
    while not handle.finished:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        resignal_if_still_running(session, handle)
        try:
            msg = session.client.get_iopub_msg(timeout=min(POLL_SLICE, max(0.01, remaining)))
        except queue.Empty:
            if not session.alive():
                handle.died = True
                return
            continue
        session.record(msg)


def pump(session: KernelSession, deadline: float) -> None:
    """File every iopub message that arrives before the deadline, for whoever it belongs to."""
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        try:
            msg = session.client.get_iopub_msg(timeout=min(POLL_SLICE, max(0.01, remaining)))
        except queue.Empty:
            if not session.alive():
                return
            continue
        session.record(msg)


def interrupt_and_collect(session: KernelSession, handle: CellHandle) -> None:
    """SIGINT the cell, then keep reading until it reports idle."""
    signal_cell(session, handle)
    collect_until(session, handle, time.monotonic() + INTERRUPT_GRACE)


def signal_cell(session: Any, handle: CellHandle) -> None:
    """SIGINT `handle`'s cell now, and again when it starts if it has not yet.

    A cell is "current" from the moment it is sent, but the kernel ignores
    SIGINT until it begins executing that cell; record() sends the second
    signal when the cell's execute_input arrives.
    """
    with handle.signal_lock:
        if not handle.running:
            handle.resignal = True
        handle.signalled_at = time.monotonic()
    session.interrupt()


def resignal_if_still_running(session: Any, handle: CellHandle) -> None:
    """SIGINT a signalled cell again once RESIGNAL_INTERVAL has passed without it stopping."""
    with handle.signal_lock:
        due = (handle.signalled_at > 0 and handle.running and not handle.finished
               and time.monotonic() - handle.signalled_at >= RESIGNAL_INTERVAL)
        if due:
            handle.signalled_at = time.monotonic()
    if due:
        session.interrupt()


def busy_handle(session: KernelSession) -> CellHandle | None:
    """The cell the kernel is still executing, if any."""
    current = getattr(session, "current", "")
    handle = getattr(session, "handles", {}).get(current) if current else None
    return handle if handle is not None and not handle.finished else None


def pick_handle(session: KernelSession, target: str) -> CellHandle | None:
    """The handle a poll/interrupt/wait names, defaulting to the live one."""
    handles = getattr(session, "handles", {})
    if target:
        return handles.get(target)
    live = busy_handle(session)
    if live is not None:
        return live
    last = getattr(session, "last", "")
    return handles.get(last) if last else None


def interrupt_inflight(context: Any) -> bool:
    """SIGINT a cell whose turn was cancelled out from under the tool.

    The runtime cannot cancel the worker thread running a tool, so a `kernel`
    call abandoned by a cancelled turn would leave its cell executing behind the
    next call. The runtime calls this before it drains that worker; the signal
    makes the cell stop so the kernel is idle for what comes next.
    """
    session = getattr(context, "kernel_session", None)
    if session is None or not session.alive():
        return False
    handle = busy_handle(session)
    if handle is None:
        return False
    signal_cell(session, handle)
    return True


@dataclass
class CellOutput:
    stdout: str = ""
    stderr: str = ""
    display: str = ""
    error: str = ""
    marker: str = ""
    images: list[Path] = field(default_factory=list)
    timed_out: bool = False
    died: bool = False
    elapsed: float = 0.0

    def text(self) -> str:
        parts = [self.stdout, self.stderr, self.display, self.error]
        return "".join(part for part in parts if part)


def _save_image(session: KernelSession, mime: str, payload: str) -> Path | None:
    ext = {"image/png": ".png", "image/jpeg": ".jpg",
           "image/gif": ".gif", "image/webp": ".webp"}.get(mime)
    if ext is None:
        return None
    session.artifact_seq += 1
    target = session.artifacts / f"cell{session.executions:04d}-{session.artifact_seq:02d}{ext}"
    try:
        session.artifacts.mkdir(parents=True, exist_ok=True)
        target.write_bytes(base64.b64decode(payload))
    except (OSError, ValueError):
        return None
    return target


def _render_messages(session: KernelSession, messages: list[dict], marker: str) -> CellOutput:
    """Split kernel output by stream, pull out any probe marker, save images."""
    result = CellOutput()
    for msg in messages:
        kind = msg["header"]["msg_type"]
        content = msg["content"]
        if kind == "stream":
            text = content.get("text", "")
            if marker:
                at = text.find(marker)
                if at != -1:
                    end = text.find("\n", at)
                    result.marker = text[at + len(marker):end if end != -1 else None]
                    text = text[:at] + (text[end + 1:] if end != -1 else "")
            if not text:
                continue
            if content.get("name") == "stderr":
                result.stderr += text
            else:
                result.stdout += text
        elif kind in ("execute_result", "display_data"):
            data = content.get("data", {})
            for mime in ("image/png", "image/jpeg", "image/gif", "image/webp"):
                if mime not in data:
                    continue
                saved = _save_image(session, mime, data[mime])
                if saved is not None:
                    result.images.append(saved)
                    result.display += f"[{mime} saved to {saved}]\n"
                break
            else:
                plain = data.get("text/plain")
                if plain:
                    result.display += plain if plain.endswith("\n") else plain + "\n"
        elif kind == "error":
            trace = "\n".join(_ANSI.sub("", line) for line in content.get("traceback", []))
            result.error += (trace or
                             f"{content.get('ename', 'Error')}: {content.get('evalue', '')}") + "\n"
    return result


def run_cell(session: KernelSession, code: str, timeout: int, *,
             store_history: bool = True, marker: str = "") -> CellOutput:
    """Submit a cell and block for the whole answer: the internal probe path.

    Model-facing calls go through `submit_cell`, which hands back a handle when
    the wait elapses. This one is for the round trips the tool makes on its own
    account — the namespace probe, the toolbox probes — where there is nothing
    for the agent to poll and half an answer is no answer. On timeout the cell
    is interrupted, never restarted.
    """
    started = time.monotonic()
    last = session.last
    handle = session.submit(code, store_history=store_history)
    session.last = last
    collect_until(session, handle, started + timeout)
    if not handle.finished and not handle.died:
        handle.timed_out = True
        interrupt_and_collect(session, handle)
    result = _render_messages(session, handle.messages, marker)
    handle.delivered = len(handle.messages)
    if handle.finished or handle.died:
        session.forget(handle)
    if not handle.died:
        _drain_shell(session, time.monotonic() + 1)
    result.timed_out = handle.timed_out
    result.died = handle.died
    result.elapsed = time.monotonic() - started
    return result


def submit_cell(session: KernelSession, code: str, wait: float, *,
                label: str = "") -> tuple[CellHandle, CellOutput]:
    """Submit a model-facing cell and collect for `wait` seconds.

    Returns the handle and the output produced so far. The cell keeps running
    when the wait elapses; the handle is how the agent follows it.
    """
    handle = session.submit(code, label=label)
    session.prune()
    collect_until(session, handle, time.monotonic() + wait)
    output = _render_messages(session, handle.messages, "")
    handle.delivered = len(handle.messages)
    if handle.finished:
        _drain_shell(session, time.monotonic() + 1)
    return handle, output


def poll_cell(session: KernelSession, handle: CellHandle) -> CellOutput:
    """Collect whatever arrived since the last read of `handle`."""
    pump(session, time.monotonic() + POLL_SLICE)
    output = _render_messages(session, handle.messages[handle.delivered:], "")
    handle.delivered = len(handle.messages)
    if handle.finished:
        _drain_shell(session, time.monotonic() + 1)
    return output


def wait_cell(session: KernelSession, handle: CellHandle, timeout: float) -> CellOutput:
    """Block up to `timeout` for a submitted cell, interrupting it if the wait expires."""
    collect_until(session, handle, time.monotonic() + timeout)
    if not handle.finished and not handle.died:
        handle.timed_out = True
        interrupt_and_collect(session, handle)
    return poll_cell(session, handle)


def refresh_namespace(session: KernelSession) -> tuple[list[str], list[str]]:
    """Re-derive the live namespace FROM THE KERNEL. Returns (added, removed).

    The listing is never accumulated across calls. Whatever the kernel says now
    is the whole truth: a name the agent deleted stops being advertised, and a
    name it defined appears without anything having to record the definition.
    `session.namespace` holds the callables and their signatures; `added` and
    `removed` cover every visible name, so an import or a plain value is
    reported as defined even though it is not callable. While a cell runs,
    the last completed listing stays intact.
    """
    if busy_handle(session) is not None:
        return [], []
    probe = _NAMESPACE_PROBE % {"noise": set(_IPYTHON_NOISE)}
    result = run_cell(session, probe, timeout=20, store_history=False, marker="__JS_NS__")
    if result.timed_out or result.died or not result.marker:
        return [], []
    try:
        payload = json.loads(result.marker)
    except json.JSONDecodeError:
        return [], []
    if not isinstance(payload, dict):
        return [], []
    callables = payload.get("callables")
    names = payload.get("names")
    if not isinstance(callables, dict) or not isinstance(names, list):
        return [], []
    visible = set(names)
    added = sorted(visible - session.visible_names)
    removed = sorted(session.visible_names - visible)
    session.namespace = callables
    session.visible_names = visible
    return added, removed


def cap_for_model(text: str, context: Any) -> str | ToolOutput:
    """``text`` within TOOL_RESULT_MAX (`results.truncate`); cut, it comes
    back as a `ToolOutput` whose ``whole`` the operator sees."""
    model = truncate(text, context)
    return text if model == text else ToolOutput(model, text)


# --------------------------------------------------------------------------
# The tool
# --------------------------------------------------------------------------


def _positive_seconds(raw: Any, default: float) -> float:
    """`raw` as a positive, finite number of seconds, or `default`."""
    if raw is None or isinstance(raw, bool):
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    return value if math.isfinite(value) and value > 0 else default


def wait_seconds(context: Any) -> float:
    """How long a submitted cell is waited for before the call returns a handle."""
    return _positive_seconds(getattr(context, "kernel_wait_seconds", None),
                             float(_settings.default_value("PYTHON_KERNEL_WAIT")))


def _body(output: CellOutput) -> str:
    """What the cell printed and displayed: the part of a result a cap may cut."""
    text = output.stdout + output.stderr + output.display
    if text.strip():
        return text.rstrip("\n")
    return "" if output.error else "(no output)"


def _tail(output: CellOutput) -> list[str]:
    """The traceback and the IMAGE lines: kept whole when the output is cut."""
    lines = [output.error.rstrip("\n")] if output.error.strip() else []
    lines.extend(f"IMAGE {image}" for image in output.images)
    return lines


def compose(context: Any, head: list[str], output: CellOutput,
            footer: list[str]) -> str | ToolOutput:
    """A cell's result within TOOL_RESULT_MAX. Over the cap, the middle of the
    printed output is cut, so the traceback, IMAGE lines and the HANDLE or
    NAMESPACE footer still arrive."""
    body, tail = _body(output), _tail(output)
    whole = "\n".join(part for part in [*head, body, *tail, *footer] if part)
    budget = int(_settings.knob_attr(context, "max_tool_result_bytes", "TOOL_RESULT_MAX") or 0)
    inline = int(getattr(context, "max_tool_result_inline_bytes", 0) or 0)
    size = byte_size(whole)
    if 0 < inline < size:
        # Leave room for the spill notice under both the inline and hard caps.
        reserve = max(0, inline - budget) if budget > 0 else 0
        model = spill_oversized_result(
            whole, inline, registry=current_registry() or getattr(context, "tool_registry", None),
            spill_dir=getattr(context, "tool_results_dir", None),
            preview=lambda room: _preview(head, body, tail, footer, max(0, room - reserve)),
        )
        if model is not whole:
            return ToolOutput(model, whole)
    if 0 < budget < size:
        return ToolOutput(_preview(head, body, tail, footer, budget), whole)
    return whole


def _preview(head: list[str], body: str, tail: list[str], footer: list[str], budget: int) -> str:
    fixed = "\n".join(part for part in [*head, *tail, *footer] if part)
    room = budget - byte_size(fixed)
    # When even the metadata exceeds the cap, keep its end, including the
    # traceback's exception, IMAGE lines and closing handle or namespace.
    if room < 0:
        return byte_suffix(fixed, budget)
    body_bytes = byte_size(body)
    marker = "[{} bytes of output not shown]"
    space = room - byte_size(marker.format(body_bytes)) - bool(fixed)
    if space < 0:
        return fixed
    first = byte_prefix(body, max(0, space - 2) // 2)
    last = byte_suffix(body, max(0, space - 2) // 2)
    left_out = body_bytes - byte_size(first) - byte_size(last)
    return "\n".join(part for part in [*head, first, marker.format(left_out), last, *tail, *footer] if part)


def _namespace_footer(session: KernelSession, added: list[str], removed: list[str]) -> list[str]:
    """The DEFINED, GONE and NAMESPACE lines that end a finished cell's result."""
    footer: list[str] = []
    if added:
        footer.append("DEFINED " + ", ".join(session.namespace.get(name, name) for name in added))
    if removed:
        footer.append("GONE " + ", ".join(removed))
    footer.append("NAMESPACE " + (", ".join(sorted(session.namespace)) or "(none)"))
    return footer


def _died(context: ToolContext, session: KernelSession, level: str, notes: list[str],
          cell: str) -> str:
    session.namespace = {}
    session.visible_names = set()
    session.handles = {}
    session.current = ""
    message = (
        f'ERROR: the kernel died during execution (cell {cell}). Everything defined in this session is gone; call again with restart=true and rebuild.'
    )
    render_event(context, level, message, style="COLOR_ERROR")
    return "\n".join([*notes, message, "NAMESPACE (none)"])


def _busy(context: ToolContext, session: KernelSession, level: str, notes: list[str],
          live: CellHandle) -> str:
    message = (f'ERROR: the previous cell is still running ({live.first_line()}); interrupt it or wait')
    hint = (f'handle {live.id}: action="poll" for new output, action="interrupt" to stop it, action="wait" to block for it. A cell blocked in a syscall that ignores SIGINT needs restart=true')
    render_event(context, level, message, style="COLOR_ERROR")
    return cap_for_model("\n".join([*notes, message, hint, f"HANDLE {live.id} RUNNING"]), context)


def _report(context: ToolContext, session: KernelSession, level: str, notes: list[str],
            handle: CellHandle, output: CellOutput, *, status: str = "",
            timed_out_note: str = "") -> str:
    """Render a cell that may or may not have finished into the model-facing string."""
    if handle.died or not session.alive():
        return _died(context, session, level, notes, handle.id)
    head: list[str] = list(notes)
    if timed_out_note:
        head.append(timed_out_note)
    if status:
        head.append(status)
    if handle.finished:
        footer = _namespace_footer(session, *refresh_namespace(session))
    else:
        footer = [f"HANDLE {handle.id} RUNNING"]
    return compose(context, head, output, footer)


def kernel(
    code: str = "",
    timeout: int = 120,
    restart: bool = False,
    verbosity: str = "",
    action: str = "",
    handle: str = "",
    context: ToolContext | None = None,
) -> str:
    if context is None:
        return "ERROR: missing ToolContext"
    code = text_or_default(code)
    limit = _positive_seconds(timeout, 120.0)
    mode = text_or_default(action, "run").strip().lower() or "run"
    target = text_or_default(handle).strip()
    # The call's own verbosity; each render resolves it as it is drawn.
    level = text_or_default(verbosity)
    if mode not in KERNEL_ACTIONS:
        return f"ERROR: action must be one of {', '.join(KERNEL_ACTIONS)}"

    session, problem, started_now = get_session(context)
    if session is None:
        render_event(context, level, problem, style="COLOR_ERROR")
        return problem
    notes: list[str] = []
    if started_now:
        render_entry(context, level, msgs.KERNEL_STARTED.body_runs(cwd=session.cwd), verbose_only=True)
        notes.append(started_note(session))

    if restart:
        try:
            session.restart()
        except Exception as exc:  # noqa: BLE001
            message = f"ERROR: kernel restart failed: {type(exc).__name__}: {exc}"
            render_event(context, level, message, style="COLOR_ERROR")
            return message
        render_entry(context, level, msgs.KERNEL_RESTARTED.body_runs(), style="COLOR_WARN")
        notes.append("kernel restarted; the namespace is empty")
        if mode == "run" and not code.strip():
            return "\n".join([*notes, "NAMESPACE (none)"])

    if mode in ("poll", "interrupt", "wait"):
        live = pick_handle(session, target)
        if live is None:
            message = ('ERROR: no cell {value_0}; nothing to poll, interrupt, or wait for'.format(value_0='handle ' + target if target else 'is running'))
            render_event(context, level, message, style="COLOR_ERROR")
            return cap_for_model("\n".join([*notes, message]), context)
        if mode == "poll":
            output = poll_cell(session, live)
            status = (f'cell {live.id} finished ({live.age():.1f}s).' if live.finished
                      else f'cell {live.id} is still running ({live.age():.1f}s).')
            return _report(context, session, level, notes, live, output, status=status)
        if mode == "interrupt":
            already_finished = live.finished
            if not already_finished:
                interrupt_and_collect(session, live)
            output = poll_cell(session, live)
            if already_finished:
                status = f'cell {live.id} had already finished ({live.age():.1f}s).'
            elif live.finished:
                status = f'interrupt sent to cell {live.id}; it stopped ({live.age():.1f}s).'
            else:
                status = (f'interrupt sent to cell {live.id}; it is still running ({live.age():.1f}s).')
            return _report(context, session, level, notes, live, output, status=status)
        output = wait_cell(session, live, limit)
        status = (f'cell {live.id} finished ({live.age():.1f}s).' if live.finished
                  else f'cell {live.id} is still running ({live.age():.1f}s).')
        return _report(
            context, session, level, notes, live, output, status=status,
            timed_out_note=(
                f'INTERRUPTED after {limit:g}s. The cell was stopped with a KeyboardInterrupt; the namespace and everything defined in it are intact.'
                if live.timed_out else ""),
        )

    live = busy_handle(session)
    if live is not None:
        return _busy(context, session, level, notes, live)

    if not code.strip():
        added, removed = refresh_namespace(session)
        live = ", ".join(sorted(session.namespace)) or "(none)"
        render_execution(
            context, level=level, code="# namespace query", stdout="", stderr="",
            display="", error="", elapsed=0.0, cell=session.executions,
            added=added, removed=removed, namespace=sorted(session.namespace),
            images=[], interrupted=False,
        )
        return "\n".join([*notes, f"NAMESPACE {live}"])

    session.executions += 1
    window = min(wait_seconds(context), limit)
    try:
        live, output = submit_cell(session, code, window, label=str(session.executions))
    except Exception as exc:  # noqa: BLE001
        message = f"ERROR: kernel execution failed: {type(exc).__name__}: {exc}"
        render_event(context, level, message, style="COLOR_ERROR")
        return message

    if live.died or not session.alive():
        return _died(context, session, level, notes, live.id)

    if live.finished:
        added, removed = refresh_namespace(session)
    else:
        added, removed = [], []
    render_execution(
        context, level=level, code=code, stdout=output.stdout, stderr=output.stderr,
        display=output.display, error=output.error, elapsed=live.age(),
        cell=session.executions, added=[session.namespace.get(n, n) for n in added],
        removed=removed, namespace=sorted(session.namespace), images=output.images,
        interrupted=live.timed_out,
    )

    if live.finished:
        head: list[str] = list(notes)
        if live.timed_out:
            head.append(
                f'INTERRUPTED after {limit:g}s. The cell was stopped with a KeyboardInterrupt; the namespace and everything defined in it are intact.'
            )
        # Images are reported before the footer so every result really does end with
        # the NAMESPACE line the description promises.
        return compose(context, head, output, _namespace_footer(session, added, removed))

    head = [
        *notes,
        f'cell {session.executions} is still running after {window:.1f}s (handle {live.id}). Poll it with action="poll", handle="{live.id}"; interrupt it with action="interrupt".',
    ]
    return compose(context, head, output, [f"HANDLE {live.id} RUNNING"])


def tools() -> tuple[Tool, ...]:
    return (
        Tool(
            "kernel",
            load_description("kernel"),
            kernel,
            {
                "code": {"type": "string"},
                "action": {"type": "string", "enum": list(KERNEL_ACTIONS), "default": "run"},
                "handle": {"type": "string"},
                "timeout": {"type": "integer", "default": 120},
                "restart": {"type": "boolean", "default": False},
                "verbosity": {"type": "string", "enum": list(VERBOSITY_LEVELS)},
            },
            presentation=Presentation(key=("code",), body="code", lexer="python", kind="command"),
        ),
    )
