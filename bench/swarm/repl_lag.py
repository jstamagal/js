"""REPL lag bench: keystroke-to-echo latency of a real `js` REPL while its
subagents stream.

    uv run python bench/swarm/repl_lag.py                  # N = 0, 8, 16
    uv run python bench/swarm/repl_lag.py --fan-out 0,16 --seconds 30
    uv run python bench/swarm/repl_lag.py --js-root ~/js/.wt/other   # another checkout's js

For each N it starts ``fake_llm.py --fan-out N`` (its own process, so nothing
the model does is charged to js) and a `js` REPL in a pseudo-terminal pointed
at it, in a fresh home. For N > 0 it types one line; the main agent answers
with one `task` call of N workers, and the bench waits until every worker has
sent its first request. Each worker then streams long markdown replies
through ``--steps`` tool rounds. With N = 0 nothing runs: the REPL sits idle.

Then it types one character every ``--interval`` seconds at the prompt for
``--seconds``, without pressing Enter, and times each from its write to the
pty until its bytes come back on the terminal (the echo). Every character in
a run of ``ALPHABET_RUN`` is unique, and runs alternate between Greek and
Cyrillic letters, which nothing else js draws uses, so an echo is never
mistaken for other output. After each run the line is cleared with
backspaces (not timed).

Settings for the run come from env: every worker runs at once
(SUBAGENT_WORKERS_MAX = N, no tree cap), on the main agent's model
(SUBAGENT_INHERIT_MODEL), with no observer. A run whose workers ended before
the typing did says so: then the later keystrokes timed an idle REPL. The load
column is the machine's 1-minute load average as the run ended; other work on
the machine shows in the numbers.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import pty
import select
import shutil
import signal
import statistics
import struct
import subprocess
import sys
import tempfile
import termios
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from fake_llm import WORKER_MARK  # noqa: E402

ALPHABETS = ("αβγδεζηθικλμνξοπρστυφχψω", "абвгдежзийклмнопрстуфхцч")
ALPHABET_RUN = 24


def _pct(values: list[float], q: float) -> float:
    values = sorted(values)
    return values[min(len(values) - 1, int(round(q * (len(values) - 1))))]


class Terminal:
    """A js REPL on a pty, with every byte it draws kept and time-stamped."""

    def __init__(self, cmd: list[str], env: dict[str, str], cwd: Path, rows: int, cols: int) -> None:
        self.master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
        self.proc = subprocess.Popen(cmd, stdin=slave, stdout=slave, stderr=slave, env=env, cwd=cwd,
                                     start_new_session=True)
        os.close(slave)
        self.drawn = bytearray()
        self.ends: list[int] = []  # offset just past each read chunk
        self.times: list[float] = []  # when that chunk was read

    def pump(self, timeout: float) -> bool:
        """Read what the REPL draws for up to ``timeout`` s; False once it is gone."""
        ready, _, _ = select.select([self.master], [], [], max(0.0, timeout))
        if not ready:
            return self.proc.poll() is None
        try:
            chunk = os.read(self.master, 65536)
        except OSError:
            return False
        if not chunk:
            return False
        now = time.monotonic()
        self.drawn.extend(chunk)
        self.ends.append(len(self.drawn))
        self.times.append(now)
        return True

    def pump_until(self, done, timeout: float, what: str) -> None:
        end = time.monotonic() + timeout
        while not done():
            if time.monotonic() > end:
                raise TimeoutError(f"no {what} within {timeout:.0f}s")
            if not self.pump(0.05):
                raise RuntimeError(f"the REPL exited (code {self.proc.poll()}) before {what}")

    def quiet(self, seconds: float, timeout: float) -> None:
        """Until nothing is drawn for ``seconds``."""
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            last = len(self.drawn)
            stop = time.monotonic() + seconds
            while time.monotonic() < stop:
                self.pump(stop - time.monotonic())
            if len(self.drawn) == last:
                return

    def type(self, text: str) -> int:
        """Write ``text``; the offset of the screen bytes at that moment."""
        os.write(self.master, text.encode())
        return len(self.drawn)

    def seen_at(self, needle: bytes, start: int) -> float | None:
        """When ``needle`` was first drawn at or after ``start``."""
        at = self.drawn.find(needle, start)
        if at < 0:
            return None
        last = at + len(needle)
        lo, hi = 0, len(self.ends) - 1
        while lo < hi:  # the first chunk whose end covers the needle's last byte
            mid = (lo + hi) // 2
            if self.ends[mid] >= last:
                hi = mid
            else:
                lo = mid + 1
        return self.times[lo]

    def stop(self) -> None:
        if self.proc.poll() is None:
            for sig, wait in ((signal.SIGTERM, 5), (signal.SIGKILL, 5)):
                try:
                    os.killpg(self.proc.pid, sig)
                except ProcessLookupError:
                    break
                try:
                    self.proc.wait(timeout=wait)
                    break
                except subprocess.TimeoutExpired:
                    continue
        os.close(self.master)


def _requests(log: Path) -> list[dict]:
    if not log.exists():
        return []
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line.strip()]


def run_one(n: int, args: argparse.Namespace, work: Path) -> dict:
    run = work / f"n{n:02d}"
    (run / "home").mkdir(parents=True)
    (run / "cwd").mkdir()
    log = run / "requests.jsonl"
    arrivals = run / "arrivals.jsonl"
    model = subprocess.Popen(
        [sys.executable, str(HERE / "fake_llm.py"), "--port", "0", "--tokens-per-second", str(args.tps),
         "--reply-tokens", str(args.reply_tokens), "--steps", str(args.steps), "--fan-out", str(n),
         "--fan-out-agent", args.agent, "--read-path", str(Path(args.read_path).resolve()), "--log", str(log),
         "--arrivals", str(arrivals)],
        stdout=subprocess.PIPE, text=True)
    port = int(model.stdout.readline())
    env = {k: v for k, v in os.environ.items() if not k.startswith("JS_")}
    env.update({"JS_HOME": str(run / "home"), "JS_BASE_URL": f"http://127.0.0.1:{port}/v1",
                "JS_API_KEY": "bench", "JS_MODEL": "fake", "TERM": "xterm-256color",
                "JS_MODEL_CATALOG_AUTO_REFRESH": "off", "JS_SUBAGENT_INHERIT_MODEL": "on",
                "JS_SUBAGENT_WORKERS_MAX": str(max(1, n)), "JS_SUBAGENT_TREE_MAX": "0", "JS_OBSERVER": "off"})
    env.pop("NO_COLOR", None)
    if args.js_root:
        env["PYTHONPATH"] = str(Path(args.js_root).resolve())
    term = Terminal([sys.executable, "-m", "js", "-m", "fake"], env, run / "cwd", args.rows, args.cols)
    try:
        term.pump_until(lambda: b"/help" in term.drawn or b"Model:" in term.drawn, 60, "start banner")
        term.quiet(1.0, 30)
        end = time.monotonic() + args.warmup
        while time.monotonic() < end:
            term.pump(end - time.monotonic())
        if n:
            term.type("fan out the lag bench\r")

            def started() -> bool:
                return len({r["agent"] for r in _requests(arrivals) if r["agent"].startswith(WORKER_MARK)}) >= n

            term.pump_until(started, 120, f"first request of all {n} workers")
        # Keystrokes: (written at, screen offset then, bytes to see).
        keys: list[tuple[float, int, bytes]] = []
        began = time.monotonic()
        due = began
        count = int(args.seconds / args.interval)
        for i in range(count):
            while (wait := due - time.monotonic()) > 0:
                term.pump(wait)
            run_no, at = divmod(i, ALPHABET_RUN)
            if i and at == 0:
                term.type("\x7f" * ALPHABET_RUN)
            char = ALPHABETS[run_no % len(ALPHABETS)][at]
            offset = term.type(char)
            keys.append((time.monotonic(), offset, char.encode()))
            due += args.interval
        # Workers still running when the typing ended: fewer than every
        # reply of theirs (--steps tool rounds, then the answer) has ended.
        done = {}
        for r in _requests(log):
            if r["agent"].startswith(WORKER_MARK):
                done[r["agent"]] = done.get(r["agent"], 0) + 1
        running = None if not n else n - sum(1 for c in done.values() if c > args.steps)
        # The last echoes: wait for them as long as the slowest could take.
        end = time.monotonic() + args.settle
        while time.monotonic() < end and term.seen_at(keys[-1][2], keys[-1][1]) is None:
            term.pump(0.05)
        lat, later, missing = [], [], 0
        for written, offset, needle in keys:
            seen = term.seen_at(needle, offset)
            if seen is None:
                missing += 1
            else:
                lat.append(1000 * (seen - written))
                if written - began >= args.launch:
                    later.append(lat[-1])
        return {"n": n, "keys": len(keys), "echoed": len(lat), "missing": missing,
                "p50_ms": round(statistics.median(lat), 1) if lat else None,
                "p95_ms": round(_pct(lat, 0.95), 1) if lat else None,
                "max_ms": round(max(lat), 1) if lat else None,
                "later_p95_ms": round(_pct(later, 0.95), 1) if later else None,
                "later_max_ms": round(max(later), 1) if later else None,
                "typing_s": round(keys[-1][0] - began, 1), "workers_running_at_end": running,
                "load1": round(os.getloadavg()[0], 1)}
    finally:
        term.stop()
        model.terminate()
        model.wait()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--fan-out", default="0,8,16", help="comma-separated worker counts, one run each")
    ap.add_argument("--seconds", type=float, default=20.0, help="how long to type in each run")
    ap.add_argument("--interval", type=float, default=0.1, help="seconds between keystrokes")
    ap.add_argument("--warmup", type=float, default=3.0, help="seconds to let the REPL settle after start")
    ap.add_argument("--settle", type=float, default=10.0, help="most seconds to wait for the last echo")
    ap.add_argument("--tps", type=float, default=80.0, help="fake model tokens per second per stream")
    ap.add_argument("--reply-tokens", type=int, default=400, help="tokens in each worker reply")
    ap.add_argument("--steps", type=int, default=4, help="tool rounds per worker")
    ap.add_argument("--agent", default="reader", help="the agent the workers run")
    ap.add_argument("--read-path", default=str(HERE / "fake_llm.py"), help="the file the workers read")
    ap.add_argument("--launch", type=float, default=4.0,
                    help="the first seconds of typing, while the workers start; the `later` columns leave them out")
    ap.add_argument("--rows", type=int, default=40)
    ap.add_argument("--cols", type=int, default=120)
    ap.add_argument("--js-root", default="", help="run the js in this checkout")
    ap.add_argument("--work", default="", help="keep each run's home and request log here")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    work = Path(args.work) if args.work else Path(tempfile.mkdtemp(prefix="js-repllag-"))
    work.mkdir(parents=True, exist_ok=True)
    results = []
    try:
        for n in (int(x) for x in args.fan_out.split(",") if x.strip()):
            result = run_one(n, args, work)
            results.append(result)
            if args.json:
                print(json.dumps(result), flush=True)
    finally:
        if not args.work:
            shutil.rmtree(work, ignore_errors=True)
    if not args.json:
        print(f"{'N':>3}  {'p50 ms':>8}  {'p95 ms':>8}  {'max ms':>8}  {'later p95':>9}  {'later max':>9}  {'echoed':>9}  {'load':>5}")
        for r in results:
            print(f"{r['n']:>3}  {r['p50_ms']:>8}  {r['p95_ms']:>8}  {r['max_ms']:>8}  "
                  f"{r['later_p95_ms'] or '-':>9}  {r['later_max_ms'] or '-':>9}  "
                  f"{r['echoed']:>4}/{r['keys']:<4}  {r['load1']:>5}")
        for r in results:
            if r["workers_running_at_end"] is not None and r["workers_running_at_end"] < r["n"]:
                print(f"N={r['n']}: only {r['workers_running_at_end']} of {r['n']} workers were still running "
                      "when the typing ended; raise --reply-tokens or --steps")
        if args.work:
            print(f"work: {work}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
