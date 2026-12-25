"""Subprocess helpers that cap retained stdout/stderr while still draining pipes."""

from __future__ import annotations

import atexit
import contextlib
import functools
import itertools
import os
import select
import shlex
import signal
import subprocess
import threading
import time
import traceback
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import jail, paranoid, paths, settings as _settings

# After the process exits, how long its reader goes on draining pipes a
# grandchild still holds open.
READER_GRACE_S = 2.0


@dataclass(frozen=True)
class CappedProcessResult:
    returncode: int
    stdout: bytes
    stderr: bytes
    stdout_truncated: bool = False
    stderr_truncated: bool = False


def utf8_end(buf: bytes | bytearray) -> int:
    """Length of ``buf`` without a trailing, incomplete UTF-8 character."""
    for back in range(1, min(4, len(buf)) + 1):
        byte = buf[-back]
        if byte < 0x80:
            return len(buf)
        if byte >= 0xC0:
            need = 2 if byte < 0xE0 else 3 if byte < 0xF0 else 4
            return len(buf) if back >= need else len(buf) - back
    return len(buf)


def _utf8_start(buf: bytes | bytearray) -> int:
    """Offset of the first byte in ``buf`` that is not a continuation byte."""
    for index in range(min(3, len(buf))):
        if not 0x80 <= buf[index] < 0xC0:
            return index
    return min(3, len(buf))


# An excerpt's head ends, and its tail starts, at a line break when one is
# within this many bytes of the cut.
_LINE_SNAP = 256


@dataclass(frozen=True)
class Excerpt:
    """What of one stream's range fits a budget: the head, the tail, and the
    byte range between them that is left out. ``omitted`` is None when the
    whole range fits. ``path`` holds the whole stream, or is None when it was
    never written or could not be."""

    head: bytes
    tail: bytes
    omitted: tuple[int, int] | None
    total: int
    path: Path | None


