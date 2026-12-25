"""The machines JS Mark runs on, which of them is freer, and a run on one.

The one it is started on is ``here``. The others are the owner's setting,
outside git: ``~/.config/jsmark/machines.toml``, a line for each with its
name and the command that runs a command line there:

    tower = "ssh tower"

A run there, or of a commit here, happens in ``~/.cache/jsmark-box`` of that
machine: the benchmark and the js under test are sent, that js gets the
environment its uv.lock names, compiled, and its Rust parts, the run's results come back,
and what was sent is deleted. What later runs need again stays: Python,
packages, Chromium, js's command-line tools, the Rust builds.
"""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import subprocess
import sys
import tarfile
import time
import tomllib
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from . import results

HERE = "here"
BOX = ".cache/jsmark-box"
ANSWER_S = 5
# What js and its Rust build run from tools/bin.
TOOLS = ("aria2c", "ast-grep", "bat", "fd", "fzf", "just", "obscura", "obscura-worker", "rg", "uv")
PROBE = f"""cat /proc/loadavg
nproc
pgrep -fc -- '-m jsmark[.](model|child) '
sed -n 's/^model name[^:]*: //p' /proc/cpuinfo | head -n 1
cat {BOX}/bin/.stamp 2>/dev/null
"""
GO = """set -eu
box="$HOME/{box}" run="$HOME/{box}/runs/{run}"
trap 'rm -rf "$run"' EXIT
trap 'exit 130' HUP INT TERM
export PATH="$box/bin:$PATH" LANG=C.UTF-8 JSMARK_WORK="$run/work" PLAYWRIGHT_BROWSERS_PATH="$box/browsers"
export UV_CACHE_DIR="$box/uv-cache" UV_PYTHON_INSTALL_DIR="$box/python" UV_PYTHON_PREFERENCE=only-managed
cd "$run/js"
mkdir -p tools "$box/rust"
ln -sfn "$box/bin" tools/bin
ln -sfn "$box/rust" rust/target
# compiled as an installed js is: the js under test writes no .pyc, and would compile itself at every start
{{ uv sync -q --frozen --compile-bytecode --python {python} --extra kernel --extra vision --extra browser &&
  .venv/bin/python -m compileall -qq -j 0 js &&
  {{ .venv/bin/python -m compileall -qq -j 0 -x /test/ "$(.venv/bin/python -c 'import os; print(os.path.dirname(os.__file__))')" || true; }} &&
  .venv/bin/python -m playwright install chromium &&
  CARGO_HOME="$box/cargo" XDG_DATA_HOME="$box/share" just rust-build
}} > "$run/setup.log" 2>&1 </dev/null || {{ tail -n 20 "$run/setup.log" >&2; exit 1; }}
ended=0
nice -n 5 .venv/bin/python "$run/bench/jsmark/run.py" --tied --js-root "$run/js" {args} >/dev/null || ended=$?
tar -C "$run/bench/jsmark/results" --exclude='./*/work' -czf - .
exit $ended
"""


@dataclass(frozen=True)
class Machine:
    name: str
    command: tuple[str, ...]
    load: float                # the load average for each thread
    running: int               # processes of a JS Mark running there now
    cpu: str
    tools: str                 # which of js's tools its box has (`_stamp`)

    def busy(self) -> str:
        return f"{self.load:.2f}" + (" and a JS Mark running" if self.running else "")


def listed() -> dict[str, tuple[str, ...]]:
    """Every machine's name and the words that run a command on it."""
    config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "jsmark" / "machines.toml"
    others = tomllib.loads(config.read_text(encoding="utf-8")) if config.is_file() else {}
    return {HERE: (), **{name: tuple(shlex.split(command)) for name, command in others.items()}}


def ask(name: str, command: tuple[str, ...]) -> Machine | None:
    """How busy a machine is now; None when it does not answer in ANSWER_S."""
    try:
        done = subprocess.run([*command, "sh", "-s"], input=PROBE, capture_output=True, text=True, cwd=Path.home(),
                              timeout=ANSWER_S, check=False)
        average, threads, running, model, *stamp = done.stdout.splitlines()
        return Machine(name, command, float(average.split()[0]) / int(threads), int(running),
                       results.cpu_name(model), "".join(stamp))
    except (subprocess.TimeoutExpired, OSError, ValueError):
        return None


def freer(machines: list[Machine]) -> Machine:
    """The machine with no JS Mark running and the lowest load for its size."""
    return min(machines, key=lambda m: (m.running > 0, m.load))


def pick(on: str | None = None) -> Machine:
    """The machine named ``on``, else the freer one; says which and why."""
    names = listed()
    if on is not None and on not in names:
        raise SystemExit(f"jsmark: no machine {on!r} in machines.toml (known: {', '.join(names)})")
    asked = {on: names[on]} if on is not None else names
    with ThreadPoolExecutor() as pool:
        found = dict(zip(asked, pool.map(lambda item: ask(*item), asked.items()), strict=True))
    for name, machine in found.items():
        if machine is None:
            say(f"{name} did not answer in {ANSWER_S} s" + ("" if on else ", skipped"))
    answered = [machine for machine in found.values() if machine is not None]
    if not answered:
        raise SystemExit(2)
    best = freer(answered)
    if len(names) > 1:
        rest = "".join(f", {m.name} {m.busy()}" for m in answered if m is not best)
        say(f"running {'here' if best.name == HERE else 'on ' + best.name}: load for each thread {best.busy()}{rest}")
    return best


