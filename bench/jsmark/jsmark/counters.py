"""CPU work, counted: the user-mode instructions and cycles of js, its
threads and the programs it starts (perf_event_open, which a user may call on
their own processes at perf_event_paranoid 2)."""

from __future__ import annotations

import ctypes
import os
import struct
import time
from collections.abc import Callable

_PERF_EVENT_OPEN = 298                       # x86-64
_INSTRUCTIONS, _CYCLES = 1, 0
_DISABLED, _INHERIT, _USER_ONLY, _ON_EXEC = 1 << 0, 1 << 1, 1 << 5 | 1 << 6, 1 << 12
_CLOSE_ON_EXEC = 8
SETTLE_MS, SETTLE_S = 100, 1.0
RESTING = 1_000_000                          # instructions in SETTLE_MS: js at its prompt needs fewer
_LIBC = ctypes.CDLL(None, use_errno=True)


def _open(event: int, flags: int) -> int:
    attr = struct.pack("IIQQQQQ", 0, 120, event, 0, 0, 0, flags).ljust(120, b"\0")
    fd = _LIBC.syscall(_PERF_EVENT_OPEN, attr, 0, -1, -1, _CLOSE_ON_EXEC)
    if fd < 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))
    return fd


class Counter:
    """Counts from the calling thread on: that thread and all it starts
    (``Counter()``), or only the programs it starts, each from its first
    instruction (``Counter(started=True)``)."""

    def __init__(self, *, started: bool = False) -> None:
        flags = _INHERIT | _USER_ONLY | (_DISABLED | _ON_EXEC if started else 0)
        self.fds = [_open(event, flags) for event in (_INSTRUCTIONS, _CYCLES)]

    def read(self) -> tuple[int, int]:
        ins, cyc = (struct.unpack("q", os.read(fd, 8))[0] for fd in self.fds)
        return ins, cyc

    def settled(self, quiet: Callable[[float, float], object]) -> tuple[int, int]:
        """The count once js has nothing left to do: ``quiet(ms, seconds)``
        waits for its output to stop, and what it does after its last output
        counts too. A js that never rests is read after SETTLE_S."""
        deadline = time.monotonic() + SETTLE_S
        now = self.read()
        while True:
            quiet(SETTLE_MS, SETTLE_S)
            last, now = now, self.read()
            if now[0] - last[0] < RESTING or time.monotonic() > deadline:
                return now

    def close(self) -> None:
        while self.fds:
            os.close(self.fds.pop())

    def __enter__(self) -> Counter:
        return self

    def __exit__(self, *exc) -> None:
        self.close()


def row(case_id: str, ms: float, since: tuple[int, int], until: tuple[int, int]) -> dict:
    return {"id": case_id, "ms": round(ms, 4), "ins": until[0] - since[0], "cyc": until[1] - since[1]}


def unavailable() -> str:
    """Why nothing can be counted here ("" when it can)."""
    try:
        with Counter() as counter:
            return "" if counter.read()[0] else "the counter stays at 0"
    except OSError as exc:
        return str(exc)
