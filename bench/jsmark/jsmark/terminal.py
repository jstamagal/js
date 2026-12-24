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
from wcwidth import wcwidth

from . import counters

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
        self.drawn: list[str] = []

    def feed(self, data: bytes) -> None:
        self.stream.feed(data)

    def resize(self, cols: int, rows: int) -> None:
        self.screen.resize(rows, cols)

    @property
    def lines(self) -> list[str]:
        """The rows as text, a wide character one character. Only the rows
        written since the last look are read, a look being most of what the
        bench does."""
        if len(self.drawn) != self.screen.lines:
            self.drawn = [""] * self.screen.lines
            self.screen.dirty.update(range(self.screen.lines))
        for y in self.screen.dirty:
            if y < self.screen.lines:
                self.drawn[y] = self._row(self.screen.buffer[y])
        self.screen.dirty.clear()
        return list(self.drawn)

    def _row(self, cells) -> str:
        data = [cells[x].data for x in range(self.screen.columns)]
        text = "".join(data)
        if len(text) == len(data) and "" not in data:
            return text
        out, wide = [], False
        for char in data:
            # the right half of a wide character is empty, and stays so when its left half is drawn over
            if char or not wide:
                out.append(char or " ")
            wide = bool(char) and wcwidth(char[0]) == 2
        return "".join(out)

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
            # line-buffered: a run that is killed keeps its timeline
            self.file = open(path, "a", encoding="utf-8", buffering=1)  # noqa: SIM115 - closed by close()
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

    def __init__(self, timeline: Path | None = None, *, counting: bool = False) -> None:
        self.counting = counting
        self.counter: counters.Counter | None = None
        self.costs: list[tuple[int, tuple[int, int]]] = []      # js's count at each key sent, and when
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

        if self.counting:
            self.counter = counters.Counter(started=True)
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

    def _count(self) -> None:
        if self.counter:
            cost = self.counter.read()
            self.costs.append((time.monotonic_ns(), cost))

    def close(self, timeout: float = 5.0) -> int | None:
        self.timeline.close()
        if self.counter:
            self.counter.close()
            self.counter = None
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
    def send(self, data: bytes | str, label: str = "", *, drain: bool = True) -> int:
        """Write ``data`` to js; when it was written. ``drain`` first reads
        what js has written; a caller that has taken its baseline passes
        False, since output read here would change the screen after it
        without the timestamp `wait` judges output by."""
        if drain:
            self.drain()
        data = data.encode() if isinstance(data, str) else data
        self._count()
        t = time.monotonic_ns()
        os.write(self.master, data)
        self.timeline.record("key", t, key=label or data.decode("utf-8", "replace")[:40])
        self.timeline.record("pty_write", t, bytes=len(data))
        return t

    def resize(self, cols: int, rows: int) -> int:
        self.drain()
        self._count()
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

    def wait(self, predicate: Callable[[Screen], bool], *, since: int, timeout: float,
             rebase: Callable[[], None] | None = None) -> Seen:
        """Feed output until ``predicate(screen)`` holds; when it held.
        Output stamped before ``since`` that makes it hold cannot be what
        happened at ``since``: with ``rebase``, it is called (the caller
        takes the screen as its new baseline) and the wait goes on, unless
        the check holds on that baseline too (it does not depend on one)."""
        seen = Seen()
        deadline = time.monotonic() + timeout
        if predicate(self.screen):
            seen.effect = since
            seen.extra["held"] = "at the start"
            return seen
        while True:
            chunk = self._next(deadline)
            if chunk is None:
                return seen
            self._take(chunk)
            if seen.first is None and chunk[0] >= since:
                seen.first = chunk[0]
            if rebase is not None and chunk[0] < since and predicate(self.screen):
                rebase()
                if not predicate(self.screen):
                    continue
                seen.extra["held"] = "on output stamped before since, after a rebase"
            if predicate(self.screen):
                # output read before ``since`` that makes it hold was there before the key: no time at all
                seen.effect = max(chunk[0], since)
                seen.extra.setdefault("held", "on output")
                seen.extra["chunk"] = chunk[0]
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

    def key_time(self, sent: int) -> int:
        """When the key sent at ``sent`` reached js: here, when it was written."""
        return sent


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


