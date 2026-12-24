"""A run's results, the baseline each CPU is scored against, and the table
of scores the repo keeps, as docs/jsmark.md describes them.

    bench/jsmark/baselines/<cpu>.json    each case's time on that CPU at BASELINE_COMMIT: 100
    bench/jsmark/scores.md               a line for each commit measured whole on a CPU

    bench/jsmark/results/<run-id>/
        rig.jsonl                    the live log: one JSON object per line
        scorecard.json               the final scorecard
        scorecard.txt                the scorecard as printed
        runs/<mark>-<n>.jsonl        each child run's raw case samples
        cells/<cell>/timeline.jsonl  REPL Mark: the terminal timeline of one condition
        cells/<cell>/screens/*.txt   REPL Mark: screen dumps

Every rig.jsonl record has ``t_ns`` (CLOCK_MONOTONIC, the clock the eval
terminal's timeline uses) and ``ev``. Neither it nor the scorecard names the
machine, its user or a path in their home (`anonymous`).
"""

from __future__ import annotations

import json
import math
import os
import platform
import pwd
import re
import socket
import subprocess
import time
from pathlib import Path
from typing import Any

from . import load as load_mod, score

HERE = Path(__file__).resolve().parent.parent
REPO = HERE.parent.parent
RESULTS = HERE / "results"
SAVED = RESULTS / "saved"
BASELINES = HERE / "baselines"
SCORES = HERE / "scores.md"
# What 100 stands for on every CPU: the js that was on GitHub on 2026-12-23, before the speed work.
BASELINE_COMMIT = "0d9fbf24dccd28d413b1f5aa162d211e1c41e64c"
# Says which commit a tree sent to another machine is: it has no .git.
COMMIT_FILE = ".jsmark-commit"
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


def cpu_name(model: str) -> str:
    """``AMD Ryzen 9 9950X 16-Core Processor`` as its baseline is named: ``ryzen-9950x``."""
    text = re.sub(r"\((r|tm)\)|@.*|\bwith\b.*|\bw/.*|\b\d+-core\b|\b\d+th gen\b|\b(amd|intel|cpu|processor)\b", " ",
                  model.lower())
    words = [w for w in re.findall(r"[a-z0-9-]+", text) if not re.fullmatch(r"\d", w)]
    return "-".join(words) or platform.machine()


def machine() -> dict:
    """The hardware and Python a run was taken on. Not whose, or what it is called: results are committed."""
    found = re.search(r"^model name\s*: (.*)$", Path("/proc/cpuinfo").read_text(), re.MULTILINE)
    model = found[1].strip() if found else ""
    memory = int(Path("/proc/meminfo").read_text().split()[1]) // 1024
    return {"name": cpu_name(model), "cpu": model, "threads": os.cpu_count(), "memory_mb": memory,
            "python": platform.python_version()}


def commit_of(root: Path, commit: str | None = None) -> dict:
    """Which js is in ``root``, or ``commit`` of it. ``dirty`` when files js or the benchmark runs are changed."""
    sent = root / COMMIT_FILE
    if commit is None and sent.is_file():
        return json.loads(sent.read_text(encoding="utf-8"))

    def git(*args: str) -> str:
        done = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, check=False)
        return done.stdout.strip()

    sha, _, subject = git("log", "-1", "--format=%H %s", commit or "HEAD").partition(" ")
    if not sha:
        raise SystemExit(f"jsmark: no commit {commit} here")
    # `git -C` makes these relative to root: the checkout's own notes, or this benchmark's records
    rest = ("bench", "docs", "tests", "scores.md", "baselines", "(exclude,glob)*.md")
    changed = "" if commit else git("status", "--porcelain", "--untracked-files=no", "--", ".",
                                    *(f":{'' if name[0] == '(' else '!'}{name}" for name in rest))
    return {"sha": sha, "short": sha[:8], "subject": subject, "dirty": bool(changed)}


def anonymous(text: str) -> str:
    """``text`` (what a wrong case said) without this machine's name, its user's or their home's path."""
    who = pwd.getpwuid(os.getuid())            # not $HOME, which a run points at its work directory
    slug = who.pw_dir.replace("/", "-").replace("_", "-")
    text = text.replace(who.pw_dir, "~").replace(slug, "~")
    for name, shown in ((who.pw_name, "USER"), (socket.gethostname(), "HOST")):
        text = re.sub(rf"\b{re.escape(name)}\b", shown, text)
    return text


def _clean(value: Any) -> Any:
    if isinstance(value, float):
        return None if math.isnan(value) or math.isinf(value) else float(f"{value:.6g}")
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


def load_baseline(cpu: str | None = None) -> dict:
    """The baseline of ``cpu`` (this one's), or one with no cases."""
    path = BASELINES / f"{cpu or machine()['name']}.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {"cases": {}}


def baseline_cases(baseline: dict, backend: str) -> dict[str, float]:
    """The times a run on ``backend`` is scored against. REPL Mark's times
    are its backend's (the eval terminal waits for a frame, the pty for
    bytes), so a run on another backend has no REPL baseline."""
    cases = baseline["cases"]
    if baseline.get("backend", backend) != backend:
        cases = {k: v for k, v in cases.items() if not k.startswith("repl.")}
    return cases


