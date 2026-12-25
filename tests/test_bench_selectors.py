"""--bench SELECTOR: which benchmarks a selector names, the order repeated
--bench flags run in, and resuming a run that ended early."""

from __future__ import annotations

import csv
import json
import os
import re
import shlex
from pathlib import Path

import pytest

from js import bench, cli, memory, messages as msgs, session_store, snippets


def _agent(name: str, numbers, *, prompt_only: bool = False) -> Path:
    directory = Path(os.environ["HOME"]) / ".js" / "etc" / "agents" / name
    directory.mkdir(parents=True)
    (directory / "01-prompt.md").write_text(f"You are {name}.", encoding="utf-8")
    if not prompt_only:
        for number in numbers:
            (directory / f"{number:02d}-case-{number}-benchmark.md").write_text(
                f"{name} case {number:02d}", encoding="utf-8")
    return directory


@pytest.fixture
def bucket(tmp_path, monkeypatch):
    """A `benchmarks` bucket shaped like the owner's: category agents, mixes,
    and an agent with no benchmark files; plus top-level codebench agents."""
    monkeypatch.chdir(tmp_path)
    _agent("benchmarks", (), prompt_only=True)
    _agent("benchmarks/web-art", range(1, 4))
    _agent("benchmarks/web-teaching", range(1, 3))
    _agent("benchmarks/games", range(1, 3))
    _agent("benchmarks/mix1", range(1, 10))
    _agent("benchmarks/mix2", range(1, 10))
    _agent("benchmarks/notes", (), prompt_only=True)
    _agent("codebench", range(1, 17))
    _agent("codebench3", range(1, 4))


def _picked(selectors) -> list[tuple[str, list[str]]]:
    return [(block.agent, [case.name[:2] for case in block.benchmarks]) for block in bench.select(selectors)]


@pytest.mark.parametrize(("selectors", "expected"), [
    (["benchmarks/web*"], [("benchmarks/web-art", ["01", "02", "03"]), ("benchmarks/web-teaching", ["01", "02"])]),
    (["benchmarks/mix1,benchmarks/mix2"], [("benchmarks/mix1", [f"{n:02d}" for n in range(1, 10)]),
                                           ("benchmarks/mix2", [f"{n:02d}" for n in range(1, 10)])]),
    (["benchmarks/mix1:02..06,benchmarks/mix2:03..07"], [("benchmarks/mix1", ["02", "03", "04", "05", "06"]),
                                                         ("benchmarks/mix2", ["03", "04", "05", "06", "07"])]),
    (["benchmarks/*:01"], [("benchmarks/games", ["01"]), ("benchmarks/mix1", ["01"]), ("benchmarks/mix2", ["01"]),
                           ("benchmarks/web-art", ["01"]), ("benchmarks/web-teaching", ["01"])]),
    (["benchmarks/*:01..02"], [("benchmarks/games", ["01", "02"]), ("benchmarks/mix1", ["01", "02"]),
                               ("benchmarks/mix2", ["01", "02"]), ("benchmarks/web-art", ["01", "02"]),
                               ("benchmarks/web-teaching", ["01", "02"])]),
    (["codebench3"], [("codebench3", ["01", "02", "03"])]),
    (["codebench:03..06"], [("codebench", ["03", "04", "05", "06"])]),
    # Range edges: one number written both ends, the last file, and 1 for 01.
    (["codebench:16..16"], [("codebench", ["16"])]),
    (["codebench:15..16"], [("codebench", ["15", "16"])]),
    (["codebench:1"], [("codebench", ["01"])]),
    # Spaces around items, and an item of the same agent joining its block.
    ([" codebench3:01 , codebench3:03 "], [("codebench3", ["01", "03"])]),
    # Several --bench flags run in the order given.
    (["codebench3:02", "benchmarks/web-art:01"], [("codebench3", ["02"]), ("benchmarks/web-art", ["01"])]),
])
def test_selector_names_the_benchmarks(bucket, selectors, expected):
    assert _picked(selectors) == expected


