"""What js costs, from the files `run.py --counts` writes.

    python bench/jsmark/counts.py A        # what each mark and test costs, and the dearest cases
    python bench/jsmark/counts.py A B      # B over A: each mark, each test, the cases that got dearer

Numbers are millions of user-mode instructions; a case counts as its cheaper
sample. A test's number is the geometric mean of its cases, a mark's that of
its tests.
"""

from __future__ import annotations

import json
import math
import sys
from collections import defaultdict

DEAREST = 25
DEARER = 1.03                    # less than this is the noise of a case


def load(path: str) -> tuple[str, dict[str, float]]:
    with open(path, encoding="utf-8") as f:
        head, *rows = [json.loads(line) for line in f]
    cases: dict[str, float] = {}
    for row in rows:
        cases[row["id"]] = min(cases.get(row["id"], math.inf), row["ins"] / 1e6)
    name = head["commit"][:10] + (" with uncommitted changes" if head["dirty"] else "")
    return f"{path}: {name} {head['subject'][:60]}", cases


def mean(values) -> float:
    values = list(values)
    return math.exp(sum(map(math.log, values)) / len(values))


def by_test(cases: dict[str, float]) -> dict[str, dict[str, float]]:
    """Mark to test to its geometric mean, a REPL test for each condition."""
    tests = defaultdict(list)
    for case, value in cases.items():
        test, _, name = case.partition("/")
        tests[test + name[name.rfind("@"):] if "@" in name and case.startswith("repl.") else test].append(value)
    marks: dict[str, dict[str, float]] = defaultdict(dict)
    for test, values in tests.items():
        marks[test.split(".")[0]][test] = mean(values)
    return marks


def main(paths: list[str]) -> int:
    if len(paths) not in (1, 2):
        print(__doc__)
        return 2
    (name, before), *rest = [load(path) for path in paths]
    print(name)
    if rest:
        name, after = rest[0]
        print(name)
        shared = before.keys() & after.keys()
        ratio = {case: after[case] / before[case] for case in before if case in shared}
        for title, one, other in (("only in A", before, after), ("only in B", after, before)):
            if missing := sorted(one.keys() - other.keys()):
                print(f"{title}: {len(missing)} cases ({', '.join(missing[:5])}{', ...' if len(missing) > 5 else ''})")
    shown, form = (ratio, "{:7.3f}") if rest else (before, "{:9.1f}")
    for mark, tests in by_test(shown).items():
        print(f"\n{form.format(mean(tests.values()))}  {mark} mark{', B over A' if rest else ''}")
        for test, value in sorted(tests.items(), key=lambda t: -t[1]):
            print(f"{form.format(value)}    {test}")
    print(f"\nthe {DEAREST} dearest cases" + (" of B" if rest else ""))
    now = after if rest else before
    for case in sorted(now, key=now.get, reverse=True)[:DEAREST]:
        was = f"  was {before[case]:.1f}" if rest and case in before else ""
        print(f"{now[case]:9.1f}  {case}{was}")
    if rest:
        dearer = sorted((c for c in ratio if ratio[c] > DEARER), key=ratio.get, reverse=True)
        print(f"\n{len(dearer)} of {len(ratio)} cases got dearer")
        for case in dearer:
            print(f"{ratio[case]:7.3f}  {case}  {before[case]:.1f} to {after[case]:.1f}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