PASTE_START, PASTE_END = "\x1b[200~", "\x1b[201~"


def chords(data: str) -> list[tuple[str, str]]:
    """``data`` as the pty backend would send it, as eval-terminal steps:
    ("key", chord) for a key, ("type", text) for a run of printable text,
    ("paste", text) for a bracketed paste."""
    out: list[tuple[str, str]] = []
    i = 0
    while i < len(data):
        if data.startswith(PASTE_START, i):
            end = data.find(PASTE_END, i)
            end = len(data) if end < 0 else end
            out.append(("paste", data[i + len(PASTE_START):end]))
            i = end + len(PASTE_END)
            continue
        seq = next((k for k in sorted(KEYSYMS, key=len, reverse=True) if len(k) > 1 and data.startswith(k, i)), None)
        if seq is not None:
            out.append(("key", KEYSYMS[seq]))
            i += len(seq)
            continue
        char = data[i]
        if char == "\x1b" and i + 1 < len(data) and data[i + 1].isprintable():
            out.append(("key", "alt+" + data[i + 1]))
            i += 2
            continue
        key = chord(char)
        if key is None:
            raise ValueError(f"the eval terminal has no key for {char!r}")
        if char.isprintable() and out and out[-1][0] == "type":
            out[-1] = ("type", out[-1][1] + char)
        elif char.isprintable():
            out.append(("type", char))
        else:
            out.append(("key", key))
        i += 1
    return out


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
    control socket as EVAL-TERMINAL.md (protocol 1) defines it, started the
    way its own client (``tools/eval-terminal start``) starts it: an empty
    foot.ini, ``cursor.blink=no``, a floating window at 0,0, keyboard focus
    before the first key.

    Keys go through foot's keyboard path (``key``, ``via: client``); text
    with no key of its own (a bracketed paste) is typed. The screen is
    foot's own grid (``dump``). A key's time starts at its ``key_in``
    record and ends at the ``commit`` of the frame whose dump first showed
    the effect: the frame out."""

    name = "evalterm"
    renders = True

    def __init__(self, timeline: Path | None = None, renderer: str = "gpu") -> None:
        super().__init__(timeline)
        self.renderer = renderer
        self.runtime = Path(tempfile.mkdtemp(prefix="jsmark-evalterm-"))
        os.chmod(self.runtime, 0o700)
        self.sock: socket.socket | None = None
        self.reader = None
        self.compositor: subprocess.Popen | None = None
        self.foot_timeline = self.runtime / "timeline.jsonl"
        self.frame = 0
        self.keys: dict[int, int] = {}      # our send time -> foot's key_id
        self.key_in: dict[int, int] = {}    # key_id -> its key_in press
        self.commits: dict[int, int] = {}   # frame -> its commit
        self.offset = 0

    def _request(self, **req) -> dict:
        assert self.sock is not None
        self.sock.sendall((json.dumps(req) + "\n").encode())
        reply = json.loads(self.reader.readline())
        if not reply.get("ok"):
            raise RuntimeError(f"eval terminal: {req.get('cmd')}: {reply.get('error')}")
        return reply

    def _renderer_env(self) -> dict[str, str]:
        if self.renderer == "software":
            return {"WLR_RENDERER": "pixman"}
        nodes = sorted(Path("/sys/class/drm").glob("renderD*"))
        boot = [n for n in nodes if (n / "device" / "boot_vga").exists()
                and (n / "device" / "boot_vga").read_text().strip() == "1"]
        node = (boot or nodes or [None])[0]
        env = {"WLR_RENDERER": "gles2"}
        if node is not None:
            env["WLR_RENDER_DRM_DEVICE"] = f"/dev/dri/{node.name}"
        return env

    def start(self, argv, *, env, cwd, cols, rows):  # noqa: D102
        why = eval_terminal_available()
        if why is not None:
            raise RuntimeError(f"the eval terminal cannot run: {why}")
        config = self.runtime / "sway.conf"
        config.write_text("xwayland disable\nswaybg_command -\nswaynag_command -\n"
                          "output HEADLESS-1 mode 3840x2160@60Hz position 0 0 scale 1\n"
                          "default_border none\ndefault_floating_border none\nfocus_follows_mouse no\n"
                          'for_window [app_id="foot-eval"] floating enable, move position 0 0\n')
        base = {k: v for k, v in env.items() if k in ("HOME", "USER", "LOGNAME", "PATH", "LANG")}
        sway_env = {**base, "XDG_RUNTIME_DIR": str(self.runtime), "WLR_BACKENDS": "headless",
                    "WLR_LIBINPUT_NO_DEVICES": "1", "WLR_HEADLESS_OUTPUTS": "1", **self._renderer_env()}
        log = open(self.runtime / "sway.log", "wb")  # noqa: SIM115 - the compositor's for its life
        self.compositor = subprocess.Popen(["sway", "-c", str(config)], env=sway_env, stdin=subprocess.DEVNULL,
                                           stdout=log, stderr=log, start_new_session=True)
        deadline = time.monotonic() + 15
        display = None
        while display is None and time.monotonic() < deadline:
            if self.compositor.poll() is not None:
                raise RuntimeError(f"sway exited ({self.compositor.returncode}); see {self.runtime / 'sway.log'}")
            socks = [p.name for p in self.runtime.glob("wayland-*") if not p.name.endswith(".lock")]
            if socks and list(self.runtime.glob("sway-ipc.*.sock")):
                display = socks[0]
            time.sleep(0.05)
        if display is None:
            raise RuntimeError("sway did not come up")
        self.display = display
        socket_path = self.runtime / "control.sock"
        empty = self.runtime / "foot.ini"
        empty.write_text("")
        foot_env = {**env, "XDG_RUNTIME_DIR": str(self.runtime), "WAYLAND_DISPLAY": display,
                    "FOOT_EVAL_CONTROL": str(socket_path), "FOOT_EVAL_TIMELINE": str(self.foot_timeline)}
        started = time.monotonic_ns()
        self.timeline.record("start", started, cols=cols, rows=rows, backend=self.name, renderer=self.renderer)
        self.proc = subprocess.Popen([str(EVAL_TERMINAL_BINARY), f"--config={empty}", "--app-id=foot-eval",
                                      f"--window-size-chars={cols}x{rows}", "-o", "cursor.blink=no",
                                      f"--working-directory={cwd}", "--", *argv], env=foot_env, cwd=str(cwd),
                                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                     start_new_session=True)
        status = None
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(f"foot exited ({self.proc.returncode})")
            if socket_path.exists():
                if self.sock is None:
                    self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    self.sock.connect(str(socket_path))
                    self.reader = self.sock.makefile("r")
                status = self._request(cmd="status")
                if status.get("focused"):
                    break
            time.sleep(0.05)
        if status is None or not status.get("focused"):
            raise RuntimeError("foot did not get keyboard focus")
        if status.get("protocol") != PROTOCOL:
            raise RuntimeError(f"eval terminal speaks protocol {status.get('protocol')}, not {PROTOCOL}")
        self.cols, self.rows = status["cols"], status["rows"]
        self.screen = Screen(self.cols, self.rows)
        return started

    def alive(self) -> bool:
        """js is running: foot ends when the program it runs ends."""
        return self.proc is not None and self.proc.poll() is None

    def _sync_screen(self) -> None:
        dump = self._request(cmd="dump")
        self.frame = dump.get("frame", self.frame)
        screen = Screen(dump["cols"], dump["rows"])
        screen.feed("\r\n".join(dump["lines"]).encode())
        row, col = dump.get("cursor", [0, 0])
        screen.screen.cursor.y, screen.screen.cursor.x = row, col
        self.screen = screen

    def send(self, data, label="", *, drain=True):  # noqa: D102
        """Each key through foot's keyboard; a run of text typed; a
        bracketed paste put on the clipboard and pasted with foot's own
        binding (Control+Shift+v), so it arrives as a terminal paste does.
        The time is the first key's."""
        text = data.decode() if isinstance(data, bytes) else data
        t = time.monotonic_ns()
        first = 0
        for kind, value in chords(text):
            if kind == "paste":
                subprocess.run(["wl-copy", "--type", "text/plain"], input=value.encode(), check=True,
                               env={**os.environ, "XDG_RUNTIME_DIR": str(self.runtime),
                                    "WAYLAND_DISPLAY": self.display})
                reply = self._request(cmd="key", key="ctrl+shift+v")
                key_id = reply.get("key_id", 0)
            elif kind == "key":
                key_id = self._request(cmd="key", key=value).get("key_id", 0)
            else:
                reply = self._request(cmd="type", text=value, interval_ms=0)
                key_id = reply.get("first_key_id", 0)
            first = first or key_id
        self.keys[t] = first
        self.timeline.record("key", t, key=label or text[:40])
        return t

    def key_time(self, sent: int) -> int:
        """When the key sent at ``sent`` entered foot (its ``key_in`` press)."""
        key_id = self.keys.get(sent)
        if not key_id:
            return sent
        self._read_timeline()
        return self.key_in.get(key_id, sent)

    def _read_timeline(self) -> None:
        """foot's records since the last read: each key's ``key_in`` press
        and each frame's ``commit``."""
        self._request(cmd="flush")
        try:
            with open(self.foot_timeline, encoding="utf-8") as lines:
                lines.seek(self.offset)
                for line in lines:
                    if not line.endswith("\n"):
                        break
                    self.offset += len(line.encode())
                    record = json.loads(line)
                    if record.get("ev") == "commit":
                        self.commits[record["frame"]] = record["t"]
                    elif record.get("ev") == "key_in" and record.get("state") == "press" and record.get("key_id"):
                        self.key_in[record["key_id"]] = record["t"]
        except OSError:
            pass

    def resize(self, cols, rows):  # noqa: D102
        t = time.monotonic_ns()
        self._request(cmd="resize", cols=cols, rows=rows)
        self.cols, self.rows = cols, rows
        self.timeline.record("resize", t, cols=cols, rows=rows)
        return t

    def _idle(self, ms: float, timeout: float) -> bool:
        try:
            self._request(cmd="wait_idle", ms=max(1, int(ms)), timeout_ms=max(1, int(timeout * 1000)))
            return True
        except RuntimeError:
            return False          # never idle (a hammered js keeps drawing): the screen is read as it is

    def wait(self, predicate, *, since, timeout, rebase=None):  # noqa: D102 - frames carry their own times
        seen = Seen()
        deadline = time.monotonic() + timeout
        self._sync_screen()
        if predicate(self.screen):
            seen.effect = since
            return seen
        while time.monotonic() < deadline and self.alive():
            self._idle(2, min(0.25, max(0.001, deadline - time.monotonic())))
            self._sync_screen()
            if predicate(self.screen):
                seen.effect = self._commit_of(self.frame, since)
                seen.frame = self.frame
                self.timeline.dump(self.screen, self.cell_dir)
                return seen
        return seen

    def _commit_of(self, frame: int, since: int) -> int:
        """The commit of ``frame``: the frame out that showed the effect."""
        self._read_timeline()
        t = self.commits.get(frame)
        return t if t is not None and t >= since else time.monotonic_ns()

    def quiet(self, gap_ms, timeout):  # noqa: D102
        idle = self._idle(gap_ms, timeout)
        self._sync_screen()
        return idle

    def drain(self) -> None:
        self._sync_screen()

    def _next(self, deadline):  # noqa: D102 - the stream cases read the screen frame by frame instead
        if time.monotonic() >= deadline or not self.alive():
            return None
        self._idle(2, max(0.001, min(0.05, deadline - time.monotonic())))
        before = self.frame
        self._sync_screen()
        return None if self.frame == before else (self._commit_of(self.frame, 0), b"")

    def _take(self, chunk) -> None:
        pass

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
            try:
                self.compositor.wait(5)
            except subprocess.TimeoutExpired:
                self.compositor.kill()
        shutil.rmtree(self.runtime, ignore_errors=True)
        return code


BACKENDS = {"pty": PtyTerminal, "evalterm": EvalTerminal}