class _StreamCapture:
    """Capped accumulator the reader thread feeds INCREMENTALLY.

    Publishing per-chunk (not at EOF) matters: a grandchild that inherits the
    pipe (`sh -c 'daemon & printf done'`) keeps it open after the child exits,
    so the reader never sees EOF — output already written must still be
    returnable from a snapshot taken after the child is gone.

    Without ``spill_path`` it keeps the first ``cap`` bytes. With one it keeps
    the first and the last ``cap // 2`` bytes in memory, and once the stream
    passes ``cap`` every byte, from the first, goes to ``spill_path`` as the
    reader receives it, and ``newlines`` counts the whole stream's.
    ``ensure_spilled`` writes the file for a stream that is still under the cap.
    """

    def __init__(self, cap: int, spill_path: Path | None = None) -> None:
        self.cap = max(0, int(cap))
        self.spill_path = spill_path
        self._head_cap = self.cap if spill_path is None else self.cap // 2
        self._tail_cap = 0 if spill_path is None else self.cap - self._head_cap
        self._head = bytearray()
        self._tail = bytearray()
        self.newlines = 0
        self._total = 0
        self._file = None
        self._spilled = False
        self._closed = False
        self._lock = threading.Lock()

    def _dropped(self) -> bool:
        return self._total > self._head_cap + self._tail_cap

    def _start_spill(self) -> None:
        # Once bytes were dropped, the file could not hold the whole stream.
        if self.spill_path is None or self._spilled or self._dropped():
            return
        try:
            self.spill_path.parent.mkdir(parents=True, exist_ok=True)
            handle = open(self.spill_path, "wb")  # noqa: SIM115 - held while the reader feeds it
            handle.write(self._head)
            handle.write(self._tail)
            handle.flush()
            if self._closed:
                handle.close()
        except OSError:
            return
        self._spilled = True
        if not self._closed:
            self._file = handle

    def _abandon_spill(self) -> None:
        self._spilled = False
        if self._file is not None:
            with contextlib.suppress(OSError):
                self._file.close()
            self._file = None

    def feed(self, chunk: bytes) -> None:
        with self._lock:
            if self._total + len(chunk) > self._head_cap + self._tail_cap:
                self._start_spill()
            if self._file is not None:
                try:
                    self._file.write(chunk)
                except OSError:
                    self._abandon_spill()
            if self.spill_path is not None:
                # `count` looks at every byte, `replace` jumps from line to line.
                self.newlines += len(chunk) - len(chunk.replace(b"\n", b""))
            self._total += len(chunk)
            rest = chunk
            room = self._head_cap - len(self._head)
            if room > 0:
                self._head.extend(rest[:room])
                rest = rest[room:]
            if rest and self._tail_cap > 0:
                self._tail.extend(rest)
                if len(self._tail) > self._tail_cap:
                    del self._tail[: len(self._tail) - self._tail_cap]

    def close(self) -> None:
        """Stop writing the spill file; the reader has fed its last chunk."""
        with self._lock:
            self._closed = True
            if self._file is not None:
                try:
                    self._file.close()
                except OSError:
                    self._spilled = False
                self._file = None

    def ensure_spilled(self) -> Path | None:
        """The path holding the whole stream, writing it now if it is still
        all in memory. None when there is no spill path or it failed."""
        with self._lock:
            self._start_spill()
            if self._file is not None:
                try:
                    self._file.flush()
                except OSError:
                    self._abandon_spill()
            return self.spill_path if self._spilled else None

    @property
    def total(self) -> int:
        with self._lock:
            return self._total

    def snapshot(self) -> tuple[bytes, bool]:
        """The kept bytes and whether any were dropped. Past the cap of a
        spilling capture, the head and tail are joined without their middle."""
        with self._lock:
            return bytes(self._head + self._tail), self._dropped()

    def read(self, start: int, end: int) -> bytes:
        """Bytes ``start``..``end`` of the stream, from memory or the spill
        file. When neither holds the range, only the kept part of it."""
        with self._lock:
            end = min(end, self._total)
            start = max(0, start)
            if start >= end:
                return b""
            head_len = len(self._head)
            tail_start = self._total - len(self._tail)
            if not self._dropped():
                return bytes((self._head + self._tail)[start:end])
            if end <= head_len:
                return bytes(self._head[start:end])
            if start >= tail_start:
                return bytes(self._tail[start - tail_start:end - tail_start])
            if self._spilled and self.spill_path is not None:
                try:
                    if self._file is not None:
                        self._file.flush()
                    with open(self.spill_path, "rb") as spilled:
                        spilled.seek(start)
                        return spilled.read(end - start)
                except OSError:
                    self._abandon_spill()
            kept = bytes(self._head[start:min(end, head_len)])
            if end > tail_start:
                kept += bytes(self._tail[max(start, tail_start) - tail_start:end - tail_start])
            return kept

    def excerpt(self, start: int, budget: int, end: int | None = None) -> Excerpt:
        """Bytes ``start`` to ``end`` (default: the end of the stream so far),
        cut to ``budget``: half from the front of the range, half from its end,
        split on UTF-8 character boundaries, and on a line break near the cut.
        ``total`` is ``end``."""
        total = self.total if end is None else min(int(end), self.total)
        start = max(0, min(start, total))
        budget = max(0, int(budget))
        if total - start <= budget:
            return Excerpt(self.read(start, total), b"", None, total, self.spill_path if self._spilled else None)
        path = self.ensure_spilled()
        head_n = budget // 2
        head = self.read(start, start + head_n)
        head = head[:utf8_end(head)]
        cut = head.rfind(b"\n", max(0, len(head) - _LINE_SNAP))
        head = head[:cut + 1] if cut >= 0 else head
        tail = self.read(total - (budget - head_n), total)
        tail = tail[_utf8_start(tail):]
        cut = tail.find(b"\n", 0, _LINE_SNAP)
        tail = tail[cut + 1:] if 0 <= cut < len(tail) - 1 else tail
        return Excerpt(head, tail, (start + len(head), total - len(tail)), total,
                       path if self._spilled else None)


def _pids() -> list[int]:
    """Every process there is (none where there is no /proc)."""
    try:
        return [int(name) for name in os.listdir("/proc") if name.isdecimal()]
    except OSError:
        return []


def descendants(root_pid: int) -> list[tuple[int, int]]:
    """Pids and process groups below a process, including children in new sessions."""
    children: dict[int, list[tuple[int, int]]] = {}
    for pid in _pids():
        try:
            with open(f"/proc/{pid}/stat", "rb") as file:
                stat = file.read()
        except OSError:
            continue
        # Fields after the command name, which may hold spaces and ')'.
        _state, parent, group = stat[stat.rfind(b")") + 2:].split(maxsplit=3)[:3]
        children.setdefault(int(parent), []).append((pid, int(group)))
    found = []
    pending = [root_pid]
    while pending:
        for pid, group in children.get(pending.pop(), ()):
            found.append((pid, group))
            pending.append(pid)
    return found


