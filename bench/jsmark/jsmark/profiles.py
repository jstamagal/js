"""Machine profiles: the condition dials a whole run is taken under.

A profile sets cores, CPU quota, disk throughput, the renderer and the
terminal size. Two ship: ``full`` (the machine as it is) and ``lowend`` (one
core at 50% quota, disk at 5 MB/s, software rendering).

CPU and disk go through a transient systemd scope around each js process
(``systemd-run --user --scope``): ``AllowedCPUs`` for the cores,
``CPUQuota`` for the quota, ``IOReadBandwidthMax``/``IOWriteBandwidthMax`` on
the block device the run's work directory is on. Everything js starts is in
the scope with it. js gets the highest-numbered cores; the runner, the
scripted model and the stand-in services stay off them. The renderer is the
eval terminal's compositor renderer (``--render``); the pty backend draws
nothing, so it has no renderer to set. ``probe`` says which dials work on
this box.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path


@dataclass(frozen=True)
class Profile:
    name: str
    cores: int = 0             # 0: all
    quota: int = 0             # percent of one core; 0: none
    disk_mbps: float = 0.0     # 0: no limit
    renderer: str = "gpu"      # gpu or software
    cols: int = 200
    rows: int = 60

    def describe(self) -> str:
        parts = ["all cores" if not self.cores else f"{self.cores} core{'s' if self.cores > 1 else ''}"]
        if self.quota:
            parts.append(f"{self.quota}% CPU quota")
        parts.append(f"disk {self.disk_mbps:g} MB/s" if self.disk_mbps else "disk unlimited")
        parts.append(f"{self.renderer} rendering")
        parts.append(f"{self.cols}x{self.rows}")
        return ", ".join(parts)

    def as_dict(self) -> dict:
        return asdict(self)


PROFILES = {
    "full": Profile("full"),
    "lowend": Profile("lowend", cores=1, quota=50, disk_mbps=5, renderer="software"),
}


def cores() -> list[int]:
    return sorted(os.sched_getaffinity(0))


def js_cores(profile: Profile) -> list[int]:
    every = cores()
    return every if not profile.cores else every[-profile.cores:]


def bench_cores(profile: Profile) -> list[int]:
    """Where the runner and its services run: off js's cores when js is limited."""
    if not profile.cores:
        return cores()
    mine = set(js_cores(profile))
    return [c for c in cores() if c not in mine] or cores()


def disk_of(path: Path) -> str | None:
    """The whole block device holding ``path`` (``/dev/nvme0n1``), or None
    for a filesystem with no block device (tmpfs)."""
    found = subprocess.run(["findmnt", "-no", "SOURCE", "-T", str(path)], capture_output=True, text=True,
                           check=False).stdout.strip()
    source = found.split("[", 1)[0]
    if not source.startswith("/dev/"):
        return None
    name = Path(os.path.realpath(source)).name
    block = Path("/sys/class/block") / name
    if (block / "partition").exists():
        name = Path(os.path.realpath(block)).parent.name
    return f"/dev/{name}"


def limits(profile: Profile) -> bool:
    return bool(profile.cores or profile.quota or profile.disk_mbps)


def scope(profile: Profile, disk_path: Path) -> list[str]:
    """The command words that put a process in ``profile``'s scope; empty
    for a profile that limits nothing."""
    if not limits(profile):
        return []
    props: list[str] = []
    if profile.cores:
        props += ["-p", "AllowedCPUs=" + ",".join(map(str, js_cores(profile)))]
    if profile.quota:
        props += ["-p", f"CPUQuota={profile.quota}%"]
    if profile.disk_mbps:
        device = disk_of(disk_path)
        if device is None:
            raise RuntimeError(f"{disk_path} is on no block device, so its disk cannot be limited")
        rate = str(int(profile.disk_mbps * 1_000_000))
        props += ["-p", f"IOReadBandwidthMax={device} {rate}", "-p", f"IOWriteBandwidthMax={device} {rate}"]
    return ["systemd-run", "--user", "--scope", "-q", "--collect", *props, "--"]


def scope_env(env: dict) -> dict:
    """``env`` with what ``systemd-run --user`` needs to reach the user manager."""
    out = dict(env)
    out.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    if "DBUS_SESSION_BUS_ADDRESS" in os.environ:
        out.setdefault("DBUS_SESSION_BUS_ADDRESS", os.environ["DBUS_SESSION_BUS_ADDRESS"])
    return out


def probe(disk_path: Path) -> dict[str, str]:
    """Which dials work on this box, each tried in a scope of its own: ``ok``,
    or why not. The renderer and terminal size are the terminal's."""
    out: dict[str, str] = {}
    if shutil.which("systemd-run") is None:
        return {name: "no systemd-run" for name in ("cores", "quota", "disk")}
    tests = {
        "cores": (Profile("probe", cores=1), "cpuset.cpus.effective",
                  lambda text, p=Profile("probe", cores=1): text == ",".join(map(str, js_cores(p)))),
        "quota": (Profile("probe", quota=50), "cpu.max", lambda text: text.startswith("50000")),
        "disk": (Profile("probe", disk_mbps=5), "io.max", lambda text: "rbps=5000000" in text),
    }
    for name, (profile, control, holds) in tests.items():
        try:
            prefix = scope(profile, disk_path)
        except RuntimeError as exc:
            out[name] = str(exc)
            continue
        script = f"cat /sys/fs/cgroup$(cut -d: -f3 /proc/self/cgroup)/{control}"
        try:
            done = subprocess.run([*prefix, "sh", "-c", script], capture_output=True, text=True, check=False,
                                  env=scope_env(dict(os.environ)), timeout=20)
        except subprocess.TimeoutExpired:
            out[name] = "systemd-run timed out"
            continue
        text = done.stdout.strip()
        out[name] = "ok" if done.returncode == 0 and holds(text) else (done.stderr.strip() or text or "no effect")[:200]
    out["renderer"] = "eval terminal only (--render gpu or pixman); the pty backend draws nothing"
    out["terminal size"] = "ok (the pty and the eval terminal both take a size)"
    return out
