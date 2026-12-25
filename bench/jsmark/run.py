"""JS Mark: the js benchmark (docs/jsmark.md).

    just jsmark                                   # every mark, on the freer machine
    just jsmark --on here                         # on this one, or on one named in machines.toml
    just jsmark --mark tool                       # one mark
    just jsmark --test tool.read --target 400     # one test; exit 0 only when it scores 400 or more
    just jsmark --profile lowend                  # one core at 50%, disk at 5 MB/s, software rendering
    just jsmark --commit c7af0c28                 # the js of another commit
    just jsmark --commit B --against A            # run A, then B on one machine, and compare them
    just jsmark --save before                     # keep this run's scorecard under a name
    just jsmark --compare before                  # compare this run against a saved one, or a run
    just jsmark --record-baseline                 # time the js 100 stands for on this CPU
    just jsmark --list                            # what each mark has: tests and case counts
    just jsmark --probe                           # which profile dials work on this box
    just jsmark --mark tool --counts FILE         # instructions, not time (counts.py compares two)

Every run leaves bench/jsmark/results/<run-id>/ here (rig.jsonl, scorecard.json,
scorecard.txt, the raw runs), wherever it ran. A run of every mark on a commit
adds its line to bench/jsmark/scores.md. Nothing reads or writes the operator's
js home: each js process gets a home the benchmark builds.
"""

from __future__ import annotations

import argparse
import compileall
import contextlib
import datetime as _dt
import json
import math
import os
import shutil
import signal
import subprocess
import sys
import sysconfig
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from jsmark import (  # noqa: E402
    cases as case_mod,  # noqa: E402
    counters,
    data,
    homes,
    load,
    machines,
    profiles,
    report,
    results,
    score,
)

REPO = results.REPO
COUNTS = "counts.jsonl"                 # in the results of a run that counts instructions
IN_PROCESS = ("tool", "prompt", "agent")
CHILD_TIMEOUT_S = 1800


@dataclass
class Bench:
    """What every mark's runner is given."""

    js_root: Path
    python: str
    profile: profiles.Profile
    run_dir: Path
    log: results.RunLog
    tests: list[str]
    backend: str = "pty"
    services: dict = field(default_factory=dict)
    conditions: tuple[str, ...] = score.CONDITIONS
    counting: bool = False                              # `--counts`: two samples a case, and what each cost js
    counts: list[dict] = field(default_factory=list)

    @property
    def work_root(self) -> Path:
        """Where js runs: outside this checkout (results.work_root), so the
        js under test finds no project above the bench's own directories."""
        return results.work_root(self.run_dir)

    def work(self, mark: str, run: int) -> Path:
        path = self.work_root / mark / str(run)
        path.mkdir(parents=True, exist_ok=True)
        return path

    def scoped(self, argv: list[str]) -> list[str]:
        return [*profiles.scope(self.profile, self.work_root), *argv]

    def env(self, home: Path, user: Path, **extra: str) -> dict[str, str]:
        env = homes.child_env(self.js_root, home, user, self.services.get("model_port", 0), extra)
        return profiles.scope_env(env) if profiles.limits(self.profile) else env


# ------------------------------------------------------------------ js under test

def make_ready(root: Path) -> None:
    """What a new worktree lacks and an installed js has: js-term, which the
    terminal tools run, and js and its packages compiled (the js under test writes no .pyc)."""
    for path in (root / "js", HERE / "jsmark", sysconfig.get_path("purelib")):
        compileall.compile_dir(path, quiet=2, workers=0)
    if (root / "rust/term/Cargo.toml").is_file() and not (root / "rust/target/release/js-term").is_file():
        subprocess.run(["just", "rust-build"], cwd=root, stdout=sys.stderr, check=True)


# ------------------------------------------------------------------ services

