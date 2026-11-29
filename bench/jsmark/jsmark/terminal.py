"""The terminals REPL Mark (and CLI Mark's start cases) drive js in.

Both backends have one interface: start a command at a size, send a key or
text, resize, wait until something holds on the screen, wait for output to
go quiet, read the screen, and keep a timeline. Times are CLOCK_MONOTONIC
nanoseconds (`time.monotonic_ns`), the clock the eval terminal records in
and the scripted model logs in.

- ``PtyTerminal``: js on a pty, its screen emulated with pyte. A case's time
  is key sent to the bytes that made the screen show its effect: it sees
  what js writes, with no renderer, so it has no frame to wait for.
- ``EvalTerminal``: the instrumented foot (``~/Repos/foot``, branch
  ``eval-terminal``; ``EVAL-TERMINAL.md`` there is its protocol, version 1)
  on a headless sway. A case's time is key injected to the first frame
  committed after the screen shows the effect, read from foot's own
  timeline.

The timeline is written as the dashboard reads it (docs/jsmark.md):
``{"t_ns", "ev": "start"|"key"|"pty_write"|"pty_read"|"resize"|"dump"|"mark", ...}``.
"""

from __future__ import annotations

import fcntl
import json
import os
import pty
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import pyte

FOOT = Path.home() / "Repos" / "foot"
EVAL_TERMINAL_DOC = FOOT / "EVAL-TERMINAL.md"
EVAL_TERMINAL_BINARY = FOOT / "build-eval" / "foot"
PROTOCOL = 1

# The reader thread stamps a chunk as it is read; a short switch interval
# keeps the GIL from holding that stamp back while pyte parses.
sys.setswitchinterval(0.0002)


@dataclass
class Seen:
    """What a wait saw: the first byte after ``since``, the chunk after
    which the predicate held, and (eval terminal) the frame that showed it."""

    first: int | None = None
    effect: int | None = None
    frame: int | None = None
    extra: dict = field(default_factory=dict)


class Screen:
    def __init__(self, cols: int, rows: int) -> None:
        self.screen = pyte.Screen(cols, rows)
        self.stream = pyte.ByteStream(self.screen)

    def feed(self, data: bytes) -> None:
        self.stream.feed(data)

    def resize(self, cols: int, rows: int) -> None:
        self.screen.resize(rows, cols)

    @property
    def lines(self) -> list[str]:
        return self.screen.display

    @property
    def cursor(self) -> tuple[int, int]:
        return self.screen.cursor.x, self.screen.cursor.y

    def text(self) -> str:
        return "\n".join(line.rstrip() for line in self.lines)

    def contains(self, needle: str) -> bool:
        return any(needle in line for line in self.lines)

    def cursor_line(self) -> str:
        return self.lines[self.cursor[1]].rstrip()


class Timeline:
    def __init__(self, path: Path | None) -> None:
        self.file = None
        if path is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            self.file = open(path, "a", encoding="utf-8")  # noqa: SIM115 - closed by close()
        self.dumps = 0

    def record(self, ev: str, t: int | None = None, **fields) -> None:
        if self.file is not None:
            self.file.write(json.dumps({"t_ns": t if t is not None else time.monotonic_ns(), "ev": ev, **fields}) + "\n")

    def dump(self, screen: Screen, directory: Path | None) -> None:
        if self.file is None or directory is None:
            return
        self.dumps += 1
        name = f"screens/{self.dumps:05d}.txt"
        (directory / "screens").mkdir(parents=True, exist_ok=True)
        (directory / name).write_text(screen.text(), encoding="utf-8")
        self.record("dump", path=name)

    def close(self) -> None:
        if self.file is not None:
            self.file.close()


