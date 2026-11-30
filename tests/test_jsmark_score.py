"""JS Mark's arithmetic (bench/jsmark/jsmark/score.py, results.py): what the
spec fixes about a case, a test, a mark and JS Mark, and when a score is
not given at all."""

from __future__ import annotations

import json
import math
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "bench" / "jsmark"))

from jsmark import report, results, score  # noqa: E402
from jsmark.score import CaseRun  # noqa: E402


def case(cid: str, samples, wrong: str = "", condition: str = "") -> CaseRun:
    return CaseRun(cid, cid.split("/", 1)[0], list(samples), wrong, condition)


def test_case_time_is_mean_of_p50_and_p95():
    samples = list(range(1, 101))
    assert score.case_time(samples) == pytest.approx((50.5 + 95.05) / 2)
    assert math.isnan(score.case_time([]))


def test_case_score_is_reference_over_measured():
    assert score.case_score(10.0, 5.0) == pytest.approx(200)
    assert score.case_score(10.0, 40.0) == pytest.approx(25)


def test_geomean_and_weights():
    assert score.geomean([4, 16]) == pytest.approx(8)
    assert score.geomean([100, 100], [0.9, 0.1]) == pytest.approx(100)
    assert score.geomean([1, 0, 5]) == 0.0
    assert math.isnan(score.geomean([]))


def test_test_is_geomean_of_cases_and_mark_of_tests():
    ref = {"tool.a/x": 10.0, "tool.a/y": 10.0, "tool.b/z": 10.0}
    run = score.mark_run("tool", [case("tool.a/x", [5] * 5), case("tool.a/y", [20] * 5),
                                  case("tool.b/z", [2.5] * 5)], ref)
    assert run.tests["tool.a"].score == pytest.approx(100)      # 200 and 50
    assert run.tests["tool.b"].score == pytest.approx(400)
    # the mark is over tests, not cases: a test with many cases does not outweigh one with few
    assert run.score == pytest.approx(200)


def test_repl_test_is_geomean_of_its_three_conditions():
    ref = {f"repl.t/c@{c}": 10.0 for c in score.CONDITIONS}
    cases = [case("repl.t/c", [10] * 3, condition="idle"), case("repl.t/c", [5] * 3, condition="hammered"),
             case("repl.t/c", [20] * 3, condition="deep")]
    run = score.mark_run("repl", cases, ref)
    assert run.tests["repl.t"].condition_scores() == pytest.approx({"idle": 100, "hammered": 200, "deep": 50})
    assert run.tests["repl.t"].score == pytest.approx(100)


def test_wrong_case_scores_zero_and_voids_mark_and_js_mark():
    ref = {"tool.a/x": 10.0, "tool.a/y": 10.0}
    run = score.mark_run("tool", [case("tool.a/x", [5] * 5), case("tool.a/y", [], wrong="output differs")], ref)
    assert run.tests["tool.a"].score == 0
    assert [c.id for c in run.void] == ["tool.a/y"]
    result = score.MarkResult("tool", [run])
    assert result.void and math.isnan(result.mean)
    assert result.void_reasons == ["tool.a/y: output differs"]
    others = {k: score.MarkResult(k, [score.mark_run(k, [case(f"{k}.t/c", [10] * 5)], {f"{k}.t/c": 10.0})])
              for k in score.MARKS if k != "tool"}
    assert score.js_mark({**others, "tool": result}) is None


@pytest.mark.parametrize("samples", [[], [0.0], [5.0, -1.0], [5.0, math.nan]])
def test_a_sample_that_is_not_a_positive_time_is_wrong(samples):
    run = score.mark_run("tool", [case("tool.a/x", samples)], {"tool.a/x": 10.0})
    assert run.void and run.score == 0


def test_a_reference_that_is_not_positive_is_no_reference():
    run = score.mark_run("tool", [case("tool.a/x", [5] * 5)], {"tool.a/x": 0.0})
    assert run.tests["tool.a"].cases[0].score is None


def test_a_partial_reference_gives_no_test_mark_or_js_mark_score():
    # one case of a test referenced, one not: the test is not scored from the one
    run = score.mark_run("tool", [case("tool.a/x", [5] * 5), case("tool.a/y", [5] * 5),
                                  case("tool.b/z", [5] * 5)], {"tool.a/x": 10.0, "tool.b/z": 10.0})
    assert math.isnan(run.tests["tool.a"].score)
    assert run.tests["tool.b"].score == pytest.approx(200)
    assert math.isnan(run.score)
    result = score.MarkResult("tool", [run])
    assert not result.void and not result.scored and math.isnan(result.mean)
    assert result.unreferenced() == ["tool.a/y"]
    card = results.scorecard({"tool": result}, {})
    assert card["marks"]["tool"]["score"] is None
    assert card["marks"]["tool"]["tests"]["tool.a"]["score"] is None


def test_a_repl_condition_without_reference_leaves_the_test_unscored():
    ref = {"repl.t/c@idle": 10.0, "repl.t/c@hammered": 10.0}
    cases = [case("repl.t/c", [10] * 3, condition=c) for c in score.CONDITIONS]
    assert math.isnan(score.mark_run("repl", cases, ref).tests["repl.t"].score)


