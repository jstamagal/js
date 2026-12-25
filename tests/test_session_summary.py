"""The session summary: the box /stats and the REPL's exit print, and the
lines a `js -p --debug` run ends with, summed from the chat's own records."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from turn_driver import config, js, reply

from js import (
    commit_cli,
    fset,
    memory,
    messages as msgs,
    microcompact,
    paths,
    prompt_run,
    repl,
    repl_session_commands,
    runtime,
    session_summary,
    usage,
)
from js.repl_state import ReplState

START = 1_800_000_000.0
NOW = START + 600


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    monkeypatch.setattr(usage, "_TOTALS", {})
    monkeypatch.setattr(session_summary.time, "time", lambda: NOW)
    with fset.held():
        yield


def _append(path: Path, record: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as stream:
        stream.write(json.dumps(record) + "\n")


def _message(path: Path, ts: float, message: dict) -> None:
    _append(path, {"kind": "message", "version": 1, "ts": ts, "message": message})


def _tool_batch(path: Path, ts: float, results: list[tuple[str, str]], took: float) -> None:
    """An assistant message calling `shell` once per result, and the results
    ``took`` seconds later."""
    calls = [{"id": f"c{ts}-{i}", "type": "function",
              "function": {"name": "shell", "arguments": json.dumps({"command": "true"})}}
             for i in range(len(results))]
    _message(path, ts, {"role": "assistant", "content": "", "tool_calls": calls})
    for call, (_kind, text) in zip(calls, results, strict=True):
        _message(path, ts + took, {"role": "tool", "tool_call_id": call["id"], "name": "shell", "content": text})


def _call(model="gpt-5", provider="openai", input_tokens=1_000_000, output=100_000, read=400_000):
    return usage.call_usage(SimpleNamespace(input_tokens=input_tokens, output_tokens=output, cache_read_tokens=read,
                                            cache_write_tokens=0, reasoning_tokens=0, raw=None),
                            model=model, provider_id=provider, at=START)


OK = "fine\n[exit 0, 0.1s]"
FAILED = "boom\n[exit 2, 0.1s]"


def _chat(tmp_path: Path) -> tuple[Path, Path]:
    """A chat whose run made one gpt-5 call of its own, one unpriced call,
    two tool calls (one failed), and started a subagent that made one gpt-5
    call charged to both chats, as `usage.record` charges it."""
    chat = tmp_path / "var" / "sessions" / "-proj" / "repl-2026-12-17-16-01"
    parent = chat / "session.jsonl"
    child = chat / paths.AGENTS_DIR / "subagents__do-01" / "session.jsonl"
    _append(parent, {"kind": "session_metadata", "ts": START, "agent": "defaultagent"})
    _message(parent, START + 1, {"role": "user", "content": "go"})
    usage.charge(parent, _call(), ts=START + 5, seconds=4.0)
    _tool_batch(parent, START + 6, [("ok", OK), ("failed", FAILED)], took=3.0)
    usage.charge(parent, _call(model="no-such-model-xyz", provider=None), ts=START + 20, seconds=2.0)
    _append(child, {"kind": "session_metadata", "ts": START + 30, "agent": "subagents/do"})
    _tool_batch(child, START + 31, [("ok", OK)], took=1.0)
    sub = _call(input_tokens=200_000, output=10_000, read=100_000)
    for path in (child, parent):
        usage.charge(path, sub, ts=START + 40, seconds=5.0)
    return parent, child


def test_the_totals_add_up_from_the_records_subagent_included(tmp_path):
    parent, _child = _chat(tmp_path)

    summary = session_summary.collect(parent, START)

    rows = {(row.model, row.subagent): row.tally for row in summary.rows}
    assert set(rows) == {("gpt-5", False), ("no-such-model-xyz", False), ("gpt-5", True)}
    assert rows[("gpt-5", True)].calls == 1 and rows[("gpt-5", True)].input_tokens == 200_000
    assert rows[("gpt-5", False)].calls == 1 and rows[("gpt-5", False)].input_tokens == 1_000_000
    # The parent's own running totals already hold the subagent's call: the
    # summary's rows add up to them, the subagent's call counted once.
    recorded = usage.load(parent)
    total = summary.total
    assert (total.calls, total.input_tokens, total.output_tokens, total.cache_read_tokens) == (
        recorded.calls, recorded.input_tokens, recorded.output_tokens, recorded.cache_read_tokens)
    assert total.cost == pytest.approx(recorded.cost)
    assert (summary.tools.calls, summary.tools.failed) == (2, 1)
    assert (summary.subagent_tools.calls, summary.subagent_tools.failed) == (1, 0)
    assert summary.subagent_runs == {"subagents/do": 1}
    # API time is the main chat's recorded call seconds; tool time from the
    # call to its last result, parallel calls once.
    assert summary.api_s == pytest.approx(6.0)
    assert summary.tool_s == pytest.approx(3.0)
    assert summary.wall_s == pytest.approx(600)


def _unpriced_rows(count: int) -> msgs.Said:
    rows = msgs.SUMMARY_ROWS_ONE if count == 1 else msgs.SUMMARY_ROWS_MANY
    return msgs.SUMMARY_UNPRICED.said(rows=rows.said(count=str(count)))


def test_cost_and_cache_savings_are_js_s_own_prices(tmp_path):
    parent, _child = _chat(tmp_path)

    summary = session_summary.collect(parent, START)

    main = next(r for r in summary.rows if r.model == "gpt-5" and not r.subagent)
    # models.dev: openai gpt-5 is $1.25 in, $0.125 cache read, $10 out per million.
    assert main.tally.cost == pytest.approx(_call().cost) == pytest.approx(0.6 * 1.25 + 0.4 * 0.125 + 0.1 * 10)
    assert main.savings == pytest.approx(0.4 * (1.25 - 0.125))
    sub = next(r for r in summary.rows if r.subagent)
    assert sub.savings == pytest.approx(0.1 * (1.25 - 0.125))
    assert summary.savings == pytest.approx(0.5 * 1.125)
    text = "\n".join(fset.to_plain(line) for line in session_summary.box_runs(summary))
    total = main.tally.cost + sub.tally.cost
    without = total + summary.savings
    assert msgs.SUMMARY_TOTAL.words(
        cost=session_summary._money(total), unpriced=_unpriced_rows(1), saved=session_summary._money(0.5 * 1.125),
        share=session_summary._percent(0.5 * 1.125, without), without=session_summary._money(without)) in text


def test_an_unpriced_model_shows_tokens_and_no_cost_and_the_total_counts_it(tmp_path):
    parent, _child = _chat(tmp_path)

    summary = session_summary.collect(parent, START)
    lines = [fset.to_plain(line) for line in session_summary.box_runs(summary)]

    [row] = [line for line in lines if "no-such-model-xyz" in line]
    assert "$" not in row and msgs.SUMMARY_NO_PRICE.words() in row
    assert msgs.SUMMARY_REQS_ONE.words(count="1") in row and session_summary.format_tokens(1_000_000) in row
    assert _unpriced_rows(1).words() in "\n".join(lines)
    assert summary.total.unpriced_calls == 1


def test_a_run_counts_only_records_from_its_start(tmp_path):
    parent, _child = _chat(tmp_path)

    summary = session_summary.collect(parent, START + 30)

    assert [(r.model, r.subagent) for r in summary.rows] == [("gpt-5", True)]
    assert summary.tools.calls == 0
    assert summary.resumed


def test_a_clearing_counts_no_call_again(tmp_path):
    """It saves every message after the first cleared result once more: those
    of the runs before this one, and this run's own."""
    session = tmp_path / "s" / "session.jsonl"
    long = "x" * 1000
    _tool_batch(session, START - 60, [("ok", long + OK), ("bad", long + FAILED)], took=5)
    _tool_batch(session, START + 10, [("ok", long + OK), ("bad", long + FAILED)], took=5)
    cfg = config(tmp_path, session_file=session)
    messages = memory.load_replay_messages(session)

    cleared, _ = microcompact.clear_for_budget(messages, cfg=cfg, trigger={}, over_budget=lambda: True)
    _tool_batch(session, START + 100, [("ok", OK)], took=2)

    assert cleared == 3
    summary = session_summary.collect(session, START)
    assert (summary.tools.calls, summary.tools.failed, summary.tool_s) == (3, 1, 7.0)