# In the environment of each command a tool starts: the marks of the command and
# of those it was started under. What a command moves to a session of its own,
# with its parent gone, is still found by it (`marked`).
_MARKS = "JS_COMMAND"
_process_mark = f"{os.getpid()}-{os.urandom(5).hex()}"
_command_numbers = itertools.count(1)


def with_mark(env: dict[str, str] | None) -> tuple[dict[str, str], str]:
    """``env``, js's own when None, for one command, and the command's mark."""
    _earlier_sessions()
    mark = f"{_process_mark}.{next(_command_numbers)}/"
    return {**(os.environ if env is None else env), _MARKS: f"{os.environ.get(_MARKS, '/')}{mark}"}, mark


def _limits(mark: str) -> range:
    """The realtime CPU limits that stand for ``mark``: one for a command, all of
    a process's for its own. A program that writes its title over its environment
    (redis, nginx), or was given an empty one, keeps its limits, and so do its children."""
    process, _, number = mark.partition(".")
    first = int(process.partition("-")[2], 16) << 20 | int(number.strip("/") or 0)
    return range(first, first + (1 if number else 1 << 20))


def put_mark(pid: int, mark: str) -> None:
    """Give the command that was just started as ``pid`` its ``mark`` as a limit."""
    import resource

    with contextlib.suppress(AttributeError, OSError, ValueError):   # AttributeError: a C library without prlimit
        resource.prlimit(pid, resource.RLIMIT_RTTIME, (_limits(mark)[0], resource.prlimit(pid, resource.RLIMIT_RTTIME)[1]))


def _sessions() -> dict[int, int]:
    """The session of each pid, a zombie's too."""
    found = {}
    for pid in _pids():
        with contextlib.suppress(OSError):
            found[pid] = os.getsid(pid)
    return found


@functools.cache
def _earlier_sessions() -> set[int]:
    """The sessions there were before js's first command."""
    return set(_sessions().values())


def marked(mark: str, leader: int = 0) -> list[int]:
    """The pids of the processes with ``mark`` in their environment or as a limit,
    and of those in the session of ``leader``, a zombie's too. Reading an environment
    is slow, and what a command started is in a session younger than js."""
    import resource

    found, wanted, limits = [], f"/{mark}".encode(), _limits(mark) if mark else ()
    for pid, session in _sessions().items():
        if session == leader:
            found.append(pid)
        elif mark and session not in _earlier_sessions():
            with contextlib.suppress(AttributeError, OSError):
                if resource.prlimit(pid, resource.RLIMIT_RTTIME)[0] in limits:
                    found.append(pid)
                    continue
            # Closed for a program that guards its memory (ssh-agent, gpg-agent).
            with contextlib.suppress(OSError), open(f"/proc/{pid}/environ", "rb") as file:
                if wanted in file.read():
                    found.append(pid)
    return found


def end(find: Callable[[], Iterable[int]]) -> list[int]:
    """SIGKILL the pids ``find`` gives, and those they started meanwhile; all of them."""
    killed: list[int] = []
    while left := set(find()).difference(killed):
        kill_pids(left)
        killed += left
    return killed


@atexit.register
def end_started() -> None:
    """End what is left of every command this process started; a fork of it started none."""
    if _process_mark.startswith(f"{os.getpid()}-") and next(_command_numbers) > 1:
        end(lambda: marked(f"{_process_mark}."))


def kill_pids(pids: Iterable[int]) -> None:
    """SIGKILL each of ``pids``; one that is gone is skipped."""
    for pid in pids:
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGKILL)


def _log_kill(proc: subprocess.Popen, members: list[int]) -> None:
    """Append one line to KILL_LOG_FILE (unset = ~/.js/var/log/kill.log): when,
    which command, the pids hit, and the js calls that led to the kill."""

    path = Path(_settings.live_value("KILL_LOG_FILE") or paths.kill_log_file()).expanduser()
    args = [str(a) for a in (proc.args if isinstance(proc.args, (list, tuple)) else [proc.args])]

    jailed = jail.active()
    if jailed and (guard := jailed.guard_program[-1]) in args:
        args = args[args.index("--", args.index(guard)) + 1:]
    command = shlex.join(args)
    frames = traceback.extract_stack()[:-2][-10:]
    via = " < ".join(f"{Path(f.filename).stem}.{f.name}" for f in reversed(frames))
    line = (f"{time.strftime('%Y-%m-%d %H:%M:%S')} js={os.getpid()} pid={proc.pid} "
            f"session={members} cmd={command[:300]!r} via {via}\n")
    with contextlib.suppress(OSError):
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(line)