def write_baseline(card: dict) -> Path:
    """The baseline of the CPU ``card`` was measured on: each case's mean
    time. A run of some marks replaces their cases and leaves the rest."""
    void = [m["name"] for m in card["marks"].values() if m["void"]]
    if void:
        raise SystemExit(f"jsmark: no baseline written: {', '.join(void)} void")
    old = load_baseline(card["machine"]["name"])
    whole = set(card["marks"]) == set(score.MARKS) and not card["tests"]
    kept = {} if whole else {k: v for k, v in old["cases"].items() if k.split(".", 1)[0] not in card["marks"]
                             or card["tests"]}
    times = {score.reference_key(c["id"], c["condition"]): c["time_ms"] for cases in card["cases"].values() for c in cases}
    runs = {**({} if whole else old.get("load", {}).get("runs", {})), **card["load"]["runs"]}
    out = {"format": FORMAT, **{k: card[k] for k in ("commit", "machine", "profile", "runs", "backend", "bench")},
           "recorded": card["started"][:10], "load": load_mod.summary(runs), "cases": dict(sorted({**kept, **times}.items()))}
    if not whole and old.get("backend", card["backend"]) != card["backend"]:
        raise SystemExit(f"jsmark: no baseline written: it was taken on {old['backend']}, and {card['backend']} needs every mark")
    path = BASELINES / f"{card['machine']['name']}.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(out, indent=1) + "\n", encoding="utf-8")
    return path


def rescored(card: dict, baseline: dict) -> dict:
    """``card`` scored again, from each case's time in each run, against ``baseline``."""
    against = baseline_cases(baseline, card["backend"])
    marks = {}
    for key, mark in card["marks"].items():
        runs = [[score.CaseRun(c["id"], test, [] if c["times_ms"][n] is None else [c["times_ms"][n]], c["wrong"], c["condition"])
                 for test in mark["tests"] for c in card["cases"][test]] for n in range(len(mark["runs"]))]
        marks[key] = score.MarkResult(key, [score.mark_run(key, cases, against) for cases in runs])
    meta = {k: v for k, v in card.items() if k not in ("marks", "js_mark", "cases")}
    return scorecard(marks, {**meta, "baseline": described(baseline)})


def described(baseline: dict) -> dict:
    """What a scorecard says of the baseline it was scored against; {} for none."""
    return {k: baseline[k] for k in ("commit", "machine", "recorded", "backend", "load") if k in baseline}


SCORES_HEAD = """# JS Mark scores

Each line is one js measured whole on one CPU: every mark, the mean of its runs
and their spread. 100 is that CPU's baseline, js at 0d9fbf24; 200 is twice as
fast. Compare lines of the same CPU. `others` is the most of the machine that
other programs took during a run: over 10% the line says noisy and is worth
little. `just jsmark` adds the line ([how](../../docs/jsmark.md)).

"""


def add_score(card: dict) -> str:
    """The line of ``card`` in scores.md, in place of an earlier one of the same commit on the same CPU."""
    def shown(mark: dict) -> str:
        return f"{mark['score']:.0f} ±{mark['spread']:.0f}"

    commit, cpu = card["commit"]["short"], card["machine"]["name"]
    head = ["measured", "commit", "CPU", *(name.removesuffix(" Mark") for name, _weight in score.MARKS.values()),
            "JS Mark", "others", "change"]
    line = "| " + " | ".join([
        card["started"][:10], commit, cpu, *(shown(card["marks"][key]) for key in score.MARKS),
        f"**{shown(card['js_mark'])}**", f"{card['load']['highest']:.0%}" + (" noisy" if card["load"]["noisy"] else ""),
        card["commit"]["subject"].replace("|", "\\|")]) + " |"
    text = SCORES.read_text(encoding="utf-8") if SCORES.is_file() else (
        SCORES_HEAD + "| " + " | ".join(head) + " |\n" + "|---" * len(head) + "|\n")
    kept = [row for row in text.splitlines() if f"| {commit} | {cpu} |" not in row]
    SCORES.write_text("\n".join([*kept, line]) + "\n", encoding="utf-8")
    return line


def scorecard(results: dict[str, score.MarkResult], meta: dict, lowest: int = 5) -> dict:
    """The scorecard as data: what scorecard.json holds and what the printed
    scorecard, a comparison, a baseline and the scores table read."""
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
                   "js_mark": None if total is None else {"score": total[0], "spread": total[1]},
                   "cases": all_cases(results)})


def all_cases(results: dict[str, score.MarkResult]) -> dict:
    """Every case of every test: pooled over the runs, and its time in each."""
    out: dict = {}
    for result in results.values():
        for test in result.test_ids():
            times: dict[tuple[str, str], list[float]] = {}
            for run in result.runs:
                for c in run.tests[test].cases if test in run.tests else ():
                    times.setdefault((c.id, c.condition), []).append(c.time)
            out[test] = [{"id": c.id, "condition": c.condition, "score": c.score, "time_ms": c.time,
                          "reference_ms": c.reference, "wrong": c.wrong, "times_ms": times[c.id, c.condition]}
                         for c in result.cases(test)]
    return out


def save(name: str, card: dict) -> Path:
    SAVED.mkdir(parents=True, exist_ok=True)
    path = SAVED / f"{name}.json"
    path.write_text(json.dumps(card, indent=1) + "\n", encoding="utf-8")
    return path


def saved(name_or_path: str) -> dict:
    """A scorecard saved by name, a run directory's, or a scorecard.json path."""
    candidates = [SAVED / f"{name_or_path}.json", Path(name_or_path), Path(name_or_path) / "scorecard.json",
                  RESULTS / name_or_path / "scorecard.json"]
    for path in candidates:
        if path.is_file():
            return json.loads(path.read_text(encoding="utf-8"))
    raise SystemExit(f"jsmark: no saved scorecard or run {name_or_path!r}")