def _repl(parent: Path):
    cfg = config(parent.parent, session_file=parent, agent_id="defaultagent", model="gpt-5", provider_id="openai")
    state = ReplState(messages=[{"role": "user", "content": "go"}])
    state.started = START
    return cfg, state


def test_stats_prints_the_box_the_exit_prints_and_the_live_cost_and_messages(tmp_path, monkeypatch, capsys):
    parent, _child = _chat(tmp_path)
    monkeypatch.setattr(paths, "sessions_root", lambda: tmp_path / "var" / "sessions")
    cfg, state = _repl(parent)

    repl_session_commands._cmd_stats("", state, cfg)
    shown = capsys.readouterr().out
    repl.print_exit_summary(cfg, state)
    at_exit = capsys.readouterr().out

    for box in (shown, at_exit):
        assert msgs.SUMMARY_CHAT.words(chat="repl-2026-12-17-16-01") in box
        assert msgs.SUMMARY_RESUME.words(command=repl.resume_command(cfg, state)) in box
        assert msgs.SUMMARY_TOOLS.words(calls=msgs.SUMMARY_CALLS_MANY.said(count="2"), ok="1", failed="1",
                                        rate=session_summary._rate(session_summary.ToolCount(2, 1))) in box
    live = usage.totals(parent)
    assert live.calls == 3
    cost = msgs.COST_PARTLY_PRICED.said(cost=usage.format_dollars(live.cost), calls=msgs.plural(1, "call"))
    assert msgs.COST_TOTAL.line(colour=False, calls=msgs.plural(3, "call"), cost=cost) in shown
    for model, calls, cost in (("gpt-5", 2, usage.format_dollars(live.cost)),
                               ("no-such-model-xyz", 1, msgs.COST_UNPRICED.words())):
        assert any(model in line and str(msgs.plural(calls, "call")) in line and cost in line
                   for line in shown.splitlines()), model
    assert msgs.TURNS_COUNT.line(colour=False, messages=msgs.plural(1, "message")) in shown