def test_a_glob_matches_every_agent_in_its_bucket_with_benchmarks(bucket):
    # The bucket itself and notes, which have no benchmark files, are skipped.
    assert [agent for agent, _ in _picked(["benchmarks/*"])] == [
        "benchmarks/games", "benchmarks/mix1", "benchmarks/mix2", "benchmarks/web-art", "benchmarks/web-teaching"]


def test_a_glob_with_no_agent_that_has_benchmarks_is_an_error(bucket):
    with pytest.raises(ValueError, match="benchmarks/no"):
        bench.select(["benchmarks/no*"])
    with pytest.raises(ValueError, match="notes"):
        bench.select(["benchmarks/notes*"])


def test_a_named_agent_without_benchmarks_is_an_error(bucket):
    with pytest.raises(ValueError, match=re.escape(msgs.NO_BENCHMARKS.text(agent="benchmarks/notes"))):
        bench.select(["benchmarks/notes"])
    # An agent that does not exist is not said to have no benchmarks.
    with pytest.raises(ValueError, match="nowhere") as caught:
        bench.select(["nowhere"])
    assert str(caught.value) != msgs.NO_BENCHMARKS.text(agent="nowhere")


@pytest.mark.parametrize("pick", ["03-06", "3-6"])
def test_a_dash_range_is_refused_with_the_dotted_form(bucket, pick):
    with pytest.raises(ValueError) as caught:
        bench.select([f"codebench:{pick}"])
    assert str(caught.value) == msgs.BENCH_PICK_DASH.text(
        item=f"codebench:{pick}", pick=pick, range=pick.replace("-", ".."))


@pytest.mark.parametrize("pick", ["", "x", "03..", "..05", "03...05", "03,05"])
def test_a_malformed_pick_is_refused(bucket, pick):
    with pytest.raises(ValueError):
        bench.select([f"codebench:{pick}"])


def test_a_backwards_range_is_refused(bucket):
    with pytest.raises(ValueError, match="06..03"):
        bench.select(["codebench:06..03"])


def test_an_empty_item_is_refused(bucket):
    with pytest.raises(ValueError):
        bench.select(["codebench3,,codebench"])
    with pytest.raises(ValueError):
        bench.select(["codebench3,"])


def test_a_pick_that_matches_no_file_names_the_agent_and_its_numbers(bucket):
    with pytest.raises(ValueError) as caught:
        bench.select(["codebench3:04..09"])
    assert "codebench3" in str(caught.value)
    assert all(number in str(caught.value) for number in ("01", "02", "03"))
    with pytest.raises(ValueError, match="benchmarks/games"):
        bench.select(["benchmarks/*:03"])


def test_duplicate_numbers_make_a_pick_ambiguous(bucket):
    duplicated = _agent("dupes", (1, 2))
    (duplicated / "02-other-benchmark.md").write_text("another 02", encoding="utf-8")
    with pytest.raises(ValueError) as caught:
        bench.select(["dupes:01"])
    assert "02-case-2-benchmark" in str(caught.value) and "02-other-benchmark" in str(caught.value)
    # Without a pick every file runs, as a plain --bench always has.
    assert len(bench.select(["dupes"])[0].benchmarks) == 3


# --- Running ------------------------------------------------------------------

def _record_turns(monkeypatch, *, interrupt: str | None = None, fail: str | None = None):
    """Stub the model turn: record each call's agent, model, last message and
    directory; a prompt holding `interrupt` saves half an answer and is
    interrupted, one holding `fail` raises a provider error. Each fires once."""
    seen: list[dict] = []
    fired: set[str] = set()

    async def turn(cfg, system, messages, telemetry, **kw):
        last = messages[-1]["content"]
        seen.append({"agent": cfg.agent_id, "model": cfg.model, "last": last, "cwd": Path.cwd(),
                     "history": [message["content"] for message in messages]})
        if interrupt and interrupt in last and interrupt not in fired:
            fired.add(interrupt)
            messages.append({"role": "assistant", "content": "half an answer"})
            raise KeyboardInterrupt
        if fail and fail in last and fail not in fired:
            fired.add(fail)
            raise RuntimeError("provider said no")
        messages.append({"role": "assistant", "content": f"answer to {last}"})

    monkeypatch.setattr(cli.runtime, "run_turn_async", turn)
    return seen


