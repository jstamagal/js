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


def test_a_case_the_baseline_lacks_is_timed_and_in_no_score():
    # tool.a/new and tool.c are what the baseline's js cannot do
    run = score.mark_run("tool", [case("tool.a/x", [5] * 5), case("tool.a/new", [5] * 5), case("tool.b/z", [20] * 5),
                                  case("tool.c/new", [5] * 5)], {"tool.a/x": 10.0, "tool.b/z": 10.0})
    assert run.tests["tool.a"].score == pytest.approx(200)
    assert math.isnan(run.tests["tool.c"].score)
    assert run.score == pytest.approx(100)            # 200 and 50
    card = results.scorecard({"tool": score.MarkResult("tool", [run])}, {})
    assert card["marks"]["tool"]["score"] == pytest.approx(100)
    assert card["marks"]["tool"]["unreferenced"] == ["tool.a/new", "tool.c/new"]
    assert [c["time_ms"] for c in card["cases"]["tool.c"]] == [5]


def test_without_a_baseline_nothing_is_scored():
    result = score.MarkResult("tool", [score.mark_run("tool", [case("tool.a/x", [5] * 5)], {})])
    assert not result.void and not result.scored and math.isnan(result.mean)


def test_a_new_case_wrong_still_voids_its_mark():
    run = score.mark_run("tool", [case("tool.a/x", [5] * 5), case("tool.a/new", [], wrong="no")], {"tool.a/x": 10.0})
    assert run.void and run.score == 0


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


def test_js_marks_spread_is_the_marks_spreads_by_weight():
    # Tool Mark is 90 and 110 over two runs, the others 100 over three
    out = {key: score.MarkResult(key, [score.mark_run(key, [case(f"{key}.t/c", [10])], {f"{key}.t/c": 10.0})] * 3)
           for key in score.MARKS}
    out["tool"] = score.MarkResult("tool", [score.mark_run("tool", [case("tool.t/c", [1000 / value])], {"tool.t/c": 10.0})
                                            for value in (90, 110)])
    mean, spread = score.js_mark(out)
    assert mean == pytest.approx(100)
    assert spread == pytest.approx(0.25 * math.sqrt(200))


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


META = {"commit": {"sha": "a" * 40, "short": "a" * 8, "subject": "the old js", "dirty": False}, "bench": {},
        "machine": {"name": "ryzen-1", "python": "3.15.3"}, "profile": {"name": "full"}, "backend": "pty", "tests": [],
        "runs": 1, "started": "2026-12-24T01:02:03", "load": {"highest": 0.02, "noisy": False, "runs": {}}}


def _card(marks: dict[str, float], **meta) -> dict:
    return results.scorecard({m: _result(m, ms) for m, ms in marks.items()}, {**META, "baseline": {}, **meta})


@pytest.fixture
def kept(tmp_path, monkeypatch):
    monkeypatch.setattr(results, "BASELINES", tmp_path / "baselines")
    monkeypatch.setattr(results, "SCORES", tmp_path / "scores.md")
    return tmp_path


EVERY = dict.fromkeys(score.MARKS, 4.0)


def test_a_baseline_is_one_file_per_cpu_and_scores_its_own_run_100(kept):
    card = _card(EVERY)
    path = results.write_baseline(card)
    assert path == kept / "baselines" / "ryzen-1.json"
    baseline = results.load_baseline("ryzen-1")
    assert baseline["cases"]["tool.t/c"] == 4.0
    assert results.load_baseline("ryzen-2") == {"cases": {}}
    again = results.rescored(card, baseline)
    assert again["js_mark"]["score"] == pytest.approx(100)
    assert again["baseline"]["commit"]["sha"] == "a" * 40
    # and a js twice as fast 200
    assert results.rescored(_card(dict.fromkeys(score.MARKS, 2.0)), baseline)["js_mark"]["score"] == pytest.approx(200)