def _signal_tree(proc: subprocess.Popen, mark: str = "") -> None:
    """SIGKILL what is left of a child that leads a session: that session, where
    a grandchild with a process group of its own (``timeout``, a job-control
    shell) still is, and what left it, by its ``mark``. Returns without
    waiting for them to die."""
    if killed := end(lambda: marked(mark, proc.pid)):
        _log_kill(proc, killed)


class CappedProcess:
    """A started command and the thread that captures its streams.

    ``wait(timeout)`` blocks up to ``timeout`` seconds and returns the result
    once the process exits, or ``None`` while it is still running — the caller
    decides whether to keep waiting, read a ``stream()``, or ``kill()``.

    The thread reads the pipes from the first byte and sleeps until one has
    more or the process exits. After the exit it goes on until every pipe
    ends, or, when a grandchild keeps one open, for READER_GRACE_S; with
    ``pipe_idle``, until the pipes have been silent for that many seconds.
    """

    def __init__(self, proc: subprocess.Popen, captures: dict[str, _StreamCapture],
                 pipe_idle: float | None, mark: str) -> None:
        self.proc = proc
        self._mark = mark
        self.started = time.monotonic()
        self._captures = captures
        self._pipe_idle = pipe_idle
        self._ended: float | None = None
        self._drained = False
        self._wake = threading.Event()   # the streams are drained, or a waiter is to give up
        self._result: CappedProcessResult | None = None
        self._lock = threading.Lock()
        self._exit = os.pidfd_open(proc.pid)
        self._reader = threading.Thread(target=self._read, daemon=True, name="capped-process")
        self._reader.start()

    @property
    def pid(self) -> int:
        return self.proc.pid

    def running(self) -> bool:
        return self._result is None and self.proc.poll() is None

    def elapsed(self) -> float:
        """Seconds it has run; once it has exited, how long it ran."""
        return (self._ended or time.monotonic()) - self.started

    def stream(self, name: str) -> _StreamCapture:
        """The capture of ``stdout`` or ``stderr``."""
        return self._captures[name]

    def _read(self) -> None:
        pipes = {pipe.fileno(): (pipe, self._captures[name])
                 for name, pipe in (("stdout", self.proc.stdout), ("stderr", self.proc.stderr)) if pipe is not None}
        ready = select.poll()
        for fd in (self._exit, *pipes):
            ready.register(fd, select.POLLIN)
        reading, idle, stop = set(pipes), self._pipe_idle, None
        try:
            while stop is None or reading:
                # Past the stop, what the pipes already hold is still read.
                late = stop is not None and time.monotonic() >= stop
                for fd, _event in ready.poll(None if stop is None else max(0, stop - time.monotonic()) * 1000):
                    if fd == self._exit:
                        ready.unregister(fd)
                        self._ended = time.monotonic()
                        stop = self._ended + (READER_GRACE_S if idle is None else idle)
                        continue
                    chunk = os.read(fd, 65536)
                    if not chunk:
                        ready.unregister(fd)
                        reading.discard(fd)
                        continue
                    pipes[fd][1].feed(chunk)
                    if stop is not None and self._pipe_idle is not None:
                        stop = time.monotonic() + idle
                if late and time.monotonic() >= stop:
                    break
        finally:
            os.close(self._exit)
            for pipe, _capture in pipes.values():
                pipe.close()
            for capture in self._captures.values():
                capture.close()
            self._drained = True
            self._wake.set()

    def _collect(self) -> CappedProcessResult:
        """The result of a process that has exited, once its streams are drained."""
        returncode = self.proc.wait()
        # The reader is at most its grace behind the exit.
        deadline = time.monotonic() + READER_GRACE_S + 0.5
        while not self._drained and (left := deadline - time.monotonic()) > 0:
            self._wake.wait(left)
            if not self._drained:
                self._wake.clear()
        with self._lock:
            if self._result is None:
                stdout, stdout_truncated = self._captures["stdout"].snapshot()
                stderr, stderr_truncated = self._captures["stderr"].snapshot()
                self._result = CappedProcessResult(
                    returncode=returncode, stdout=stdout, stderr=stderr,
                    stdout_truncated=stdout_truncated, stderr_truncated=stderr_truncated,
                )
            return self._result

    def wait(self, timeout: float | None) -> CappedProcessResult | None:
        """The result once it has exited and its streams are drained; None
        when that takes longer than ``timeout`` seconds or `stop_waiting` is
        called. A process that exited in time is waited for past ``timeout``
        while its last output is read, unless ``pipe_idle`` was given."""
        if self._result is None:
            self._wake.wait(timeout)
            if not self._drained:
                self._wake.clear()
                if not self._drained and (self._pipe_idle is not None or self.proc.poll() is None):
                    return None
        return self._collect()

    def stop_waiting(self) -> None:
        """End a ``wait`` blocked on it; the process goes on."""
        self._wake.set()

    def send_kill(self) -> None:
        """Kill the whole tree without waiting; a blocked ``wait`` then
        returns. A process that has exited is not signalled: what it left
        running lives on until js ends, and is waited for no longer than READER_GRACE_S."""
        self._pipe_idle = None
        if self.running():
            _signal_tree(self.proc, self._mark)

    def kill(self) -> CappedProcessResult:
        """`send_kill`, and what was captured before the end."""
        self.send_kill()
        return self._collect()