def test_repeated_bench_flags_run_one_after_another_in_order(bucket, monkeypatch, tmp_path):
    seen = _record_turns(monkeypatch)
    assert cli.main(["--bench", "codebench3:02", "--bench", "benchmarks/web-art:01,codebench3:01",
                     "--bench", "codebench3:01", "-m", "offline-test-model", "-q",
                     "--stats-json", "stats.json"]) == 0
    assert [call["last"] for call in seen] == [
        "codebench3 case 02", "benchmarks/web-art case 01", "codebench3 case 01", "codebench3 case 01"]
    assert {call["model"] for call in seen} == {"offline-test-model"}
    payload = json.loads((tmp_path / "stats.json").read_text())
    assert payload["agent"] == "codebench3:02,benchmarks/web-art:01,codebench3:01,codebench3:01"
    rows = payload["benchmarks"]
    assert [(row["agent"], row["name"][:2]) for row in rows] == [
        ("codebench3", "02"), ("benchmarks/web-art", "01"), ("codebench3", "01"), ("codebench3", "01")]
    # One run directory; a benchmark named twice has a chat of its own each time.
    assert len({Path(row["session"]).parent for row in rows}) == 1
    assert [Path(row["session"]).name for row in rows] == [
        "codebench3-02-case-2-benchmark", "benchmarks__web-art-01-case-1-benchmark",
        "codebench3-01-case-1-benchmark", "codebench3-01-case-1-benchmark-2"]
    assert not any(row["resumed"] for row in rows)


def test_a_bad_selector_runs_nothing(bucket, monkeypatch, capsys):
    seen = _record_turns(monkeypatch)
    assert cli.main(["--bench", "codebench3", "--bench", "codebench:3-6", "-q"]) == 2
    assert seen == []
    assert msgs.BENCH_PICK_DASH.text(item="codebench:3-6", pick="3-6", range="3..6") in capsys.readouterr().err


# The line that gives the command that resumes a run, however it is worded.
_RESUME = re.compile(re.escape(msgs.RESUME_HINT.line(colour=False, command="\0")).replace("\0", "(js .*)"))


def _resume_command(err: str) -> list[str]:
    (command,) = _RESUME.findall(err)
    return shlex.split(command)[1:]


def test_an_interrupted_run_resumes_where_it_stopped(bucket, monkeypatch, tmp_path, capsys):
    seen = _record_turns(monkeypatch, interrupt="codebench case 04")
    first = ["--bench", "codebench:02..05", "-q", "--extra", "BENCH_FRESH_DIR=benchmark",
             "--stats-json", "stats.json", "--stats-csv", "stats.csv"]
    assert cli.main(first) == 130
    assert [call["last"] for call in seen] == ["codebench case 02", "codebench case 03", "codebench case 04"]
    ran = seen[0]["model"]
    interrupted = json.loads((tmp_path / "stats.json").read_text())["benchmarks"][-1]
    assert interrupted["error"] == "interrupted" and not interrupted["ok"]
    resume = _resume_command(capsys.readouterr().err)
    run = json.loads((tmp_path / "stats.json").read_text())["session"]
    assert resume[resume.index("--session") + 1] == run
    assert resume[:2] == ["--bench", "codebench:02..05"]
    assert "--stats-json" in resume and "BENCH_FRESH_DIR=benchmark" in resume
    # The run goes on where it was, whatever the settings say by then.
    monkeypatch.setenv("JS_MODEL", "another-model")

    seen.clear()
    assert cli.main(resume) == 0
    # 02 and 03 finished and are skipped; 04 goes on from its saved chat, in
    # its own directory; 05 runs fresh.
    continued, fresh = seen
    assert continued["history"][:2] == ["codebench case 04", "half an answer"]
    assert len(continued["history"]) == 3 and continued["last"] == snippets.render("bench-resume")
    assert continued["cwd"] == Path(interrupted["directory"])
    assert {call["model"] for call in seen} == {ran}
    assert fresh["last"] == "codebench case 05" and fresh["history"] == ["codebench case 05"]
    payload = json.loads((tmp_path / "stats.json").read_text())
    assert payload["session"] == run
    rows = {row["name"][:2]: row for row in payload["benchmarks"]}
    assert list(rows) == ["02", "03", "04", "05"]
    assert all(row["ok"] for row in rows.values())
    assert [rows[n]["resumed"] for n in rows] == [False, False, True, False]
    assert rows["04"]["session"] == interrupted["session"]
    csv_rows = list(csv.DictReader((tmp_path / "stats.csv").read_text().splitlines()))
    assert [(row["agent"], row["resumed"]) for row in csv_rows] == [
        ("codebench", "False"), ("codebench", "False"), ("codebench", "True"), ("codebench", "False")]
    # The continued chat keeps the interrupted work, then the rest of its turn.
    chat = session_store.project_folder(tmp_path) / rows["04"]["session"] / "session.jsonl"
    contents = [message["content"] for message in memory.load_replay_messages(chat)]
    assert contents[:2] == ["codebench case 04", "half an answer"]
    assert contents[-1].startswith("answer to")
    assert memory.bench_result(chat)["resumed"] is True
    assert not _RESUME.search(capsys.readouterr().err)


