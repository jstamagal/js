"""A run's results directory, as docs/jsmark.md describes it.

    bench/jsmark/results/<run-id>/
        rig.jsonl                    the live log: one JSON object per line
        scorecard.json               the final scorecard
        scorecard.txt                the scorecard as printed
        runs/<mark>-<n>.jsonl        each child run's raw case samples
        cells/<cell>/timeline.jsonl  REPL Mark: the terminal timeline of one condition
        cells/<cell>/screens/*.txt   REPL Mark: screen dumps

Every rig.jsonl record has ``t_ns`` (CLOCK_MONOTONIC, the clock the eval
terminal's timeline uses) and ``ev``.
"""

from __future__ import annotations

import json
import math
import os
import platform
import socket
import subprocess
import time
from pathlib import Path
from typing import Any

from . import score

HERE = Path(__file__).resolve().parent.parent
RESULTS = HERE / "results"
BASELINES = RESULTS / "baselines"
# JSMARK_REFERENCE names another reference file (a trial one, not the recorded reference)
REFERENCE = Path(os.environ.get("JSMARK_REFERENCE") or HERE / "reference.json")
FORMAT = 1
# js runs in directories outside any repository: under this checkout, the
# js under test would take the checkout as its project and read its
# AGENTS.md and .js/ into every run. JSMARK_WORK names another place.
WORK = Path(os.environ.get("JSMARK_WORK") or Path.home() / ".cache" / "jsmark" / "work")


def work_root(run_dir: Path) -> Path:
    """A run's work directory, linked from ``<run_dir>/work``."""
    path = WORK / run_dir.name
    path.mkdir(parents=True, exist_ok=True)
    link = run_dir / "work"
    if not link.exists() and not link.is_symlink():
        link.symlink_to(path)
    return path


def machine() -> dict:
    cpu = ""
    try:
        for line in Path("/proc/cpuinfo").read_text().splitlines():
            if line.startswith("model name"):
                cpu = line.split(":", 1)[1].strip()
                break
    except OSError:
        pass
    mem = 0
    try:
        mem = int(Path("/proc/meminfo").read_text().split()[1]) // 1024
    except (OSError, ValueError, IndexError):
        pass
    return {"host": socket.gethostname(), "cpu": cpu, "cores": os.cpu_count(), "memory_mb": mem,
            "kernel": platform.release(), "python": platform.python_version()}


def commit_of(root: Path) -> dict:
    def git(*args: str) -> str:
        done = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, check=False)
        return done.stdout.strip()

    sha = git("rev-parse", "HEAD")
    dirty = bool(git("status", "--porcelain", "--untracked-files=no"))
    return {"sha": sha, "short": sha[:10], "subject": git("log", "-1", "--format=%s"), "dirty": dirty,
            "root": str(root)}


