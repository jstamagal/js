"""--cap: the values it takes, what a call spends of it, the stop it takes
once when one runs out, the status bar field, and a -p run it stops: by its
tokens and by its time, exit 124, the session saved."""

from __future__ import annotations

import asyncio
import dataclasses
import signal
import threading
import time

import ai
import ai.types.usage
import pytest
from test_agent_messages import _agent
from turn_driver import js, reply

from js import messages as msgs, run_cap, runtime, session_store, status_bar, usage as usage_mod
from js.memory import load_replay_messages
from js.run_cap import Caps, Limit, RunCap


@pytest.fixture(autouse=True)
def _no_cap_left_behind():
    yield
    run_cap.end()


@pytest.mark.parametrize("word, kind, amount", [
    ("90s", "time", 90), ("60m", "time", 3600), ("2h", "time", 7200), ("1.5h", "time", 5400),
    ("100k", "tokens", 100_000), ("100K", "tokens", 100_000), ("1.5M", "tokens", 1_500_000),
    ("5000", "tokens", 5000),
])
def test_a_number_with_s_m_or_h_is_time_and_any_other_is_tokens(word, kind, amount):
    caps = run_cap.parse([word])
    limit = getattr(caps, kind)
    other = caps.tokens if kind == "time" else caps.time
    assert (limit.word, limit.amount, other) == (word, amount, None)


def test_both_kinds_hold_and_of_one_kind_the_smaller_does():
    caps = run_cap.parse(["60m", "100k", "90s", "2M"])
    assert (caps.time.word, caps.tokens.word) == ("90s", "100k")


@pytest.mark.parametrize("word", ["5x", "m", "k", "-5", "0", "0s", "0.4", "10 m", "1e3", ""])
def test_a_word_that_is_no_cap_is_refused(word):
    with pytest.raises(ValueError):
        run_cap.parse([word])


def test_a_call_spends_its_uncached_input_cache_writes_and_output_not_its_cache_reads():
    call = usage_mod.CallUsage(model="m", provider=None, input_tokens=19_562, cache_read_tokens=17_118,
                               cache_write_tokens=2_443, output_tokens=136, reasoning_tokens=93)
    assert run_cap.counted(call) == 19_562 - 17_118 + 136


def _call(tokens: int) -> usage_mod.CallUsage:
    return usage_mod.CallUsage(model="m", provider=None, input_tokens=tokens)


def test_the_token_cap_takes_its_stop_once_when_spent():
    cap = RunCap(Caps(tokens=Limit("1k", 1000)))
    stops, meters = [], []
    cap.arm(lambda: stops.append(cap.ran_out), on_call=lambda: meters.append(cap.tokens_left()))
    cap.charge(_call(600))
    assert stops == [] and cap.tokens_left() == 400
    cap.charge(_call(600))
    cap.charge(_call(600))
    assert stops == [cap.caps.tokens]
    assert meters == [400, 0, 0]
    message, fields = cap.ran_out_line()
    assert message is msgs.CAP_RAN_OUT_TOKENS and fields["cap"] == "1k"


def test_a_cap_spent_before_it_is_armed_stops_at_arming_and_a_disarmed_one_never():
    cap = RunCap(Caps(tokens=Limit("10", 10)))
    cap.charge(_call(50))
    stops = []
    cap.arm(lambda: stops.append("stop"))
    assert stops == ["stop"]
    later = RunCap(Caps(tokens=Limit("10", 10)))
    later.arm(lambda: stops.append("late"))
    later.disarm()
    later.charge(_call(50))
    assert stops == ["stop"] and later.ran_out is later.caps.tokens


def test_the_time_cap_runs_out_on_its_own():
    cap = RunCap(Caps(time=Limit("0.05s", 0.05)))
    stopped = threading.Event()
    cap.arm(stopped.set)
    cap.start_timer()
    assert stopped.wait(5)
    assert cap.ran_out is cap.caps.time and cap.seconds_left() == 0
    assert cap.ran_out_line()[0] is msgs.CAP_RAN_OUT_TIME


def test_what_is_left_gives_a_js_started_in_its_place_the_rest_of_the_budget():
    now = [100.0]
    cap = RunCap(Caps(time=Limit("60s", 60), tokens=Limit("1k", 1000)), clock=lambda: now[0])
    cap.charge(_call(250))
    now[0] += 20.5
    assert cap.argv() == ["--cap", "40s", "--cap", "750"]
    assert run_cap.parse(cap.argv()[1::2]) == Caps(time=Limit("40s", 40), tokens=Limit("750", 750))