class PtyTerminal:
    name = "pty"
    renders = False

    def __init__(self, timeline: Path | None = None) -> None:
        self.proc: subprocess.Popen | None = None
        self.master = -1
        self.screen = Screen(80, 24)
        self.cols, self.rows = 80, 24
        self._pending: deque[tuple[int, bytes]] = deque()
        self._ready = threading.Condition()
        self._eof = False
        self._reader: threading.Thread | None = None
        self.timeline = Timeline(timeline)
        self.cell_dir = timeline.parent if timeline is not None else None

    def start(self, argv: list[str], *, env: dict, cwd: str | Path, cols: int, rows: int) -> int:
        self.cols, self.rows = cols, rows
        self.screen = Screen(cols, rows)
        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))

        def controlling_tty() -> None:
            os.setsid()
            fcntl.ioctl(0, termios.TIOCSCTTY, 0)

        started = time.monotonic_ns()
        self.timeline.record("start", started, cols=cols, rows=rows, backend=self.name)
        self.proc = subprocess.Popen(argv, env=env, cwd=cwd, stdin=slave, stdout=slave, stderr=slave,
                                     preexec_fn=controlling_tty, close_fds=True)
        os.close(slave)
        self.master = master
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()
        return started

    def _read(self) -> None:
        while True:
            try:
                data = os.read(self.master, 1 << 16)
            except OSError:
                data = b""
            t = time.monotonic_ns()
            with self._ready:
                if not data:
                    self._eof = True
                    self._ready.notify_all()
                    return
                self._pending.append((t, data))
                self._ready.notify_all()

    def close(self, timeout: float = 5.0) -> int | None:
        self.timeline.close()
        if self.proc is None:
            return None
        if self.proc.poll() is None:
            for sig in (signal.SIGTERM, signal.SIGKILL):
                try:
                    os.killpg(self.proc.pid, sig)
                except ProcessLookupError:
                    break
                try:
                    self.proc.wait(timeout)
                    break
                except subprocess.TimeoutExpired:
                    continue
        if self._reader is not None:
            self._reader.join(1.0)
        try:
            os.close(self.master)
        except OSError:
            pass
        return self.proc.returncode

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    # input
    def send(self, data: bytes | str, label: str = "") -> int:
        self.drain()
        data = data.encode() if isinstance(data, str) else data
        t = time.monotonic_ns()
        os.write(self.master, data)
        self.timeline.record("key", t, key=label or data.decode("utf-8", "replace")[:40])
        self.timeline.record("pty_write", t, bytes=len(data))
        return t

    def resize(self, cols: int, rows: int) -> int:
        self.drain()
        t = time.monotonic_ns()
        fcntl.ioctl(self.master, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
        if self.proc is not None:
            try:
                os.killpg(self.proc.pid, signal.SIGWINCH)
            except ProcessLookupError:
                pass
        self.cols, self.rows = cols, rows
        self.screen.resize(cols, rows)
        self.timeline.record("resize", t, cols=cols, rows=rows)
        return t

    # output
    def _next(self, deadline: float) -> tuple[int, bytes] | None:
        with self._ready:
            while not self._pending:
                left = deadline - time.monotonic()
                if left <= 0 or self._eof:
                    return None
                self._ready.wait(left)
            return self._pending.popleft()

    def _take(self, chunk: tuple[int, bytes]) -> None:
        self.screen.feed(chunk[1])
        self.timeline.record("pty_read", chunk[0], bytes=len(chunk[1]))

    def drain(self) -> None:
        while True:
            with self._ready:
                if not self._pending:
                    return
                chunk = self._pending.popleft()
            self._take(chunk)

    def wait(self, predicate: Callable[[Screen], bool], *, since: int, timeout: float) -> Seen:
        """Feed output until ``predicate(screen)`` holds; when it held."""
        seen = Seen()
        deadline = time.monotonic() + timeout
        if predicate(self.screen):
            seen.effect = since
            return seen
        while True:
            chunk = self._next(deadline)
            if chunk is None:
                return seen
            self._take(chunk)
            if seen.first is None and chunk[0] >= since:
                seen.first = chunk[0]
            if predicate(self.screen):
                seen.effect = chunk[0]
                self.timeline.dump(self.screen, self.cell_dir)
                return seen

    def quiet(self, gap_ms: float, timeout: float) -> bool:
        """Feed output until nothing arrives for ``gap_ms``; False when it
        never went quiet within ``timeout``."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            chunk = self._next(min(deadline, time.monotonic() + gap_ms / 1000))
            if chunk is None:
                return True
            self._take(chunk)
        return False

    def mark(self, label: str) -> None:
        self.timeline.record("mark", label=label)


# ------------------------------------------------------------------ eval terminal

# The keys REPL Mark sends, as the eval terminal names them.
KEYSYMS = {"\r": "Return", "\x1b": "Escape", "\t": "Tab", "\x7f": "BackSpace", " ": "space",
           "\x1b[A": "Up", "\x1b[B": "Down", "\x1b[C": "Right", "\x1b[D": "Left", "\x1b[H": "Home",
           "\x1b[F": "End", "\x1b[5~": "Prior", "\x1b[6~": "Next", "\x1b[3~": "Delete",
           "\x1b[Z": "shift+Tab", "\x1b[1;5C": "ctrl+Right", "\x1b[1;5D": "ctrl+Left"}


def chord(data: str) -> str | None:
    """The eval terminal's chord for a key the pty backend sends as bytes."""
    if data in KEYSYMS:
        return KEYSYMS[data]
    if len(data) == 1 and 1 <= ord(data) <= 26:
        return "ctrl+" + chr(ord(data) + 96)
    if len(data) == 2 and data[0] == "\x1b" and data[1].isprintable():
        return "alt+" + data[1]
    if len(data) == 1 and data.isprintable():
        return data
    return None


def eval_terminal_available() -> str | None:
    """None when the eval terminal can be used, else why not."""
    if not EVAL_TERMINAL_DOC.exists():
        return f"{EVAL_TERMINAL_DOC} does not exist"
    if not EVAL_TERMINAL_BINARY.exists():
        return f"{EVAL_TERMINAL_BINARY} is not built"
    if shutil.which("sway") is None:
        return "sway is not installed"
    text = EVAL_TERMINAL_DOC.read_text(encoding="utf-8", errors="replace")
    if f"Protocol version: **{PROTOCOL}**" not in text:
        return f"{EVAL_TERMINAL_DOC} is not protocol version {PROTOCOL}"
    return None


class EvalTerminal(PtyTerminal):
    """The instrumented foot on a private headless sway, driven over its
    control socket. Keys go through foot's keyboard path; the screen is
    foot's own grid (``dump``); each case's time comes from foot's
    timeline (``inject`` to ``commit``). Text that has no key (a paste) is
    written to foot's pty through ``type``."""

    name = "evalterm"
    renders = True

    def __init__(self, timeline: Path | None = None, renderer: str = "gpu") -> None:
        super().__init__(timeline)
        self.renderer = renderer
        self.runtime = Path(tempfile.mkdtemp(prefix="jsmark-evalterm-"))
        self.sock: socket.socket | None = None
        self.reader = None
        self.compositor: subprocess.Popen | None = None
        self.foot_timeline = self.runtime / "timeline.jsonl"

    def _request(self, **req) -> dict:
        assert self.sock is not None
        self.sock.sendall((json.dumps(req) + "\n").encode())
        reply = json.loads(self.reader.readline())
        if not reply.get("ok"):
            raise RuntimeError(f"eval terminal: {req.get('cmd')}: {reply.get('error')}")
        return reply

    def start(self, argv, *, env, cwd, cols, rows):  # noqa: D102
        why = eval_terminal_available()
        if why is not None:
            raise RuntimeError(f"the eval terminal cannot run: {why}")
        compositor_env = {**os.environ, "XDG_RUNTIME_DIR": str(self.runtime), "WLR_BACKENDS": "headless",
                          "WLR_LIBINPUT_NO_DEVICES": "1"}
        compositor_env["WLR_RENDERER"] = "gles2" if self.renderer == "gpu" else "pixman"
        config = self.runtime / "sway.conf"
        config.write_text("output HEADLESS-1 resolution 3840x2160\n")
        self.compositor = subprocess.Popen(["sway", "-c", str(config)], env=compositor_env,
                                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.monotonic() + 10
        while not any(self.runtime.glob("wayland-*")) and time.monotonic() < deadline:
            time.sleep(0.05)
        socket_path = self.runtime / "control.sock"
        foot_env = {**env, "XDG_RUNTIME_DIR": str(self.runtime),
                    "WAYLAND_DISPLAY": next(self.runtime.glob("wayland-*")).name,
                    "FOOT_EVAL_CONTROL": str(socket_path), "FOOT_EVAL_TIMELINE": str(self.foot_timeline)}
        started = time.monotonic_ns()
        self.timeline.record("start", started, cols=cols, rows=rows, backend=self.name)
        self.proc = subprocess.Popen([str(EVAL_TERMINAL_BINARY), "--window-size-chars", f"{cols}x{rows}",
                                      "--working-directory", str(cwd), *argv], env=foot_env,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        while not socket_path.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.connect(str(socket_path))
        self.reader = self.sock.makefile("r")
        status = self._request(cmd="status")
        if status.get("protocol") != PROTOCOL:
            raise RuntimeError(f"eval terminal speaks protocol {status.get('protocol')}, not {PROTOCOL}")
        self.cols, self.rows = status["cols"], status["rows"]
        self.screen = Screen(self.cols, self.rows)
        return started

    def _sync_screen(self) -> None:
        dump = self._request(cmd="dump")
        self.screen = Screen(dump["cols"], dump["rows"])
        self.screen.feed("\r\n".join(dump["lines"]).encode())

    def send(self, data, label=""):  # noqa: D102
        text = data.decode() if isinstance(data, bytes) else data
        key = chord(text)
        t = time.monotonic_ns()
        if key is not None:
            self._request(cmd="key", key=key)
        else:
            self._request(cmd="type", text=text, cps=1000)
        self.timeline.record("key", t, key=label or (key or text[:40]))
        return t

    def resize(self, cols, rows):  # noqa: D102
        t = time.monotonic_ns()
        self._request(cmd="resize", cols=cols, rows=rows)
        self.cols, self.rows = cols, rows
        self.timeline.record("resize", t, cols=cols, rows=rows)
        return t

    def wait(self, predicate, *, since, timeout):  # noqa: D102
        seen = Seen()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self._request(cmd="wait_idle", ms=5, timeout_ms=int(max(1, deadline - time.monotonic()) * 1000))
            self._sync_screen()
            if predicate(self.screen):
                seen.effect = self._committed_after(since)
                return seen
        return seen

    def _committed_after(self, since: int) -> int:
        """The first frame foot committed after ``since``: the frame out."""
        self._request(cmd="flush")
        best = None
        with open(self.foot_timeline, encoding="utf-8") as lines:
            for line in lines:
                record = json.loads(line)
                if record.get("ev") == "commit" and record["t"] >= since:
                    best = record["t"] if best is None else min(best, record["t"])
        return best if best is not None else time.monotonic_ns()

    def quiet(self, gap_ms, timeout):  # noqa: D102
        self._request(cmd="wait_idle", ms=int(gap_ms), timeout_ms=int(timeout * 1000))
        self._sync_screen()
        return True

    def drain(self) -> None:
        self._sync_screen()

    def close(self, timeout: float = 5.0):  # noqa: D102
        try:
            if self.sock is not None:
                self._request(cmd="quit")
        except (OSError, RuntimeError, ValueError):
            pass
        if self.foot_timeline.exists() and self.cell_dir is not None:
            shutil.copyfile(self.foot_timeline, self.cell_dir / "foot-timeline.jsonl")
        code = super().close(timeout)
        if self.compositor is not None:
            self.compositor.terminate()
        shutil.rmtree(self.runtime, ignore_errors=True)
        return code


BACKENDS = {"pty": PtyTerminal, "evalterm": EvalTerminal}