def _clean(value: Any) -> Any:
    if isinstance(value, float):
        return None if math.isnan(value) or math.isinf(value) else round(value, 4)
    if isinstance(value, dict):
        return {k: _clean(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_clean(v) for v in value]
    return value


class RunLog:
    """rig.jsonl, appended and flushed record by record so a follower sees
    the run as it happens."""

    def __init__(self, directory: Path) -> None:
        directory.mkdir(parents=True, exist_ok=True)
        self.directory = directory
        self.file = open(directory / "rig.jsonl", "a", encoding="utf-8")  # noqa: SIM115 - closed by close()

    def event(self, ev: str, **fields: Any) -> None:
        self.file.write(json.dumps(_clean({"t_ns": time.monotonic_ns(), "ev": ev, **fields})) + "\n")
        self.file.flush()

    def close(self) -> None:
        self.file.close()


def load_reference(path: Path = REFERENCE) -> dict:
    if not path.exists():
        return {"cases": {}}
    return json.loads(path.read_text(encoding="utf-8"))


def reference_cases(reference: dict, backend: str) -> dict[str, float]:
    """The reference times a run on ``backend`` is scored against. REPL
    Mark's times are its backend's (the eval terminal waits for a frame, the
    pty for bytes), so a run on another backend has no REPL reference."""
    cases = dict(reference.get("cases") or {})
    recorded = reference.get("backend")
    if recorded is not None and recorded != backend:
        cases = {k: v for k, v in cases.items() if not k.startswith("repl.")}
    return cases


def repl_backend_conflict(reference: dict, backend: str | None) -> str:
    recorded = reference.get("backend")
    if recorded != backend and any(k.startswith("repl.") for k in reference.get("cases", {})):
        return f"the reference has REPL times for {recorded}; changing the backend requires every mark"
    return ""


def write_reference(results: dict[str, score.MarkResult], meta: dict, path: Path = REFERENCE,
                    whole: bool = False) -> dict:
    """Each case's reference time: the mean of its time over the runs.

    A reference is one commit: a ``whole`` run (every mark, every test)
    replaces the file; any other run adds its cases to a file of the same
    commit and refuses one of another. A void mark records nothing."""
    void = [r.name for r in results.values() if r.void]
    if void:
        raise ValueError(f"not recording the reference: {', '.join(void)} void")
    old = load_reference(path)
    old_sha = (old.get("commit") or {}).get("sha")
    sha = (meta.get("commit") or {}).get("sha")
    if not whole and old.get("cases") and old_sha and old_sha != sha:
        raise ValueError(f"reference.json holds commit {old_sha[:10]}, this run is {str(sha)[:10]}: "
                         "a partial run cannot add to another commit's reference")
    if not whole:
        if "repl" in results:
            if error := repl_backend_conflict(old, meta.get("backend")):
                raise ValueError(error)
        elif any(k.startswith("repl.") for k in old.get("cases", {})):
            meta = {**meta, "backend": old.get("backend")}
    cases = {} if whole else dict(old.get("cases", {}))
    for result in results.values():
        for test in result.test_ids():
            for case in result.cases(test):
                if not case.wrong and math.isfinite(case.time) and case.time > 0:
                    cases[score.reference_key(case.id, case.condition)] = float(f"{case.time:.6g}")
    # The file is checked in: it says what hardware ran, not whose machine or where.
    for key in ("commit", "bench", "machine"):
        if isinstance(meta.get(key), dict):
            meta = {**meta, key: {k: v for k, v in meta[key].items() if k not in ("root", "host")}}
    out = {"format": FORMAT, **meta, "cases": dict(sorted(cases.items()))}
    path.write_text(json.dumps(out, indent=1) + "\n", encoding="utf-8")
    return out


def scorecard(results: dict[str, score.MarkResult], meta: dict, lowest: int = 5) -> dict:
    """The scorecard as data: what scorecard.json holds and what the
    printed scorecard and a comparison read."""
    marks = {}
    for key, result in results.items():
        tests = {}
        for test in result.test_ids():
            mean, sd = result.test(test)
            cases = result.cases(test)
            tests[test] = {
                "score": mean, "spread": sd,
                "conditions": {c: {"score": m, "spread": s} for c, (m, s) in result.test_conditions(test).items()},
                "cases": len({(c.id, c.condition) for c in cases}),
                "lowest": [{"id": c.id, "condition": c.condition, "score": c.score, "time_ms": c.time,
                            "reference_ms": c.reference, "wrong": c.wrong} for c in cases[:lowest]],
                "unreferenced": sum(1 for c in cases if c.score is None),
            }
        marks[key] = {"name": result.name, "weight": score.MARKS[key][1], "void": result.void,
                      "void_reasons": result.void_reasons, "score": result.mean, "spread": result.spread,
                      "runs": [r.score for r in result.runs], "tests": tests,
                      "unreferenced": result.unreferenced()}
    total = score.js_mark(results)
    return _clean({"format": FORMAT, **meta, "marks": marks,
                   "js_mark": None if total is None else {"score": total[0], "spread": total[1]}})


def all_cases(results: dict[str, score.MarkResult]) -> dict:
    """Every case of every test, pooled over the runs, for scorecard.json."""
    out: dict = {}
    for key, result in results.items():
        for test in result.test_ids():
            out[test] = [{"id": c.id, "condition": c.condition, "score": c.score, "time_ms": c.time,
                          "reference_ms": c.reference, "wrong": c.wrong} for c in result.cases(test)]
    return _clean(out)


def save_baseline(name: str, card: dict) -> Path:
    BASELINES.mkdir(parents=True, exist_ok=True)
    path = BASELINES / f"{name}.json"
    path.write_text(json.dumps(card, indent=1) + "\n", encoding="utf-8")
    return path


def load_baseline(name_or_path: str) -> dict:
    """A saved baseline by name, a run directory, or a scorecard.json path."""
    candidates = [BASELINES / f"{name_or_path}.json", Path(name_or_path), Path(name_or_path) / "scorecard.json",
                  RESULTS / name_or_path / "scorecard.json"]
    for path in candidates:
        if path.is_file():
            return json.loads(path.read_text(encoding="utf-8"))
    raise FileNotFoundError(f"no baseline {name_or_path!r}: looked for {', '.join(map(str, candidates))}")