def test_a_failed_benchmark_is_continued_and_the_rest_left_alone(bucket, monkeypatch, tmp_path, capsys):
    seen = _record_turns(monkeypatch, fail="codebench3 case 02")
    assert cli.main(["--bench", "codebench3", "-q", "--stats-json", "stats.json"]) == 1
    # A provider error ends that benchmark, not the run.
    assert [call["last"] for call in seen] == ["codebench3 case 01", "codebench3 case 02", "codebench3 case 03"]
    resume = _resume_command(capsys.readouterr().err)
    seen.clear()
    assert cli.main(resume) == 0
    # The failed one ended on its prompt: it is sent again as it was saved.
    assert [call["history"] for call in seen] == [["codebench3 case 02"]]
    rows = json.loads((tmp_path / "stats.json").read_text())["benchmarks"]
    assert [row["resumed"] for row in rows] == [False, True, False]
    assert all(row["ok"] for row in rows)


def test_session_names_a_bench_run_or_is_refused(bucket, monkeypatch, capsys):
    seen = _record_turns(monkeypatch)
    assert cli.main(["--bench", "codebench3", "-q", "--session", "bench-2020-01-01-00-00"]) == 2
    assert cli.main(["--bench", "codebench3", "-q", "--session", "not-a-run"]) == 2
    assert seen == []
    err = capsys.readouterr().err
    assert msgs.BENCH_RUN_NOT_FOUND.words(session="bench-2020-01-01-00-00") in err
    assert msgs.BENCH_RUN_NOT_FOUND.words(session="not-a-run") in err


def test_a_finished_run_resumed_runs_nothing_again(bucket, monkeypatch, tmp_path):
    seen = _record_turns(monkeypatch)
    assert cli.main(["--bench", "codebench3:01..02", "-q", "--stats-json", "stats.json"]) == 0
    run = json.loads((tmp_path / "stats.json").read_text())["session"]
    seen.clear()
    assert cli.main(["--bench", "codebench3", "-q", "--stats-json", "stats.json", "--session", run]) == 0
    # The selector grew: only the benchmark the run has not got runs.
    assert [call["last"] for call in seen] == ["codebench3 case 03"]
    rows = json.loads((tmp_path / "stats.json").read_text())["benchmarks"]
    assert [row["name"][:2] for row in rows] == ["01", "02", "03"]


def test_lock_takes_each_agent_a_selector_runs(bucket, monkeypatch):
    from js import agent_lock

    locked = []
    monkeypatch.setattr(agent_lock, "acquire", locked.append)
    _record_turns(monkeypatch)
    assert cli.main(["--lock", "--bench", "benchmarks/web*:01", "--bench", "benchmarks/web-art:02", "-q",
                     "--stats-json", "stats.json"]) == 0
    assert locked == ["benchmarks/web-art", "benchmarks/web-teaching"]
