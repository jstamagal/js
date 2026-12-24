"""JS Mark: the js benchmark (docs/jsmark.md).

    just jsmark                                   # every mark, 5 runs, profile full
    just jsmark --mark tool                       # one mark
    just jsmark --test tool.read --target 400     # one test; exit 0 only when it scores 400 or more
    just jsmark --profile lowend                  # one core at 50%, disk at 5 MB/s, software rendering
    just jsmark --commit c7af0c28       # the js of another commit
    just jsmark --save-baseline before            # keep this run's scorecard as a baseline
    just jsmark --baseline before                 # compare this run against it
    just jsmark --commit B --against A            # run A, then B, and compare them
    just jsmark --record-reference                # write each case's time as its reference
    just jsmark --list                            # what each mark has: tests and case counts
    just jsmark --probe                           # which profile dials work on this box

Every run writes bench/jsmark/results/<run-id>/ (rig.jsonl, scorecard.json,
scorecard.txt, the raw runs). Nothing reads or writes the operator's js home:
each js process gets a home the benchmark builds.
"""

from __future__ import annotations

import argparse
import compileall
import datetime as _dt
import json
import os
import shutil
import subprocess
import sys
import sysconfig
import tempfile
import textwrap
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from jsmark import (  # noqa: E402
    cases as case_mod,  # noqa: E402
    counters,
    data,
    homes,
    profiles,
    report,
    results,
    score,
)

REPO = HERE.parent.parent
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

def resolve_root(commit: str | None, js_root: str | None) -> Path:
    """The checkout whose js is measured: ``--js-root``, ``--commit`` (its tree
    exported once into results/trees/<sha>), else this one."""
    if js_root:
        return Path(js_root).resolve()
    if not commit:
        return REPO
    sha = subprocess.run(["git", "-C", str(REPO), "rev-parse", commit], capture_output=True, text=True,
                         check=True).stdout.strip()
    tree = results.RESULTS / "trees" / sha
    if not (tree / "js").is_dir():
        tree.mkdir(parents=True, exist_ok=True)
        archive = subprocess.Popen(["git", "-C", str(REPO), "archive", sha], stdout=subprocess.PIPE)
        subprocess.run(["tar", "-x", "-C", str(tree)], stdin=archive.stdout, check=True)
        archive.wait()
        (tree / ".jsmark-commit").write_text(sha + "\n")
    bins = tree / "tools" / "bin"
    if not bins.exists() and (REPO / "tools" / "bin").is_dir():
        bins.parent.mkdir(parents=True, exist_ok=True)
        bins.symlink_to(REPO / "tools" / "bin")
    if (tree / "rust/term/Cargo.toml").is_file() and not (tree / "rust/target/release/js-term").is_file():
        subprocess.run(["just", "rust-build"], cwd=tree, stdout=sys.stderr, check=True)
    return tree