def test_stats_in_a_session_that_is_not_saved_says_so_and_prints_its_totals(capsys):
    cfg, state = _repl(Path(os.devnull))
    usage.forget(cfg.session_file)  # a new process has charged nothing

    repl_session_commands._cmd_stats("", state, cfg)

    out = capsys.readouterr().out
    for said in (msgs.SUMMARY_NOT_SAVED.line(colour=False), msgs.COST_NONE.line(colour=False),
                 msgs.TURNS_COUNT.line(colour=False, messages=msgs.plural(1, "message"))):
        assert said in out


def test_the_exit_prints_only_the_resume_line_when_the_run_made_no_call(tmp_path, monkeypatch, capsys):
    parent, _child = _chat(tmp_path)
    cfg, state = _repl(parent)
    state.started = NOW
    assert fset.set_entry("SUMMARY_TOP", "THE_BOX") is None

    repl.print_exit_summary(cfg, state)

    out = capsys.readouterr().out
    assert msgs.RESUME_HINT.text(command="") in out and "THE_BOX" not in out


def test_an_fset_format_and_a_colour_role_change_the_next_box(tmp_path, monkeypatch, capsys):
    parent, _child = _chat(tmp_path)
    monkeypatch.setattr(session_summary.msgs, "is_terminal", lambda stream: True)
    monkeypatch.delenv("NO_COLOR", raising=False)

    session_summary.print_box(parent, START)
    before = capsys.readouterr().out
    assert fset.set_entry("SUMMARY_BAR_FILL", "#") is None
    assert fset.set_entry("COLOR_SUMMARY_MONEY", "#123456") is None
    session_summary.print_box(parent, START)
    after = capsys.readouterr().out

    full_bar = "#" * len(msgs.SUMMARY_BAR.words())
    assert "\x1b[38;2;18;52;86m" in after and "\x1b[38;2;18;52;86m" not in before
    assert full_bar in fset.plain(after) and full_bar not in fset.plain(before)


