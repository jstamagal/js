"""A case, and how the child process samples one.

A case is one thing js does, fired with real data: ``sample()`` does it once
and returns how long it took (ms, or a list of times when one sample times
several things, as each worker one start began) and why its result was
wrong ("" when right). ``prepare()`` runs before every sample and is not timed. Each case is
sampled once untimed first, then until it has ``SAMPLES_MIN`` samples and
either ``SAMPLES_MAX`` or ``CASE_BUDGET_MS`` of sampling; a slow one stops
at ``CASE_LONG_MS``.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

SAMPLES_MIN = 5
SAMPLES_MAX = 30
CASE_BUDGET_MS = 60.0
CASE_LONG_MS = 1500.0


@dataclass
class Case:
    id: str                                   # "<mark>.<test>/<case>"
    sample: Callable[[], tuple[float, str]]
    prepare: Callable[[], None] | None = None
    samples_min: int = SAMPLES_MIN
    samples_max: int = SAMPLES_MAX
    warm: bool = True                         # one untimed sample first
    covers: dict[str, Any] = field(default_factory=dict)   # what it exercises, for completeness
    finish: Callable[[], None] | None = None  # after the last sample: stop what the case left running

    @property
    def test(self) -> str:
        return self.id.split("/", 1)[0]


def slug(text: str) -> str:
    out = "".join(c.lower() if c.isalnum() else "-" for c in text)
    while "--" in out:
        out = out.replace("--", "-")
    return out.strip("-")


def measure(case: Case) -> tuple[list[float], str]:
    """The case's timed samples and the first wrong result seen."""
    samples: list[float] = []
    wrong = ""
    if case.warm:
        if case.prepare:
            case.prepare()
        _ms, wrong = case.sample()
        if wrong:
            return [], wrong
    spent = 0.0
    while (len(samples) < case.samples_min and spent < CASE_LONG_MS) or (
            len(samples) < case.samples_max and spent < CASE_BUDGET_MS):
        if case.prepare:
            case.prepare()
        started = time.perf_counter()
        ms, wrong = case.sample()
        spent += (time.perf_counter() - started) * 1000
        if wrong:
            return samples, wrong
        # a sample may time several things at once (each worker a start began)
        samples.extend(ms if isinstance(ms, list) else [ms])
    return samples, ""


def matches(test_or_case: str, patterns: list[str]) -> bool:
    """Whether a test id is selected by ``--test`` patterns: an exact id, a
    glob, or a prefix up to a separator (``tool`` selects every Tool Mark
    test, ``repl.fold`` both folding tests)."""
    import fnmatch

    if not patterns:
        return True
    for pattern in patterns:
        pattern = ALIASES.get(pattern, pattern)
        if fnmatch.fnmatchcase(test_or_case, pattern):
            return True
        if test_or_case == pattern or test_or_case.startswith(pattern + ".") or test_or_case.startswith(pattern + "-"):
            return True
    return False


# Names the spec uses for a group of tests.
ALIASES = {"repl.folding": "repl.fold-*"}