def commit_info(root: Path) -> dict:
    marker = root / ".jsmark-commit"
    if marker.exists():
        sha = marker.read_text().strip()
        subject = subprocess.run(["git", "-C", str(REPO), "log", "-1", "--format=%s", sha], capture_output=True,
                                 text=True, check=False).stdout.strip()
        return {"sha": sha, "short": sha[:10], "subject": subject, "dirty": False, "root": str(root)}
    return results.commit_of(root)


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
    if any(m in marks for m in ("cli", "agent", "repl")):
        log = bench.run_dir / "model.jsonl"
        events = ["--events", str(bench.run_dir / "model-events.jsonl")] if "repl" in marks else []
        bench.services["model_events"] = bench.run_dir / "model-events.jsonl"
        proc = subprocess.Popen([*pin, sys.executable, "-m", "jsmark.model", "--log", str(log), *events],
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
    ap.add_argument("--profile", default="full", choices=list(profiles.PROFILES))
    ap.add_argument("--runs", type=int, default=score.RUNS)
    ap.add_argument("--commit", help="measure the js of this commit")
    ap.add_argument("--js-root", help="measure the js in this checkout")
    ap.add_argument("--against", help="first run this commit, then compare the run against it")
    ap.add_argument("--save-baseline", metavar="NAME")
    ap.add_argument("--baseline", metavar="NAME|RUN", help="compare this run against a saved baseline or a run")
    ap.add_argument("--record-reference", action="store_true", help="write every case's time into reference.json")
    ap.add_argument("--backend", choices=("pty", "evalterm"),
                    help="REPL Mark's terminal (the reference's backend, or pty until a reference is recorded)")
    ap.add_argument("--condition", action="append", default=[], choices=list(score.CONDITIONS),
                    help="REPL Mark under this condition only (repeatable); a REPL test's score needs all three")
    ap.add_argument("--counts", metavar="FILE",
                    help="write what each sample cost js, in user-mode instructions and cycles, as JSON lines (compare "
                         "two with counts.py); two samples a case, the marks side by side, no score")
    ap.add_argument("--list", action="store_true", help="each mark's tests and how many cases each has")
    ap.add_argument("--gaps", action="store_true",
                    help="what js can do that no case fires, per mark; exit 1 when there is any")
    ap.add_argument("--probe", action="store_true", help="which profile dials work on this box")
    ap.add_argument("--keep-work", action="store_true", help="keep the run's work directory")
    ap.add_argument("--json", action="store_true", help="print scorecard.json instead of the scorecard")
    return ap.parse_args(argv)


def selected_marks(args: argparse.Namespace) -> list[str]:
    if args.mark:
        return args.mark
    if args.test:
        return list(dict.fromkeys(t.split(".", 1)[0] for t in args.test if t.split(".", 1)[0] in score.MARKS)) or list(score.MARKS)
    return list(score.MARKS)


def measure(args: argparse.Namespace, root: Path) -> tuple[dict, Path]:
    marks = selected_marks(args)
    if args.counts:
        args.runs = 1
    profile = profiles.PROFILES[args.profile]
    commit = commit_info(root)
    stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    results.RESULTS.mkdir(parents=True, exist_ok=True)
    prefix = f"{stamp}-{commit['short'][:8]}-{profile.name}-"
    run_dir = Path(tempfile.mkdtemp(prefix=prefix, dir=results.RESULTS))
    log = results.RunLog(run_dir)
    bench = Bench(root, sys.executable, profile, run_dir, log, args.test, args.backend,
                  conditions=tuple(args.condition) or score.CONDITIONS, counting=bool(args.counts))
    reference = results.load_reference()
    scored_against = results.reference_cases(reference, args.backend)
    meta = {"commit": commit, "machine": results.machine(),
            "profile": {**profile.as_dict(), "description": profile.describe()},
            "reference": {k: reference.get(k) for k in ("commit", "machine", "profile", "recorded", "backend", "bench")},
            "runs": args.runs, "backend": args.backend, "tests": args.test,
            "started": _dt.datetime.now().isoformat(timespec="seconds"), "run_id": run_dir.name}
    log.event("run", run=run_dir.name, **meta, marks=marks)
    procs = start_services(bench, marks)
    out: dict[str, score.MarkResult] = {}
    timings: dict[str, float] = {}
    try:
        for mark in marks:
            started = time.monotonic()
            log.event("cell_start", cell=mark, conditions={"profile": profile.name})
            runs = []
            for run in range(args.runs):
                cases = one_run(bench, mark, run)
                runs.append(score.mark_run(mark, cases, scored_against))
                print(f"  {score.MARKS[mark][0]} run {run + 1}/{args.runs}: "
                      f"{report._n(runs[-1].score) if not runs[-1].void else 'VOID'}"
                      f"  ({len(cases)} cases, {time.monotonic() - started:.0f}s)", file=sys.stderr, flush=True)
            out[mark] = score.MarkResult(mark, runs)
            timings[mark] = round(time.monotonic() - started, 1)
            log.event("cell_end", cell=mark, seconds=timings[mark])
    finally:
        for proc in procs:
            proc.terminate()
    if args.counts:
        write_counts(Path(args.counts), commit, bench.counts)
    meta["seconds"] = timings
    card = results.scorecard(out, meta)
    log.event("score", overall=(card.get("js_mark") or {}).get("score"), unit="JS Mark",
              groups=[{"group": k, "label": m["name"], "mark": m["score"], "void": m["void"],
                       "actions": list(m["tests"])} for k, m in card["marks"].items()])
    full = {**card, "cases": results.all_cases(out)}
    (run_dir / "scorecard.json").write_text(json.dumps(full, indent=1) + "\n", encoding="utf-8")
    (run_dir / "scorecard.txt").write_text(report.scorecard(card) + "\n", encoding="utf-8")
    log.event("run_end", seconds=timings)
    log.close()
    if args.record_reference:
        results.write_reference(out, {"commit": commit, "machine": meta["machine"], "profile": meta["profile"],
                                      "recorded": _dt.date.today().isoformat(), "runs": args.runs,
                                      "backend": args.backend, "bench": results.commit_of(REPO)},
                                whole=set(marks) == set(score.MARKS) and not args.test)
        print(f"reference written: {results.REFERENCE}", file=sys.stderr)
    if args.keep_work:
        print(f"work kept: {bench.work_root}", file=sys.stderr)
    else:
        shutil.rmtree(bench.work_root, ignore_errors=True)
    return full, run_dir


# ------------------------------------------------------------------ counting

COUNTED_AT_ONCE = 3


def write_counts(path: Path, commit: dict, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    head = {"commit": commit["sha"], "dirty": commit["dirty"], "subject": commit["subject"]}
    path.write_text("".join(json.dumps(row) + "\n" for row in [head, *rows]), encoding="utf-8")


def counted_parts(args: argparse.Namespace) -> list[list[str]]:
    """What `--counts` runs side by side: each mark, REPL Mark by condition."""
    parts = []
    for mark in selected_marks(args):
        tests = [f"--test={t}" for t in args.test]
        if mark == "repl":
            parts += [[f"--mark={mark}", f"--condition={c}", *tests] for c in args.condition or score.CONDITIONS]
        else:
            parts.append([f"--mark={mark}", *tests])
    return parts


def count(args: argparse.Namespace, root: Path) -> int:
    """Every part counted in a process of its own; one file of them all."""
    commit = commit_info(root)
    with tempfile.TemporaryDirectory(prefix="jsmark-counts-") as tmp:
        def one(part: tuple[int, list[str]]) -> tuple[list[dict], int]:
            n, argv = part
            out, started = Path(tmp) / f"{n}.jsonl", time.monotonic()
            done = subprocess.run([sys.executable, str(HERE / "run.py"), "--js-root", str(root), "--counts", str(out),
                                   *argv], capture_output=True, text=True, check=False, stdin=subprocess.DEVNULL)
            rows = [json.loads(line) for line in out.read_text().splitlines()[1:]] if out.exists() else []
            print(f"  {' '.join(argv)}: {len(rows)} samples, {time.monotonic() - started:.0f}s", file=sys.stderr, flush=True)
            if done.returncode:
                print(textwrap.indent((done.stdout + done.stderr[-2000:]).strip(), "    "), file=sys.stderr, flush=True)
            return rows, done.returncode

        with ThreadPoolExecutor(COUNTED_AT_ONCE) as pool:
            got = list(pool.map(one, enumerate(counted_parts(args))))
    write_counts(Path(args.counts), commit, [row for rows, _ in got for row in rows])
    print(f"counts of {commit['short']}{' with uncommitted changes' if commit['dirty'] else ''}: {args.counts}")
    return max(code for _, code in got)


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
    total = card.get("js_mark")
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


def against_argv(args: argparse.Namespace) -> list[str]:
    """The command line that measures ``--against``'s commit the way this
    run measures its own: the same marks, tests, profile, runs, backend and
    conditions, and nothing that writes (no reference, no baseline)."""
    argv = [sys.executable, str(HERE / "run.py"), "--commit", args.against, "--json",
            "--profile", args.profile, "--runs", str(args.runs), "--backend", args.backend]
    argv += [f"--mark={m}" for m in args.mark] + [f"--test={t}" for t in args.test]
    argv += [f"--condition={c}" for c in args.condition]
    return argv + (["--keep-work"] if args.keep_work else [])


def run_against(args: argparse.Namespace) -> dict:
    """``--against``'s scorecard, measured in a process of its own: CLI and
    REPL Mark read what js can do from the js this process imported, so the
    other commit's js has to be imported by another process."""
    print(f"measuring {args.against} first", file=sys.stderr, flush=True)
    done = subprocess.run(against_argv(args), stdout=subprocess.PIPE, text=True, check=False, cwd=str(REPO))
    if done.returncode not in (0, 1) or not done.stdout.strip():
        raise SystemExit(f"jsmark: measuring {args.against} failed (exit {done.returncode})")
    return json.loads(done.stdout)


def import_js_under_test(root: Path, home: Path) -> None:
    """Make ``import js`` in this process the js under test, on a home of
    the benchmark's own: CLI and REPL Mark read what that js can do (its
    parsers, keys, commands, settings) here."""
    sys.path.insert(0, str(root))
    homes.make_home(home)
    os.environ["JS_HOME"] = str(home)
    from js import paths

    paths.configure_home(home)


def reference_refusal(args: argparse.Namespace, root: Path) -> str:
    """Why this run may not record the reference ("" when it may): the spec
    records it under ``full``, from a mean of RUNS runs, at one commit with
    nothing uncommitted, with REPL Mark under all three conditions."""
    if args.profile != "full":
        return f"the reference is recorded under profile full, not {args.profile}"
    if args.runs < score.RUNS:
        return f"the reference is a mean of {score.RUNS} runs, not {args.runs}"
    if args.condition and set(args.condition) != set(score.CONDITIONS):
        return "the reference has REPL Mark under all three conditions"
    commit = commit_info(root)
    if commit.get("dirty"):
        return f"{root} has uncommitted changes; record from a commit (--commit REV)"
    if results.commit_of(REPO).get("dirty"):
        return f"the bench checkout {REPO} has uncommitted changes; the reference names the bench's commit too"
    old = results.load_reference()
    old_sha = (old.get("commit") or {}).get("sha")
    whole = set(selected_marks(args)) == set(score.MARKS) and not args.test
    if old.get("cases") and old_sha and old_sha != commit["sha"] and not whole:
        return (f"reference.json holds commit {old_sha[:10]}; a reference is one commit, so recording "
                f"{commit['short']} needs every mark (no --mark or --test)")
    if not whole and "repl" in selected_marks(args):
        if error := results.repl_backend_conflict(old, args.backend):
            return error
    return ""


def main(argv: list[str] | None = None) -> int:
    args = parse(argv)
    if args.counts and args.backend == "evalterm":
        raise SystemExit("jsmark: --counts is for the pty: on the eval terminal it would count foot too")
    if args.probe:
        for dial, state in profiles.probe(results.RESULTS if results.RESULTS.exists() else HERE).items():
            print(f"{dial:<14} {state}")
        return 0
    args.backend = args.backend or results.load_reference().get("backend") or "pty"
    with tempfile.TemporaryDirectory(prefix="jsmark-enumeration-") as home:
        return run(args, Path(home))


def run(args: argparse.Namespace, home: Path) -> int:
    root = resolve_root(args.commit, args.js_root)
    if args.record_reference and (why := reference_refusal(args, root)):
        print(f"jsmark: not recording the reference: {why}", file=sys.stderr)
        return 2
    if args.counts and (why := counters.unavailable()):
        print(f"jsmark: nothing is counted: {why}", file=sys.stderr)
        args.counts = None
    if args.counts:
        # the same hashes and no compiling in the count, whichever checkout it is
        os.environ["PYTHONHASHSEED"] = "0"
        for path in (root / "js", HERE / "jsmark", sysconfig.get_path("purelib")):
            compileall.compile_dir(path, quiet=2, workers=COUNTED_AT_ONCE)
        if len(counted_parts(args)) > 1:
            return count(args, root)
    import_js_under_test(root, home)
    if args.list or args.gaps:
        return list_marks(args, root)
    before = run_against(args) if args.against else None
    card, run_dir = measure(args, root)
    if args.counts:
        wrong = [f"{m['name']}: {why}" for m in card["marks"].values() for why in m["void_reasons"]]
        print("\n".join([*wrong, f"counts: {args.counts}"]))
        return 1 if wrong else 0
    if args.json:
        print(json.dumps(card, indent=1))
    else:
        print(report.scorecard(card))
        print(f"\nresults: {run_dir}")
    if args.save_baseline:
        print(f"baseline saved: {results.save_baseline(args.save_baseline, card)}")
    if args.baseline:
        before = results.load_baseline(args.baseline)
    if before is not None:
        print()
        print(report.comparison(before, card))
    return 0 if target_met(card, args) else 1


if __name__ == "__main__":
    sys.exit(main())