def start_services(bench: Bench, marks: list[str]) -> list[subprocess.Popen]:
    """The stand-in web service and the scripted model, outside the
    profile's scope and on the cores js does not get."""
    procs = []
    pin = ["taskset", "-c", ",".join(map(str, profiles.bench_cores(bench.profile)))] if bench.profile.cores else []
    env = {**os.environ, "PYTHONPATH": str(HERE)}
    if "tool" in marks:
        ws = data.workspace(bench.work_root / "tool" / "ws")
        proc = subprocess.Popen([*pin, sys.executable, "-m", "jsmark.standins", "http", str(ws)],
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, env=env)
        bench.services["http_port"] = int(proc.stdout.readline())
        procs.append(proc)
    if any(m in marks for m in ("cli", "agent")):
        log = bench.run_dir / "model.jsonl"
        proc = subprocess.Popen([*pin, sys.executable, "-m", "jsmark.model", "--log", str(log)],
                                stdout=subprocess.PIPE, stderr=open(bench.run_dir / "model.err", "w"),  # noqa: SIM115
                                text=True, env=env)
        bench.services["model_port"] = int(proc.stdout.readline())
        bench.services["model_log"] = log
        procs.append(proc)
    return procs


# ------------------------------------------------------------------ marks

def run_child(bench: Bench, mark: str, run: int, *, listing: bool = False) -> list[dict]:
    """One run of an in-process mark in a child of the js under test."""
    work = bench.work(mark, 0 if mark == "tool" else run)
    home = homes.make_home(work / f"home-{run}")
    user = homes.user_home(work / f"user-{run}")
    out = bench.run_dir / "runs" / f"{mark}-{'list' if listing else run}.jsonl"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.unlink(missing_ok=True)
    argv = [bench.python, "-m", "jsmark.child", mark, "--work", str(work), "--out", str(out)]
    argv += [f"--test={t}" for t in bench.tests]
    if listing:
        argv.append("--list")
    if bench.counting:
        argv.append("--counts")
    extra = {"JSMARK_HTTP_PORT": str(bench.services["http_port"])} if "http_port" in bench.services else {}
    if "model_log" in bench.services:
        extra["JSMARK_MODEL_LOG"] = str(bench.services["model_log"])
    stderr = open(bench.run_dir / "runs" / f"{mark}-{'list' if listing else run}.stderr", "w")  # noqa: SIM115
    with stderr:
        done = subprocess.run(bench.scoped(argv), env=bench.env(home, user, **extra), cwd=str(work),
                              stdout=stderr, stderr=stderr, stdin=subprocess.DEVNULL, timeout=CHILD_TIMEOUT_S,
                              check=False, start_new_session=True)
    rows = [json.loads(line) for line in out.read_text().splitlines()] if out.exists() else []
    if done.returncode != 0 or not any(r.get("done") or r.get("listing") for r in rows):
        tail = (bench.run_dir / "runs" / f"{mark}-{'list' if listing else run}.stderr").read_text()[-1500:]
        raise RuntimeError(f"{mark} run {run} failed (exit {done.returncode}):\n{tail}")
    return rows


def mark_module(mark: str):
    import importlib

    return importlib.import_module(f"jsmark.marks.{mark}")


def one_run(bench: Bench, mark: str, run: int) -> list[score.CaseRun]:
    if mark in IN_PROCESS:
        rows = run_child(bench, mark, run)
        out = []
        for row in rows:
            if "id" in row:
                bench.counts += row["counts"]
                out.append(score.CaseRun(row["id"], row["id"].split("/", 1)[0], row["samples"], row["wrong"]))
                bench.log.event("result", cell=mark, action=row["id"], run=run, n=len(row["samples"]),
                                time_ms=score.case_time(row["samples"]) if row["samples"] else None,
                                wrong=row["wrong"])
        return out
    return mark_module(mark).run(bench, run)


def listing(bench: Bench, mark: str) -> dict:
    if mark in IN_PROCESS:
        return next(r["listing"] for r in run_child(bench, mark, 0, listing=True) if "listing" in r)
    return mark_module(mark).listing(bench)