def start_capped(
    argv: list[str],
    context: Any,
    *,
    cwd: str | None,
    env: dict[str, str] | None = None,
    cap: int,
    extra_ro: tuple[Path, ...] = (),
    stdin: Any = subprocess.DEVNULL,
    spill_prefix: Path | None = None,
    merge_stderr: bool = False,
    pipe_idle: float | None = None,
) -> CappedProcess:
    """Start ``argv`` with both streams captured to at most ``cap`` bytes each.

    Under `js -C` it runs in the jail that ``context``, a tool call's
    ToolContext, gives (`jail.wrap`, with ``extra_ro``), in ``env`` or else in
    what a jailed command gets of js's. A ``context`` of None is a command of
    the operator's or one wrapped already: it runs as it is.

    With ``spill_prefix``, each stream keeps its head and tail in memory and
    goes whole to ``<spill_prefix>-stdout.log`` / ``-stderr.log`` once it
    passes ``cap`` (see ``_StreamCapture``). ``pipe_idle`` drains what its
    descendants still print after it exits (see ``CappedProcess``). What it
    leaves running ends with js (`end_started`).

    The child's stdin is /dev/null, or the open file ``stdin``. js's own stdin is the terminal the input
    line reads; a child holding it (ssh, an interactive shell) would consume
    the operator's keystrokes for as long as it runs.
    """
    if context is not None and jail.active() is not None:
        if env is None:
            env = paranoid.tool_environment(context, context.shell_env_allow)
        argv = jail.wrap(argv, context, cwd=cwd, env=env, extra_ro=extra_ro)
    elif env is None:
        env = paranoid.operator_environment()
    env, mark = with_mark(env)
    proc = jail.start(
        subprocess.Popen, argv,
        stdin=stdin,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT if merge_stderr else subprocess.PIPE,
        bufsize=0,
        cwd=cwd,
        env=env,
        start_new_session=True,
    )
    put_mark(proc.pid, mark)
    captures = {
        name: _StreamCapture(
            cap, None if spill_prefix is None else Path(f"{spill_prefix}-{name}.log"))
        for name in ("stdout", "stderr")
    }
    return CappedProcess(proc, captures, pipe_idle, mark)


def run_capped(
    argv: list[str],
    context: Any,
    *,
    timeout: float,
    cwd: str | None,
    env: dict[str, str] | None = None,
    cap: int,
    extra_ro: tuple[Path, ...] = (),
    stdin: Any = subprocess.DEVNULL,
) -> CappedProcessResult:
    """Run ``argv`` (`start_capped`) to completion. Raises
    ``subprocess.TimeoutExpired`` like ``subprocess.run``, with the whole process
    tree killed and whatever was captured attached. With a ``context`` a
    cancelled turn kills it too."""
    job = start_capped(argv, context, cwd=cwd, env=env, cap=cap, extra_ro=extra_ro, stdin=stdin)
    try:
        with contextlib.nullcontext() if context is None else context.stoppable(job.send_kill):
            result = job.wait(timeout)
    except BaseException:
        job.kill()
        raise
    if result is None:
        killed = job.kill()
        raise subprocess.TimeoutExpired(argv, timeout, output=killed.stdout, stderr=killed.stderr)
    return result


def truncation_marker(cap: int, knob: str = "SHELL_OUTPUT_MAX") -> str:
    return f'[truncated: {knob} ({cap}) reached]'
