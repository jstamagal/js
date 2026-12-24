"""The scorecard and the comparison, as text, from scorecard data
(`results.scorecard`)."""

from __future__ import annotations

from . import score


def _n(value) -> str:
    return "-" if value is None else f"{value:.0f}"


def _ms(value) -> str:
    if value is None:
        return "-"
    return f"{value:.3g} ms" if value < 100 else f"{value:.0f} ms"


def mark_line(name: str, mark: dict) -> str:
    if mark.get("void"):
        return f"{name:<14} VOID"
    if mark.get("score") is None:
        return f"{name:<14} -  (not scored)"
    return f"{name:<14} {_n(mark['score'])} ±{_n(mark['spread'])}"


def load_line(load: dict) -> str:
    said = f"other programs took up to {load['highest']:.0%} of the machine during a run"
    return f"NOISY: {said}; run it again when the machine is free" if load["noisy"] else said


def scorecard(card: dict, *, cases: int = 3) -> str:
    out: list[str] = []
    commit = card.get("commit", {})
    machine = card.get("machine", {})
    profile = card.get("profile", {})
    ref = card.get("baseline")
    out.append(f"commit     {commit.get('short', '?')} {commit.get('subject', '')}"
               + ("  (uncommitted changes)" if commit.get("dirty") else ""))
    out.append(f"machine    {machine.get('name', '?')}: {machine.get('threads', '?')} threads, "
               f"{machine.get('memory_mb', 0) // 1024} GB, Python {machine.get('python', '?')}")
    out.append(f"profile    {profile.get('name', '?')}: {profile.get('description', '')}")
    if ref:
        out.append(f"baseline   100 is {ref['commit']['short']} on this CPU, recorded {ref['recorded']}"
                   + (" on a busy machine" if ref["load"]["noisy"] else ""))
    else:
        out.append(f"baseline   none for {machine.get('name', '?')}: cases are timed, not scored. "
                   "Record one: just jsmark --record-baseline")
    out.append(f"runs       {', '.join(f'{mark} {n}' for mark, n in card.get('runs', {}).items())}; "
               f"REPL backend {card.get('backend', '-')}")
    if load := card.get("load"):
        out.append(f"load       {load_line(load)}")
    out.append("")
    total = card.get("js_mark")
    marks = card.get("marks", {})
    if total is not None:
        out.append(f"{'JS Mark':<14} {_n(total['score'])} ±{_n(total['spread'])}")
    else:
        missing = [score.MARKS[k][0] for k in score.MARKS if k not in marks]
        void = [m["name"] for m in marks.values() if m.get("void")]
        unscored = [m["name"] for m in marks.values() if not m.get("void") and m.get("score") is None]
        why = (f"void: {', '.join(void)}" if void else
               f"not every mark ran (missing {', '.join(missing)})" if missing else
               f"not scored: {', '.join(unscored)}")
        out.append(f"{'JS Mark':<14} {'VOID' if void else '-'}  ({why})")
    for key in score.MARKS:
        if key not in marks:
            continue
        mark = marks[key]
        out.append("")
        out.append(mark_line(mark["name"], mark))
        for reason in mark.get("void_reasons", [])[:20]:
            out.append(f"    VOID because {reason}")
        for test_id, test in mark["tests"].items():
            short = test_id.split(".", 1)[1] if "." in test_id else test_id
            line = f"  {short:<26} {_n(test['score']):>6} ±{_n(test['spread']):<4} {test['cases']:>4} cases"
            conds = test.get("conditions") or {}
            if conds:
                line += "   " + "  ".join(f"{c} {_n(v['score'])}" for c, v in conds.items())
            if ref and test.get("unreferenced"):
                line += f"   ({test['unreferenced']} not in the baseline)"
            out.append(line)
            for case in test.get("lowest", [])[:cases]:
                where = case["id"].split("/", 1)[-1] + (f"@{case['condition']}" if case["condition"] else "")
                if case.get("wrong"):
                    out.append(f"      {where:<38} WRONG: {case['wrong'][:120]}")
                elif case.get("score") is not None:
                    out.append(f"      {where:<38} {_n(case['score']):>6}  {_ms(case['time_ms']):>10}  "
                               f"ref {_ms(case['reference_ms'])}")
        if ref and mark.get("unreferenced"):
            out.append(f"  ({len(mark['unreferenced'])} cases are not in the baseline: timed, not scored)")
    return "\n".join(out)


def comparison(before: dict, after: dict) -> str:
    """Each mark's change from ``before`` to ``after``, and each test's;
    a change within twice the spread is noise."""
    out = [f"before  {before.get('commit', {}).get('short', '?')} {before.get('commit', {}).get('subject', '')}",
           f"after   {after.get('commit', {}).get('short', '?')} {after.get('commit', {}).get('subject', '')}", ""]
    for name, card in (("before", before), ("after", after)):
        if card.get("load", {}).get("noisy"):
            out.insert(-1, f"{name} is {load_line(card['load'])}")
    if before.get("machine", {}).get("name") != after.get("machine", {}).get("name"):
        out.insert(-1, "the two ran on different CPUs, each scored against its own baseline")

    def row(name: str, b: dict | None, a: dict | None, indent: str = "") -> str:
        if not b or not a or b.get("score") is None or a.get("score") is None:
            return f"{indent}{name:<28} {'-' if not b else _n(b.get('score')):>6} -> {'-' if not a else _n(a.get('score')):>6}"
        label = score.change((b["score"], b.get("spread") or 0), (a["score"], a.get("spread") or 0))
        pct = (a["score"] - b["score"]) / b["score"] * 100 if b["score"] else 0
        return (f"{indent}{name:<28} {_n(b['score']):>6} ±{_n(b.get('spread')):<4} -> {_n(a['score']):>6} "
                f"±{_n(a.get('spread')):<4} {pct:+6.1f}%  {label}")

    out.append(row("JS Mark", before.get("js_mark"), after.get("js_mark")))
    for key in score.MARKS:
        b, a = before.get("marks", {}).get(key), after.get("marks", {}).get(key)
        if not b and not a:
            continue
        name = (a or b)["name"]
        if (a or {}).get("void") or (b or {}).get("void"):
            out.append(f"{name:<28} {'VOID' if (b or {}).get('void') else _n((b or {}).get('score')):>6} -> "
                       f"{'VOID' if (a or {}).get('void') else _n((a or {}).get('score')):>6}")
        else:
            out.append(row(name, b, a))
        tests = list(dict.fromkeys([*(b or {}).get("tests", {}), *(a or {}).get("tests", {})]))
        for test in tests:
            out.append(row(test, (b or {}).get("tests", {}).get(test), (a or {}).get("tests", {}).get(test), "  "))
    return "\n".join(out)