def test_every_call_usage_records_reaches_the_run_cap(tmp_path):
    cap = run_cap.start(Caps(tokens=Limit("1M", 1_000_000)))
    usage = ai.types.usage.Usage(input_tokens=300, output_tokens=20, cache_read_tokens=100)
    usage_mod.record(usage, model="m", provider_id=None, session_file=tmp_path / "s.jsonl")
    # A call with nowhere to charge it still spends the cap.
    usage_mod.record(usage, model="m", provider_id=None)
    assert cap.spent == 2 * 220
    run_cap.end()
    assert usage_mod.call_observer is None and run_cap.active() is None


def test_the_status_bar_shows_what_is_left_of_the_cap():
    run_cap.start(Caps(time=Limit("60m", 3600), tokens=Limit("100k", 100_000)))
    text = run_cap.status_text()
    bar = dict(clock="23:59", provider="cpa", model="claude-fable-5-1", context_tokens=121000, phase="",
               output_tokens=None, throbber="", agent_id="defaultagent", session_short="b61643c8",
               cache_pct=100)
    assert msgs.STATUS_CAP.words(left=text) in status_bar.status_line(120, **bar, cap=text)
    assert "cap " not in status_bar.status_line(120, **bar)


# -- a -p run its cap stops ---------------------------------------------------------


def _session(tmp_path, name: str):
    return session_store.folder_for(tmp_path) / name / "session.jsonl"


def _model(monkeypatch, *, tokens: int, seconds: float = 0.0, calls_max: int = 1000):
    """A model that answers each call with a tool call, spending ``tokens``
    of input and 10 of output after ``seconds``: the turn goes on until
    something stops it, or fails on the call past ``calls_max``."""
    calls = []

    async def stream(**kwargs):
        calls.append(len(calls))
        assert len(calls) <= calls_max
        await asyncio.sleep(seconds)
        return dataclasses.replace(reply((f"c{len(calls)}", "look", "{}")),
                                   usage=ai.types.usage.Usage(input_tokens=tokens, output_tokens=10))

    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream)
    return calls


def test_a_token_cap_stops_a_p_run_as_c_does_and_exits_124(tmp_path, monkeypatch, capsys):
    _agent(tmp_path, monkeypatch, {})
    calls = _model(monkeypatch, tokens=400)

    assert js(monkeypatch, "--session", "kept", "--cap", "1k", "-p", "look") == run_cap.EXIT

    err = capsys.readouterr().err
    assert len(calls) == 3
    # A meter line after each call: 410 tokens each, of 1,000.
    for left in ("590 tokens", "180 tokens", "0 tokens"):
        assert msgs.CAP_LEFT.text(left=left) in err
    assert msgs.CAP_RAN_OUT_TOKENS.text(cap="1k", spent="1,230") in err
    assert msgs.TURN_INTERRUPTED.text() not in err
    roles = [m["role"] for m in load_replay_messages(_session(tmp_path, "kept"))]
    assert roles[:1] == ["user"] and "assistant" in roles


def test_a_cap_stops_a_p_run_that_ignores_sigint(tmp_path, monkeypatch):
    # As a shell script starts `js -p … &`.
    _agent(tmp_path, monkeypatch, {})
    calls = _model(monkeypatch, tokens=400, calls_max=8)
    before = signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        assert js(monkeypatch, "-n", "--cap", "1k", "-p", "look") == run_cap.EXIT
    finally:
        signal.signal(signal.SIGINT, before)
    assert len(calls) == 3


def test_a_time_cap_stops_a_p_run_waiting_on_the_model(tmp_path, monkeypatch, capsys):
    _agent(tmp_path, monkeypatch, {})
    _model(monkeypatch, tokens=1, seconds=30)
    started = time.monotonic()

    assert js(monkeypatch, "-n", "--cap", "0.5s", "-p", "look") == run_cap.EXIT

    assert time.monotonic() - started < 10
    assert msgs.CAP_RAN_OUT_TIME.text(cap="0.5s", elapsed="0s") in capsys.readouterr().err


@pytest.mark.parametrize("mode", [["--loop", "3"], ["--commit"], ["--bench", "x"]])
def test_a_cap_with_a_mode_that_is_not_the_repl_or_p_is_refused(tmp_path, monkeypatch, mode):
    _agent(tmp_path, monkeypatch, {})
    with pytest.raises(SystemExit) as exit_:
        js(monkeypatch, "--cap", "60m", *mode, "-p", "look")
    assert exit_.value.code == 2
    assert run_cap.active() is None
