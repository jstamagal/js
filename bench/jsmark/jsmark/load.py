"""How much of the machine other programs used while the benchmark ran.

The load average cannot say it: the benchmark is most of it. `Meter` takes
the CPU time the whole machine spent (/proc/stat) and leaves out what this
process and what it started used, each run apart. A run is noisy when others
took more than NOISY of the machine's CPU time. `run.measure` takes a noisy
run again, up to as many times as it was to run, and keeps the quietest.
"""

from __future__ import annotations

import os
from pathlib import Path

NOISY = 0.10
TICKS = os.sysconf("SC_CLK_TCK")


def machine_seconds() -> tuple[float, float]:
    """(CPU time spent, CPU time there was) on every thread since boot."""
    user, nice, system, idle, iowait, irq, softirq, steal = map(
        int, Path("/proc/stat").read_text().split("\n", 1)[0].split()[1:9])
    busy = user + nice + system + irq + softirq + steal
    return busy / TICKS, (busy + idle + iowait) / TICKS


def process_seconds(pid: int) -> float:
    """The CPU time of a running process and the children it waited for."""
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    except OSError:
        return 0.0
    return sum(map(int, fields[11:15])) / TICKS


class Meter:
    """The share of the machine others used, run by run. ``services`` are the
    pids that stay up over the runs; everything else a run starts has ended,
    and is in this process's children's time, by the time it is read."""

    def __init__(self, services: list[int]) -> None:
        self.services = services
        self.last = self._read()

    def _read(self) -> tuple[float, float]:
        busy, total = machine_seconds()
        own = sum(os.times()[:4]) + sum(map(process_seconds, self.services))
        return busy - own, total

    def share(self) -> float:
        """The run that just ended: since the last one, or since the start."""
        now = self._read()
        others, total = max(0.0, now[0] - self.last[0]), now[1] - self.last[1]
        self.last = now
        return others / total if total else 0.0


def quietest(shares: list[float], count: int) -> list[int]:
    """Which ``count`` of the runs others took ``shares`` of, in the order they ran."""
    return sorted(sorted(range(len(shares)), key=shares.__getitem__)[:count])


def summary(runs: dict[str, list[float]]) -> dict:
    """What a result keeps: the highest share of any run, whether that is noisy, and each mark's runs."""
    highest = max((share for shares in runs.values() for share in shares), default=0.0)
    return {"highest": highest, "noisy": highest > NOISY, "runs": runs}
