"""JS Mark's arithmetic, as docs/jsmark.md defines it. Pure functions over
plain data; nothing here runs js.

    case score = 100 * reference time / measured time
    test       = geometric mean of its cases' scores
    mark       = geometric mean of its tests' scores
    JS Mark    = weighted geometric mean of the marks

A case's measured time in one run is (p50 + p95) / 2 of its samples. A mark
is taken over RUNS runs and printed as their mean and standard deviation; a
change smaller than twice the spread is noise. A case that came out wrong
scores 0 and voids its mark, and a void mark voids JS Mark.
"""

from __future__ import annotations

import math
import statistics
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field

RUNS = 5

# The marks, their --mark spelling and their weight in JS Mark.
MARKS: dict[str, tuple[str, float]] = {
    "repl": ("REPL Mark", 0.35),
    "tool": ("Tool Mark", 0.25),
    "agent": ("Agent Mark", 0.15),
    "cli": ("CLI Mark", 0.15),
    "prompt": ("Prompt Mark", 0.10),
}

# REPL Mark's conditions: each REPL test runs under all three.
CONDITIONS = ("idle", "hammered", "deep")


def percentile(values: Iterable[float], pct: float) -> float:
    """The ``pct`` percentile of ``values``, linearly interpolated."""
    ordered = sorted(values)
    if not ordered:
        return math.nan
    rank = (len(ordered) - 1) * pct / 100
    low = math.floor(rank)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (rank - low)


def case_time(samples: Iterable[float]) -> float:
    """(p50 + p95) / 2 of a case's samples."""
    values = list(samples)
    return (percentile(values, 50) + percentile(values, 95)) / 2 if values else math.nan


def case_score(reference_ms: float, measured_ms: float) -> float:
    """100 * reference / measured. Both are positive: `sample_fault` makes a
    case with a time that is not wrong, and `usable_reference` drops a
    reference that is not positive."""
    return 100 * reference_ms / measured_ms


def sample_fault(samples: list[float]) -> str:
    """Why a case's samples cannot be scored ("" when they can): none at
    all, or one that is not a positive time (a check that held before the
    key went, or model time larger than the wait it was taken from)."""
    if not samples:
        return "no samples"
    bad = [v for v in samples if not (isinstance(v, (int, float)) and math.isfinite(v) and v > 0)]
    if bad:
        return f"a sample is not a positive time: {bad[0]!r} ms"
    return ""


def usable_reference(value) -> float | None:
    """A reference time that can be scored against: positive and finite."""
    if isinstance(value, (int, float)) and math.isfinite(value) and value > 0:
        return float(value)
    return None


def geomean(values: Iterable[float], weights: Iterable[float] | None = None) -> float:
    """The (weighted) geometric mean; 0 when any value is 0, nan when empty."""
    values = list(values)
    weights = list(weights) if weights is not None else [1.0] * len(values)
    if not values:
        return math.nan
    if any(v <= 0 for v in values):
        return 0.0
    total = sum(weights)
    return math.exp(sum(w * math.log(v) for w, v in zip(weights, values, strict=True)) / total)


@dataclass
class CaseRun:
    """One case in one run: its samples (ms), its time, and why it was wrong
    ("" when right)."""

    id: str
    test: str
    samples: list[float]
    wrong: str = ""
    condition: str = ""          # REPL Mark: idle, hammered or deep

    @property
    def time(self) -> float:
        return case_time(self.samples)


@dataclass
class CaseScore:
    id: str
    test: str
    condition: str
    time: float
    reference: float | None
    score: float | None          # None: no reference time yet
    wrong: str = ""


def score_case(case: CaseRun, reference: Mapping[str, float]) -> CaseScore:
    key = reference_key(case.id, case.condition)
    ref = usable_reference(reference.get(key))
    wrong = case.wrong or sample_fault(case.samples)
    if wrong:
        return CaseScore(case.id, case.test, case.condition, case.time, ref, 0.0, wrong)
    if ref is None:
        return CaseScore(case.id, case.test, case.condition, case.time, ref, None)
    return CaseScore(case.id, case.test, case.condition, case.time, ref, case_score(ref, case.time))


def reference_key(case_id: str, condition: str = "") -> str:
    """A case's key in the reference file: its id, with ``@condition`` for a
    REPL case."""
    return f"{case_id}@{condition}" if condition else case_id


@dataclass
class TestRun:
    """One test in one run. A REPL test has a score per condition and its
    score is their geometric mean."""

    id: str
    cases: list[CaseScore] = field(default_factory=list)

    def by_condition(self) -> dict[str, list[CaseScore]]:
        out: dict[str, list[CaseScore]] = {}
        for case in self.cases:
            out.setdefault(case.condition, []).append(case)
        return out

    @staticmethod
    def _of(cases: list[CaseScore]) -> float:
        """The geometric mean of the cases; 0 when one is wrong, nan (not
        scored) when one has no reference: a score over some of a test's
        cases is not that test's score."""
        if any(c.wrong for c in cases):
            return 0.0
        if not cases or any(c.score is None for c in cases):
            return math.nan
        return geomean(c.score for c in cases)

    def condition_scores(self) -> dict[str, float]:
        return {cond: self._of(cases) for cond, cases in self.by_condition().items() if cond}

    @property
    def score(self) -> float:
        conditions = self.condition_scores()
        if conditions:
            if any(value == 0 for value in conditions.values()):
                return 0.0
            if conditions.keys() != set(CONDITIONS) or any(math.isnan(v) for v in conditions.values()):
                return math.nan
            return geomean(conditions.values())
        return self._of(self.cases)

    @property
    def wrong(self) -> list[CaseScore]:
        return [c for c in self.cases if c.wrong]