def test_a_mark_recorded_again_replaces_its_own_times_only(kept):
    results.write_baseline(_card(EVERY, load={"runs": {"tool": [0.3], "cli": [0.01]}}))
    assert results.load_baseline("ryzen-1")["load"]["noisy"]
    results.write_baseline(_card({"tool": 6.0}, load={"runs": {"tool": [0.02]}}))
    baseline = results.load_baseline("ryzen-1")
    assert (baseline["cases"]["tool.t/c"], baseline["cases"]["cli.t/c"]) == (6.0, 4.0)
    assert baseline["load"] == {"highest": 0.02, "noisy": False, "runs": {"tool": [0.02], "cli": [0.01]}}


def test_a_void_mark_is_no_baseline(kept):
    bad = score.MarkResult("tool", [score.mark_run("tool", [case("tool.t/c", [], wrong="no")], {})])
    with pytest.raises(SystemExit, match="void"):
        results.write_baseline(results.scorecard({"tool": bad}, META))
    assert not (kept / "baselines").exists()


def test_the_scores_table_has_one_line_per_commit_and_cpu(kept):
    results.write_baseline(_card(EVERY))
    baseline = results.load_baseline("ryzen-1")

    def add(ms: float, short: str, **meta) -> str:
        card = _card(dict.fromkeys(score.MARKS, ms), commit={**META["commit"], "short": short, "subject": "a | b"}, **meta)
        return results.add_score(results.rescored(card, baseline))

    add(4.0, "old")
    first = add(2.0, "new")
    again = add(1.0, "new", load={"highest": 0.4, "noisy": True, "runs": {}})
    lines = results.SCORES.read_text().splitlines()
    assert first not in lines and lines[-1] == again and sum("| ryzen-1 |" in line for line in lines) == 2
    assert again == ("| 2026-12-24 | new | ryzen-1 | 400 ±0 | 400 ±0 | 400 ±0 | 400 ±0 | 400 ±0 | **400 ±0** "
                     "| 40% noisy | a \\| b |")


@pytest.mark.parametrize("model, name", [
    ("AMD Ryzen 9 9950X 16-Core Processor", "ryzen-9950x"), ("AMD Ryzen 5 9600X 6-Core Processor", "ryzen-9600x"),
    ("AMD Ryzen 7 7840U w/ Radeon 780M Graphics", "ryzen-7840u"),
    ("Intel(R) Core(TM) i7-12700K", "core-i7-12700k"), ("13th Gen Intel(R) Core(TM) i9-13900K", "core-i9-13900k"),
    ("Intel(R) Xeon(R) CPU E5-2680 v4 @ 2.40GHz", "xeon-e5-2680-v4"), ("AMD EPYC 7763 64-Core Processor", "epyc-7763")])
def test_a_baseline_is_named_for_its_cpu(model, name):
    assert results.cpu_name(model) == name


def test_a_result_does_not_say_whose_machine_it_was_taken_on(tmp_path):
    import os
    import platform
    import pwd
    import socket

    who = pwd.getpwuid(os.getuid())
    said = f"ERROR: {who.pw_dir}/.cache/x of {who.pw_name} on {socket.gethostname()}: no such file"
    text = json.dumps({"machine": results.machine(), "commit": results.commit_of(results.REPO),
                       "wrong": results.anonymous(said)})
    assert "ERROR: ~/.cache/x of USER on HOST: no such file" in text
    for secret in (who.pw_dir, socket.gethostname(), platform.release(), str(results.REPO)):
        assert secret not in text


def test_scorecard_text_names_void_and_unscored_marks():
    void = score.MarkResult("tool", [score.mark_run("tool", [case("tool.t/c", [], wrong="bad output")], {})])
    text = report.scorecard(results.scorecard({"tool": void, "cli": _result("cli", 3.0)}, {}))
    assert "VOID" in text and "bad output" in text
    assert "not scored" in text


def test_repl_times_are_their_backends(kept):
    results.write_baseline(_card(EVERY, backend="evalterm"))
    baseline = results.load_baseline("ryzen-1")
    assert results.baseline_cases(baseline, "evalterm") == baseline["cases"]
    assert "repl.t/c" not in results.baseline_cases(baseline, "pty")
    with pytest.raises(SystemExit, match="needs every mark"):
        results.write_baseline(_card({"repl": 4.0}))