def say(text: str) -> None:
    print(f"jsmark: {text}", file=sys.stderr, flush=True)


# ------------------------------------------------------------------ a run in a box

def _tools(root: Path) -> list[Path]:
    return [path for name in TOOLS if (path := root / "tools" / "bin" / name).is_file()]


def _stamp(tools: list[Path]) -> str:
    said = "".join(f"{p.name} {p.stat().st_size} {p.stat().st_mtime_ns}\n" for p in tools)
    return hashlib.sha256(said.encode()).hexdigest()[:16]


def _tree(root: Path, commit: str | None, archive: tarfile.TarFile, prefix: str) -> None:
    """The js under test into ``archive``: ``commit`` as git has it, or the
    checkout as it is now, uncommitted changes and new files included."""
    if commit is None:
        for name in _git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard").split("\0"):
            if name and os.path.lexists(root / name):
                archive.add(root / name, prefix + name, recursive=False, filter=_nobody)
        return
    git = subprocess.Popen(["git", "-C", str(root), "archive", commit], stdout=subprocess.PIPE)
    with tarfile.open(fileobj=git.stdout, mode="r|") as tree:
        for member in tree:
            content = tree.extractfile(member) if member.isreg() else None
            member.name = prefix + member.name
            archive.addfile(member, content)
    if git.wait() != 0:
        raise SystemExit(f"jsmark: git archive {commit} failed")


def _git(root: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, check=True).stdout


def _nobody(member: tarfile.TarInfo) -> tarfile.TarInfo:
    member.uid = member.gid = 0
    member.uname = member.gname = ""
    return member


def _texts(run: str, commit: dict, bench: dict, python: str, args: list[str]) -> Iterator[tuple[str, str]]:
    yield f"{run}/go.sh", GO.format(box=BOX, run=run.rsplit("/", 1)[1], python=python, args=shlex.join(args))
    yield f"{run}/js/{results.COMMIT_FILE}", json.dumps(commit)
    yield f"{run}/bench/jsmark/{results.COMMIT_FILE}", json.dumps(bench)


def run(machine: Machine, root: Path, commit: str | None, args: list[str]) -> Path:
    """Measure the js of ``root`` (at ``commit``) on ``machine`` with
    run.py's ``args``; the run's directory, in this checkout's results."""
    import io

    name = f"{BOX}/runs/{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
    python = (results.load_baseline(machine.cpu).get("machine") or results.machine())["python"]
    tools = _tools(results.REPO)
    unpack = subprocess.Popen([*machine.command, "tar", "-xzf", "-"], stdin=subprocess.PIPE, cwd=Path.home())
    with tarfile.open(fileobj=unpack.stdin, mode="w|gz", compresslevel=1) as archive:
        texts = list(_texts(name, results.commit_of(root, commit), results.commit_of(results.HERE), python, args))
        if _stamp(tools) != machine.tools:
            for tool in tools:
                archive.add(tool.resolve(), f"{BOX}/bin/{tool.name}", filter=_nobody)
            texts.append((f"{BOX}/bin/.stamp", _stamp(tools) + "\n"))
        _tree(root, commit, archive, f"{name}/js/")
        for part in ("run.py", "jsmark", "baselines"):
            archive.add(results.HERE / part, f"{name}/bench/jsmark/{part}",
                        filter=lambda m: None if m.name.endswith("__pycache__") else _nobody(m))
        for path, text in texts:
            member = tarfile.TarInfo(path)
            member.size = len(text.encode())
            archive.addfile(member, io.BytesIO(text.encode()))
    unpack.stdin.close()
    if unpack.wait() != 0:
        raise SystemExit(f"jsmark: could not send the run to {machine.name}")
    # its stdin stays open while it runs: `run.py --tied` stops when it closes
    going = subprocess.Popen([*machine.command, "sh", f"{name}/go.sh"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             cwd=Path.home())
    results.RESULTS.mkdir(parents=True, exist_ok=True)
    try:
        with tarfile.open(fileobj=going.stdout, mode="r|gz") as came:
            names = []
            for member in came:
                came.extract(member, results.RESULTS, filter="data")
                names.append(member.name)
    except tarfile.ReadError:
        names = []
    came_back = next((results.RESULTS / name for name in names if name.endswith("/rig.jsonl")), None)
    if going.wait() != 0 or came_back is None:
        raise SystemExit(f"jsmark: the run failed ({'here' if machine.name == HERE else 'on ' + machine.name})"
                         + (f"; its log: {came_back}" if came_back else ""))
    return came_back.parent