def test_a_repl_run_with_one_condition_only_scores_that_condition():
    run = score.mark_run("repl", [case("repl.t/c", [10], condition="idle")], {"repl.t/c@idle": 10.0})
    assert run.tests["repl.t"].condition_scores() == pytest.approx({"idle": 100})
    assert math.isnan(run.tests["repl.t"].score)
    assert math.isnan(run.score)


def test_reference_key_names_the_condition():
    assert score.reference_key("repl.t/c", "deep") == "repl.t/c@deep"
    assert score.reference_key("tool.read/x") == "tool.read/x"


def test_js_mark_weights_and_spread():
    assert sum(w for _n, w in score.MARKS.values()) == pytest.approx(1.0)
    assert {k: w for k, (_n, w) in score.MARKS.items()} == {
        "repl": 0.35, "tool": 0.25, "agent": 0.15, "cli": 0.15, "prompt": 0.10}
    per_mark = {"repl": 200.0, "tool": 100.0, "agent": 100.0, "cli": 100.0, "prompt": 100.0}
    out = {}
    for key, value in per_mark.items():
        runs = [score.mark_run(key, [case(f"{key}.t/c", [10 * 100 / value] * 5)], {f"{key}.t/c": 10.0})
                for _ in range(3)]
        out[key] = score.MarkResult(key, runs)
    mean, spread = score.js_mark(out)
    assert mean == pytest.approx(math.exp(0.35 * math.log(200) + 0.65 * math.log(100)))
    assert spread == pytest.approx(0)


def test_change_within_twice_the_spread_is_noise():
    assert score.change((100, 2), (103, 2)) == "noise"
    assert score.change((100, 2), (105, 2)) == "better"
    assert score.change((100, 2), (95, 1)) == "worse"


def test_mean_and_spread_over_runs():
    assert score.mean_sd([140, 146]) == pytest.approx((143, math.sqrt(18)))
    assert score.mean_sd([5]) == (5, 0.0)


def _result(mark: str, value: float, cid: str | None = None) -> score.MarkResult:
    cid = cid or f"{mark}.t/c"
    return score.MarkResult(mark, [score.mark_run(mark, [case(cid, [value] * 5)], {})])


def test_write_reference_is_one_commit(tmp_path):
    path = tmp_path / "reference.json"
    meta_a = {"commit": {"sha": "a" * 40}}
    results.write_reference({"tool": _result("tool", 4.0)}, meta_a, path, whole=True)
    # a partial run of the same commit adds its cases
    results.write_reference({"cli": _result("cli", 6.0)}, meta_a, path)
    assert json.loads(path.read_text())["cases"] == {"tool.t/c": 4.0, "cli.t/c": 6.0}
    # a partial run of another commit cannot relabel it
    with pytest.raises(ValueError, match="another commit"):
        results.write_reference({"cli": _result("cli", 7.0)}, {"commit": {"sha": "b" * 40}}, path)
    # a whole run of another commit replaces it
    results.write_reference({"cli": _result("cli", 7.0)}, {"commit": {"sha": "b" * 40}}, path, whole=True)
    written = json.loads(path.read_text())
    assert written["cases"] == {"cli.t/c": 7.0} and written["commit"]["sha"] == "b" * 40


def test_write_reference_refuses_a_void_mark(tmp_path):
    bad = score.MarkResult("tool", [score.mark_run("tool", [case("tool.t/c", [], wrong="no")], {})])
    with pytest.raises(ValueError, match="void"):
        results.write_reference({"tool": bad}, {"commit": {"sha": "a"}}, tmp_path / "r.json", whole=True)


def test_scorecard_text_names_void_and_unscored_marks():
    void = score.MarkResult("tool", [score.mark_run("tool", [case("tool.t/c", [], wrong="bad output")], {})])
    text = report.scorecard(results.scorecard({"tool": void, "cli": _result("cli", 3.0)}, {}))
    assert "VOID" in text and "bad output" in text
    assert "not scored" in text


def test_repl_reference_is_its_backends():
    reference = {"backend": "evalterm", "cases": {"repl.t/c@idle": 3.0, "tool.read/x": 1.0}}
    assert results.reference_cases(reference, "evalterm") == reference["cases"]
    assert results.reference_cases(reference, "pty") == {"tool.read/x": 1.0}


def test_partial_reference_cannot_relabel_old_repl_times(tmp_path):
    path = tmp_path / "reference.json"
    repl = _result("repl", 4.0)
    results.write_reference({"repl": repl}, {"backend": "evalterm"}, path, whole=True)
    updated = results.write_reference({"tool": _result("tool", 6.0)}, {"backend": "pty"}, path)
    assert updated["backend"] == "evalterm"
    assert results.reference_cases(updated, "pty") == {"tool.t/c": 6.0}
    with pytest.raises(ValueError, match="changing the backend requires every mark"):
        results.write_reference({"repl": repl}, {"backend": "pty"}, path)