# ------------------------------------------------------------------ main

def parse(argv: list[str] | None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(prog="jsmark", description=__doc__.split("\n\n")[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__.split("\n\n", 1)[1])
    ap.add_argument("--mark", action="append", default=[], choices=list(score.MARKS), help="a mark alone (repeatable)")
    ap.add_argument("--test", action="append", default=[], help="a test alone, by id or glob (tool.read, repl.fold*)")
    ap.add_argument("--target", type=float, help="exit 0 only when the mark, or the one test, scores at least this")
    ap.add_argument("--on", metavar="MACHINE", help="run on this machine, not the freer one: here, or one of machines.toml")
    ap.add_argument("--profile", default="full", choices=list(profiles.PROFILES))
    ap.add_argument("--runs", type=int, help=f"runs of each mark ({', '.join(f'{k} {n}' for k, n in score.RUNS.items())})")
    ap.add_argument("--commit", help="measure the js of this commit")
    ap.add_argument("--js-root", help="measure the js in this checkout")
    ap.add_argument("--against", help="first run this commit, then compare the run against it")
    ap.add_argument("--save", metavar="NAME", help="keep this run's scorecard under a name")
    ap.add_argument("--compare", metavar="NAME|RUN", help="compare this run against a saved scorecard or a run")
    ap.add_argument("--record-baseline", action="store_true",
                    help=f"measure {results.BASELINE_COMMIT[:8]}, which is 100, and write the CPU's baselines/ file")
    ap.add_argument("--backend", choices=("pty", "evalterm"),
                    help="REPL Mark's terminal (the baseline's, or pty without one)")
    ap.add_argument("--condition", action="append", default=[], choices=list(score.CONDITIONS),
                    help="REPL Mark under this condition only (repeatable); a REPL test's score needs all three")
    ap.add_argument("--counts", metavar="FILE",
                    help="write what each sample cost js, in user-mode instructions and cycles, as JSON lines (compare "
                         "two with counts.py); one run, two samples a case, here unless --on says otherwise")
    ap.add_argument("--list", action="store_true", help="each mark's tests and how many cases each has")
    ap.add_argument("--gaps", action="store_true",
                    help="what js can do that no case fires, per mark; exit 1 when there is any")
    ap.add_argument("--probe", action="store_true", help="which profile dials work on this box")
    ap.add_argument("--keep-work", action="store_true", help="keep the run's work directory")
    ap.add_argument("--json", action="store_true", help="print scorecard.json instead of the scorecard")
    ap.add_argument("--tied", action="store_true", help=argparse.SUPPRESS)   # `machines.run`: until stdin closes
    return ap.parse_args(argv)


def selected_marks(args: argparse.Namespace) -> list[str]:
    if args.mark:
        return args.mark
    if args.test:
        return list(dict.fromkeys(t.split(".", 1)[0] for t in args.test if t.split(".", 1)[0] in score.MARKS)) or list(score.MARKS)
    return list(score.MARKS)


def measure(args: argparse.Namespace, root: Path) -> dict:
    """The js in ``root`` measured on this machine: its scorecard, left in results/<run_id>/."""
    marks = selected_marks(args)
    times = {mark: args.runs or score.RUNS[mark] for mark in marks}
    profile = profiles.PROFILES[args.profile]
    commit = results.commit_of(root)
    baseline = results.load_baseline()
    backend = args.backend or baseline.get("backend") or "pty"
    stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    results.RESULTS.mkdir(parents=True, exist_ok=True)
    prefix = f"{stamp}-{commit['short']}-{profile.name}-"
    run_dir = Path(tempfile.mkdtemp(prefix=prefix, dir=results.RESULTS))
    log = results.RunLog(run_dir)
    counting = args.counts is not None
    if counting and (why := counters.unavailable()):
        machines.say(f"nothing is counted: {why}")
        counting = False
    bench = Bench(root, sys.executable, profile, run_dir, log, args.test, backend,
                  conditions=tuple(args.condition) or score.CONDITIONS, counting=counting)
    scored_against = results.baseline_cases(baseline, backend)
    meta = {"commit": commit, "machine": results.machine(), "bench": results.commit_of(HERE),
            "profile": {**profile.as_dict(), "description": profile.describe()},
            "baseline": results.described(baseline), "runs": times, "backend": backend, "tests": args.test,
            "started": _dt.datetime.now().isoformat(timespec="seconds"), "run_id": run_dir.name}
    log.event("run", run=run_dir.name, **meta, marks=marks)
    procs = start_services(bench, marks)
    meter = load.Meter([proc.pid for proc in procs])
    out: dict[str, score.MarkResult] = {}
    loads: dict[str, list[float]] = {}
    timings: dict[str, float] = {}
    try:
        for mark in marks:
            started = time.monotonic()
            log.event("cell_start", cell=mark, conditions={"profile": profile.name})
            runs, shares = [], []
            tries = times[mark] if counting else 2 * times[mark]       # a count does not mind the load
            while sum(share <= load.NOISY for share in shares) < times[mark] and len(runs) < tries:
                cases = one_run(bench, mark, len(runs))
                shares.append(meter.share())
                runs.append(score.mark_run(mark, cases, scored_against))
                log.event("load", cell=mark, run=len(runs) - 1, others=shares[-1])
                shown = "VOID" if runs[-1].void else "-" if math.isnan(runs[-1].score) else f"{runs[-1].score:.0f}"
                print(f"  {score.MARKS[mark][0]} run {len(runs)}/{times[mark]}: {shown}  ({len(cases)} cases, "
                      f"{time.monotonic() - started:.0f}s, others took {shares[-1]:.0%}"
                      + (", noisy: one more" if shares[-1] > load.NOISY and len(runs) < tries else "") + ")",
                      file=sys.stderr, flush=True)
            kept = load.quietest(shares, times[mark])
            loads[mark] = [shares[n] for n in kept]
            out[mark] = score.MarkResult(mark, [runs[n] for n in kept])
            timings[mark] = round(time.monotonic() - started, 1)
            log.event("cell_end", cell=mark, seconds=timings[mark])
    finally:
        for proc in procs:
            proc.terminate()
    if counting:
        head = {"commit": commit["sha"], "dirty": commit["dirty"], "subject": commit["subject"]}
        (run_dir / COUNTS).write_text("".join(json.dumps(row) + "\n" for row in [head, *bench.counts]), encoding="utf-8")
    card = results.scorecard(out, {**meta, "seconds": timings, "load": load.summary(loads)})
    log.event("score", overall=(card["js_mark"] or {}).get("score"), unit="JS Mark",
              groups=[{"group": k, "label": m["name"], "mark": m["score"], "void": m["void"],
                       "actions": list(m["tests"])} for k, m in card["marks"].items()])
    log.event("run_end", seconds=timings)
    log.close()
    keep(card)
    if args.keep_work:
        print(f"work kept: {bench.work_root}", file=sys.stderr)
    else:
        shutil.rmtree(bench.work_root, ignore_errors=True)
    return card


def keep(card: dict) -> None:
    """The scorecard, as data and as printed, in its run's directory."""
    run_dir = results.RESULTS / card["run_id"]
    (run_dir / "scorecard.json").write_text(json.dumps(card, indent=1) + "\n", encoding="utf-8")
    (run_dir / "scorecard.txt").write_text(report.scorecard(card) + "\n", encoding="utf-8")


def target_met(card: dict, args: argparse.Namespace) -> bool:
    if args.target is None:
        return True
    if len(args.test) == 1 and not any(c in args.test[0] for c in "*?["):
        for mark in card["marks"].values():
            for test_id, test in mark["tests"].items():
                if case_mod.matches(test_id, args.test):
                    return not mark["void"] and test["score"] is not None and test["score"] >= args.target
        return False
    values = [m for m in card["marks"].values()]
    if len(values) == 1:
        return not values[0]["void"] and values[0]["score"] is not None and values[0]["score"] >= args.target
    total = card["js_mark"]
    return total is not None and total["score"] >= args.target


def gaps(mark: str, found: dict) -> list[str]:
    """What the js under test can do that no case of ``mark`` fires."""
    if mark == "tool":
        from jsmark import complete

        return complete.tool_gaps(found)
    return mark_module(mark).gaps(found)


def list_marks(args: argparse.Namespace, root: Path) -> int:
    """--list (tests and case counts) or --gaps (what no case fires); with
    --json, each mark's listing and gaps as one object."""
    results.RESULTS.mkdir(parents=True, exist_ok=True)
    run_dir = Path(tempfile.mkdtemp(prefix="list-", dir=results.RESULTS))
    bench = Bench(root, sys.executable, profiles.PROFILES[args.profile], run_dir, results.RunLog(run_dir), args.test)
    marks = selected_marks(args)
    procs = start_services(bench, marks)
    out: dict[str, dict] = {}
    try:
        for mark in marks:
            found = listing(bench, mark)
            out[mark] = {"listing": found, "gaps": gaps(mark, found)}
    finally:
        for proc in procs:
            proc.terminate()
        shutil.rmtree(bench.work_root, ignore_errors=True)
        shutil.rmtree(run_dir, ignore_errors=True)
    if args.json:
        print(json.dumps(out))
    for mark, got in out.items():
        if args.json:
            break
        tests: dict[str, int] = {}
        for case in got["listing"]["cases"]:
            tests[case["test"]] = tests.get(case["test"], 0) + 1
        if args.gaps:
            print(f"{score.MARKS[mark][0]}: {len(got['gaps'])} gaps")
            for gap in got["gaps"]:
                print(f"  {gap}")
            for what, why in (got["listing"].get("not_offered") or {}).items():
                print(f"  not offered by this js: {what} ({why})")
            continue
        print(f"{score.MARKS[mark][0]}: {len(tests)} tests, {sum(tests.values())} cases")
        for test, count in tests.items():
            print(f"  {test:<34} {count}")
    return 1 if args.gaps and any(got["gaps"] for got in out.values()) else 0


def passed_on(args: argparse.Namespace) -> list[str]:
    """The options that say what is measured, for run.py on the machine that measures it."""
    argv = ["--profile", args.profile, *(["--runs", str(args.runs)] if args.runs else [])]
    argv += [f"--mark={m}" for m in args.mark] + [f"--test={t}" for t in args.test]
    argv += [f"--condition={c}" for c in args.condition] + (["--counts", COUNTS] if args.counts else [])
    return argv + (["--backend", args.backend] if args.backend else [])


def taken(args: argparse.Namespace, machine: machines.Machine, commit: str | None) -> dict:
    """The scorecard of ``commit``, or of the checkout as it is, on ``machine``."""
    root = Path(args.js_root or REPO).resolve()
    if machine.name == machines.HERE and commit is None:
        make_ready(root)
        with js_under_test(root):
            return measure(args, root)
    run_dir = machines.run(machine, root, commit, passed_on(args))
    return json.loads((run_dir / "scorecard.json").read_text(encoding="utf-8"))


@contextlib.contextmanager
def js_under_test(root: Path):
    """Make ``import js`` in this process the js under test, on a home of
    the benchmark's own: CLI and REPL Mark read what that js can do (its
    parsers, keys, commands, settings) here."""
    with tempfile.TemporaryDirectory(prefix="jsmark-enumeration-") as home:
        sys.path.insert(0, str(root))
        homes.make_home(Path(home))
        os.environ["JS_HOME"] = home
        from js import paths

        paths.configure_home(Path(home))
        yield


def whole(args: argparse.Namespace) -> bool:
    """Every mark, as the scores table and a baseline have them."""
    return (set(selected_marks(args)) == set(score.MARKS) and not args.test
            and (args.runs or max(score.RUNS.values())) >= max(score.RUNS.values()))


def refusal(args: argparse.Namespace) -> str:
    """Why this run may not write a baseline ("" when it may)."""
    if args.commit or args.against or args.js_root:
        return f"it is always the js of {results.BASELINE_COMMIT[:8]}"
    if args.profile != "full":
        return f"it is taken under profile full, not {args.profile}"
    if args.runs and args.runs < max(score.RUNS.values()):
        return f"it is a mean of {max(score.RUNS.values())} runs, not {args.runs}"
    if args.condition and set(args.condition) != set(score.CONDITIONS):
        return "it has REPL Mark under all three conditions"
    if results.commit_of(HERE)["dirty"]:
        return "bench/jsmark has uncommitted changes, and a baseline names the benchmark's commit"
    return ""


def stop_with_stdin() -> None:
    """End this run as ^C does when what started it, on another machine, is gone."""
    def wait() -> None:
        while os.read(0, 4096):
            pass
        os.kill(os.getpid(), signal.SIGINT)

    signal.signal(signal.SIGINT, signal.default_int_handler)
    threading.Thread(target=wait, daemon=True).start()


def main(argv: list[str] | None = None) -> int:
    args = parse(argv)
    root = Path(args.js_root or REPO).resolve()
    if args.counts:
        args.runs = 1
        os.environ["PYTHONHASHSEED"] = "0"
        if args.backend == "evalterm":
            raise SystemExit("jsmark: --counts is for the pty: on the eval terminal it would count foot too")
    if args.probe:
        for dial, state in profiles.probe(results.RESULTS if results.RESULTS.exists() else HERE).items():
            print(f"{dial:<14} {state}")
        return 0
    if args.list or args.gaps:
        with js_under_test(root):
            return list_marks(args, root)
    if args.tied:
        stop_with_stdin()
        with js_under_test(root):
            measure(args, root)
        return 0
    if args.record_baseline and (why := refusal(args)):
        print(f"jsmark: no baseline recorded: {why}", file=sys.stderr)
        return 2
    # a profile's limits and the eval terminal are set up on this machine
    machine = machines.pick(args.on or (
        machines.HERE if args.counts or args.profile != "full" or args.backend == "evalterm" else None))
    before = taken(args, machine, args.against) if args.against else None
    card = taken(args, machine, results.BASELINE_COMMIT if args.record_baseline else args.commit)
    if args.record_baseline:
        path = results.write_baseline(card)
        machines.say(f"baseline written: {path.relative_to(REPO)}")
        card = results.rescored(card, results.load_baseline(card["machine"]["name"]))
        keep(card)
    if args.json:
        print(json.dumps(card, indent=1))
    elif args.counts:
        print("\n".join(f"wrong: {why}" for mark in card["marks"].values() for why in mark["void_reasons"]) or "no wrong result")
    else:
        print(report.scorecard(card))
        print(f"\nresults: {results.RESULTS / card['run_id']}")
    for each in (before, card):
        if each and whole(args) and args.profile == "full" and each["js_mark"]:
            if each["commit"]["dirty"]:
                machines.say("not in scores.md: js has uncommitted changes")
            else:
                machines.say(f"in {results.SCORES.relative_to(REPO)}: {results.add_score(each)}")
    if args.counts and (counted := results.RESULTS / card["run_id"] / COUNTS).is_file():
        shutil.copyfile(counted, args.counts)
        machines.say(f"counts: {args.counts}")
    if args.save:
        machines.say(f"saved: {results.save(args.save, card)}")
    if args.compare:
        before = results.saved(args.compare)
    if before is not None:
        print()
        print(report.comparison(before, card))
    return 0 if target_met(card, args) else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit("" if "--tied" in sys.argv else "jsmark: stopped")