def test_a_role_code_names_a_colour_entry_or_is_refused():
    assert fset.format_error("%{COLOR_DIM}x", 0) is None
    assert fset.format_error("%{*COLOR_DIM}x", 0) is None
    assert fset.format_error("%{*NOT_A_COLOUR}x", 0) is not None
    assert fset.format_error("%{colour_summary_money}x", 0) is None
    assert fset.format_error("%{NOT_A_COLOUR}x", 0) is not None


# --- js -p --debug --------------------------------------------------------------

def _prompt(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("JS_DEFAULT_AGENT", raising=False)
    monkeypatch.delenv("JS_SESSION", raising=False)
    monkeypatch.setattr(runtime.model_client, "stream_model_async", lambda **_k: reply(text="DONE_OK"))
    monkeypatch.setattr(session_summary.time, "time", __import__("time").time)


def _run_lines(text: str) -> list[str]:
    """The line of each model called once that the end of a `-p --debug` run draws."""
    return [line for line in text.splitlines() if msgs.RUN_CALLS_ONE.words(count="1") in line]


def test_a_prompt_run_under_debug_ends_with_the_summary_on_stderr(monkeypatch, tmp_path, capsys):
    _prompt(monkeypatch, tmp_path)

    assert js(monkeypatch, "--session", "done", "--debug", "-p", "Reply with DONE_OK") == 0

    captured = capsys.readouterr()
    # One line for the one model called, so the summary came once.
    assert len(_run_lines(captured.err)) == 1
    assert not _run_lines(captured.out)
    assert msgs.SUMMARY_REQS_ONE.words(count="1") not in captured.out + captured.err


@pytest.mark.parametrize("flags", [(), ("--json", "--debug")])
def test_a_prompt_run_without_debug_or_under_json_prints_no_summary(monkeypatch, tmp_path, capsys, flags):
    _prompt(monkeypatch, tmp_path)

    js(monkeypatch, "--session", "quiet", *flags, "-p", "Reply with DONE_OK")

    captured = capsys.readouterr()
    assert not _run_lines(captured.out + "\n" + captured.err)


# --- counts read right in one and in many ----------------------------------------------

def _one_of_each(tmp_path: Path) -> Path:
    """A run with one tool call, one priced and one unpriced model call, and
    one subagent run with one tool call."""
    chat = tmp_path / "var" / "sessions" / "-proj" / "repl-2026-12-17-16-02"
    parent = chat / "session.jsonl"
    child = chat / paths.AGENTS_DIR / "subagents__do-01" / "session.jsonl"
    _tool_batch(parent, START + 1, [("ok", OK)], took=1.0)
    usage.charge(parent, _call(), ts=START + 5, seconds=1.0)
    usage.charge(parent, _call(model="no-such-model-xyz", provider=None), ts=START + 6, seconds=1.0)
    _append(child, {"kind": "session_metadata", "ts": START + 7, "agent": "subagents/do"})
    _tool_batch(child, START + 8, [("ok", OK)], took=1.0)
    return parent


def _plain(lines) -> list[str]:
    return [fset.to_plain(line) for line in lines]


def test_a_count_of_one_reads_singular_and_more_reads_plural(tmp_path):
    summary = session_summary.collect(_one_of_each(tmp_path), START)

    box = "\n".join(_plain(session_summary.box_runs(summary)))
    one_call = msgs.SUMMARY_CALLS_ONE.said(count="1")
    all_ok = {"calls": one_call, "ok": "1", "failed": "0", "rate": session_summary._rate(summary.tools)}
    assert summary.tools.rate == summary.subagent_tools.rate == 1
    assert msgs.SUMMARY_TOOLS.words(**all_ok) in box
    assert msgs.SUMMARY_SUBAGENTS.words(runs=msgs.SUMMARY_RUNS_ONE.said(count="1"), **all_ok) in box
    assert msgs.SUMMARY_REQS_ONE.words(count="1") in box
    assert _unpriced_rows(1).words() in box
    run = _plain(session_summary.run_runs(summary))
    assert msgs.RUN_TOOL_CALLS_MANY.words(count="2") in "\n".join(run)
    assert msgs.RUN_MODELS_ONE.words(count="1") in "\n".join(run)
    models = [line for line in run if "gpt-5" in line or "no-such-model-xyz" in line]
    assert len(models) == 2 and all(msgs.RUN_CALLS_ONE.words(count="1") in line for line in models)

    parent, _child = _chat(tmp_path / "more")
    usage.charge(parent, _call(model="other-unpriced-xyz", provider=None), ts=START + 50)
    more = session_summary.collect(parent, START)
    box = "\n".join(_plain(session_summary.box_runs(more)))
    assert msgs.SUMMARY_CALLS_MANY.words(count="2") in box and _unpriced_rows(2).words() in box
    run = "\n".join(_plain(session_summary.run_runs(more)))
    assert msgs.RUN_TOOL_CALLS_MANY.words(count="3") in run and msgs.RUN_MODELS_MANY.words(count="2") in run


def test_the_counted_words_are_fset_formats(tmp_path):
    summary = session_summary.collect(_one_of_each(tmp_path), START)

    assert fset.set_entry("SUMMARY_REQS_ONE", "$0- request") is None
    assert fset.set_entry("RUN_TOOL_CALLS_MANY", "$0- tools run") is None

    assert "1 request" in "\n".join(_plain(session_summary.box_runs(summary)))
    assert "2 tools run" in "\n".join(_plain(session_summary.run_runs(summary)))


# --- bold -----------------------------------------------------------------------------

def test_bold_is_drawn_where_a_format_asks_for_it(tmp_path, monkeypatch, capsys):
    parent, _child = _chat(tmp_path)
    monkeypatch.setattr(session_summary.msgs, "is_terminal", lambda stream: True)
    monkeypatch.delenv("NO_COLOR", raising=False)
    bold = r"\x1b\[1m(?:\x1b\[[\d;]*m)*"

    def drawn(total: str) -> tuple[str, list[str]]:
        """The total's line under the format ``total``, and the other lines."""
        assert fset.set_entry("SUMMARY_TOTAL", total) is None
        session_summary.print_box(parent, START)
        lines = capsys.readouterr().out.splitlines()
        [line] = [line for line in lines if "SUM" in fset.plain(line)]
        return line, [other for other in lines if other != line]

    starred, others = drawn("%{COLOR_SUMMARY_LABEL}SUM %{*COLOR_SUMMARY_MONEY}$0")
    unstarred, same_others = drawn("%{COLOR_SUMMARY_LABEL}SUM %{COLOR_SUMMARY_MONEY}$0")

    assert re.search(bold + r"\$\d", starred) and not re.search(bold + "SUM", starred)
    assert re.search(r"\$\d", unstarred) and not re.search(bold + r"\$\d", unstarred)
    assert fset.plain(starred) == fset.plain(unstarred)
    # The other lines keep their own formats' bold.
    assert others == same_others


# --- only a plain js -p --debug ------------------------------------------------------------

def test_a_run_through_prompt_run_in_a_side_mode_prints_no_summary(monkeypatch, tmp_path, capsys):
    _prompt(monkeypatch, tmp_path)

    assert prompt_run.run("Reply with DONE_OK", debug=True, session="side") == 0

    assert not _run_lines(capsys.readouterr().err)


def test_js_commit_under_d_prints_no_summary(monkeypatch, tmp_path, capsys):
    _prompt(monkeypatch, tmp_path)
    target = tmp_path / "work"
    target.mkdir()
    (target / "work.txt").write_text("hello\n")

    commit_cli.run_commit(str(target), debug=True, model="cpa/claude-opus-5-5")

    captured = capsys.readouterr()
    # The commit chat made a model call: a plain -p --debug run would sum it.
    charged = [path for path in tmp_path.rglob("session.jsonl") if usage.load(path).calls]
    assert charged
    assert not _run_lines(captured.out + "\n" + captured.err)


def test_a_model_call_a_tool_made_is_api_time_only(tmp_path):
    session = tmp_path / "s" / "session.jsonl"
    _tool_batch(session, START + 10, [("ok", OK)], took=10)
    usage.charge(session, _call(), ts=START + 18, seconds=6)
    usage.charge(session, _call(), ts=START + 17, seconds=4)

    summary = session_summary.collect(session, START)
    assert (summary.api_s, summary.tool_s) == (pytest.approx(6.0), pytest.approx(4.0))