@dataclass
class MarkRun:
    """One mark in one run."""

    mark: str
    tests: dict[str, TestRun]

    @property
    def void(self) -> list[CaseScore]:
        return [c for t in self.tests.values() for c in t.wrong]

    @property
    def score(self) -> float:
        """0 when void; nan (not scored) when a test is not scored."""
        if self.void:
            return 0.0
        scores = [t.score for t in self.tests.values()]
        if not scores or any(math.isnan(v) for v in scores):
            return math.nan
        return geomean(scores)


def mark_run(mark: str, cases: Iterable[CaseRun], reference: Mapping[str, float]) -> MarkRun:
    tests: dict[str, TestRun] = {}
    for case in cases:
        tests.setdefault(case.test, TestRun(case.test)).cases.append(score_case(case, reference))
    return MarkRun(mark, tests)


def mean_sd(values: list[float]) -> tuple[float, float]:
    """Mean and sample standard deviation of ``values`` (nan values left
    out); the deviation is 0 for fewer than two."""
    kept = [v for v in values if not math.isnan(v)]
    if not kept:
        return math.nan, math.nan
    return statistics.fmean(kept), (statistics.stdev(kept) if len(kept) > 1 else 0.0)


@dataclass
class MarkResult:
    """A mark over its runs."""

    mark: str
    runs: list[MarkRun]

    @property
    def name(self) -> str:
        return MARKS[self.mark][0]

    @property
    def void_reasons(self) -> list[str]:
        out: list[str] = []
        for run in self.runs:
            for case in run.void:
                where = f"{case.id}@{case.condition}" if case.condition else case.id
                text = f"{where}: {case.wrong}"
                if text not in out:
                    out.append(text)
        return out

    @property
    def void(self) -> bool:
        return bool(self.void_reasons) or not self.runs

    @property
    def scored(self) -> bool:
        """Every run has a score: no case is without a reference."""
        return not self.void and all(not math.isnan(r.score) for r in self.runs)

    @property
    def mean(self) -> float:
        return mean_sd([r.score for r in self.runs])[0] if self.scored else math.nan

    @property
    def spread(self) -> float:
        return mean_sd([r.score for r in self.runs])[1] if self.scored else math.nan

    def test_ids(self) -> list[str]:
        seen: dict[str, None] = {}
        for run in self.runs:
            for test in run.tests:
                seen.setdefault(test, None)
        return list(seen)

    def test(self, test_id: str) -> tuple[float, float]:
        """A test's mean and spread over the runs; nan when a run did not
        score it."""
        values = [r.tests[test_id].score for r in self.runs if test_id in r.tests]
        if not values or any(math.isnan(v) for v in values):
            return math.nan, math.nan
        return mean_sd(values)

    def test_conditions(self, test_id: str) -> dict[str, tuple[float, float]]:
        per: dict[str, list[float]] = {}
        for run in self.runs:
            if test_id in run.tests:
                for cond, value in run.tests[test_id].condition_scores().items():
                    per.setdefault(cond, []).append(value)
        return {cond: mean_sd(values) for cond, values in per.items()}

    def cases(self, test_id: str) -> list[CaseScore]:
        """Each case of a test over the runs: the mean of its run times,
        scored against its reference; lowest score first, cases with no
        reference last."""
        pooled: dict[tuple[str, str], list[CaseScore]] = {}
        for run in self.runs:
            for case in run.tests.get(test_id, TestRun(test_id)).cases:
                pooled.setdefault((case.id, case.condition), []).append(case)
        out = []
        for (case_id, cond), scores in pooled.items():
            wrong = next((c.wrong for c in scores if c.wrong), "")
            times = [c.time for c in scores if not math.isnan(c.time)]
            time = statistics.fmean(times) if times else math.nan
            ref = scores[0].reference
            score = 0.0 if wrong else (case_score(ref, time) if ref is not None and times else None)
            out.append(CaseScore(case_id, test_id, cond, time, ref, score, wrong))
        return sorted(out, key=lambda c: (c.score is None, c.score if c.score is not None else 0))

    def unreferenced(self) -> list[str]:
        return sorted({reference_key(c.id, c.condition) for run in self.runs
                       for t in run.tests.values() for c in t.cases if c.reference is None and not c.wrong})


def js_mark(results: Mapping[str, MarkResult]) -> tuple[float, float] | None:
    """JS Mark's mean and spread over the runs, or None when a mark is
    missing, void or not scored. Run i's JS Mark is the weighted geometric
    mean of each mark's run i."""
    if any(key not in results or not results[key].scored for key in MARKS):
        return None
    count = min(len(results[key].runs) for key in MARKS)
    values = []
    for index in range(count):
        values.append(geomean([results[key].runs[index].score for key in MARKS],
                              [MARKS[key][1] for key in MARKS]))
    return mean_sd(values)


def change(before: tuple[float, float], after: tuple[float, float]) -> str:
    """How a comparison labels a change of (mean, spread): ``noise`` within
    twice the larger spread, else ``better`` or ``worse``."""
    delta = after[0] - before[0]
    if abs(delta) <= 2 * max(before[1], after[1]):
        return "noise"
    return "better" if delta > 0 else "worse"
