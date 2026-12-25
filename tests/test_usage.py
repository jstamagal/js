"""Session usage: tokens and cost per model call, totals that survive resume,
/stats, and the status bar's session figure."""

from __future__ import annotations

import asyncio
import json
import threading
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import ai
import ai.types.usage
import pytest
from repl_driver import run_async
from turn_driver import config, reply

from js import (
    compaction_summary,
    model_client,
    runtime,
    usage,
)
from js.toolkit.core import ToolContext
from js.toolkit.registry import build_default_registry


@pytest.fixture(autouse=True)
def fresh_totals(monkeypatch):
    monkeypatch.setattr(usage, "_TOTALS", {})


def _usage(input_tokens=0, output_tokens=0, cache_read=None, cache_write=None, reasoning=None, raw=None):
    return ai.types.usage.Usage(input_tokens=input_tokens, output_tokens=output_tokens,
                                cache_read_tokens=cache_read, cache_write_tokens=cache_write,
                                reasoning_tokens=reasoning, raw=raw)


def _reply(text="", calls=(), use=None):
    return reply(*calls, text=text, usage=use)


def _run(cfg, monkeypatch, replies, context=None):
    replies = iter(replies)
    monkeypatch.setattr(runtime.model_client, "stream_model_async", lambda **kw: next(replies))
    messages = [{"role": "user", "content": "go"}]
    asyncio.run(runtime.run_turn_async(cfg, "system", messages, runtime.Telemetry(None),
                                       tool_registry=build_default_registry(),
                                       tool_context=context or ToolContext(cwd=cfg.session_file.parent),
                                       suppress_output=True))
    return messages


def _priced_cfg(tmp_path):
    cfg = replace(config(tmp_path), model="gpt-5", provider_id="openai")
    cfg.session_file.parent.mkdir(parents=True, exist_ok=True)
    return cfg


# --- one call ----------------------------------------------------------------------

def test_a_priced_call_costs_fresh_input_cached_input_and_output_at_their_rates():
    # models.dev prices openai:gpt-5 at $1.25 in, $0.125 cache read, $10 out per million.
    call = usage.call_usage(_usage(1_000_000, 100_000, cache_read=400_000), model="gpt-5", provider_id="openai")

    assert (call.input_tokens, call.output_tokens, call.cache_read_tokens) == (1_000_000, 100_000, 400_000)
    assert call.cost == pytest.approx(0.6 * 1.25 + 0.4 * 0.125 + 0.1 * 10)


def test_anthropic_cache_writes_count_as_input_and_cost_the_write_rate():
    # The SDK's Anthropic usage leaves cache writes out of input_tokens.
    raw = {"input_tokens": 1000, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 2000}
    call = usage.call_usage(_usage(1000, 0, cache_read=0, cache_write=2000, raw=raw),
                            model="claude-sonnet-5", provider_id="anthropic")

    assert call.input_tokens == 3000
    assert call.cache_write_tokens == 2000
    assert call.cost == pytest.approx((1000 * 2.0 + 2000 * 2.5) / 1_000_000)


def test_a_cache_write_kept_for_an_hour_costs_twice_the_input():
    raw = {"cache_creation_input_tokens": 3000,
           "cache_creation": {"ephemeral_5m_input_tokens": 1000, "ephemeral_1h_input_tokens": 2000}}
    call = usage.call_usage(_usage(0, 0, cache_write=3000, raw=raw), model="claude-sonnet-5", provider_id="anthropic")

    assert call.cost == pytest.approx((1000 * 2.5 + 2000 * 4.0) / 1_000_000)


def test_xai_charges_the_higher_price_from_its_edge_on():
    # docs.grok.com: requests that reach 200K prompt tokens. Everybody else's edge is the last cheap prompt.
    below, at = (usage.call_usage(_usage(prompt, 0), model="grok-4.7", provider_id="xai").cost
                 for prompt in (199_999, 200_000))
    assert at > 1.5 * below


def test_a_model_the_catalog_does_not_price_counts_tokens_only():
    call = usage.call_usage(_usage(500, 20), model="no-such-model-anywhere", provider_id="openai")

    assert (call.input_tokens, call.output_tokens) == (500, 20)
    assert call.cost is None


def test_local_model_named_like_an_api_model_is_not_charged_the_api_price():
    call = usage.call_usage(_usage(500, 20), model="gpt-5", provider_id="llama.cpp")

    assert (call.input_tokens, call.output_tokens) == (500, 20)
    assert call.cost == 0


def test_a_price_tier_applies_over_its_minimum_context():
    tiers = [type("T", (), dict(min_context=0, input=1.0, output=2.0, cache_read=None, cache_write=None)),
             type("T", (), dict(min_context=200_000, input=10.0, output=20.0, cache_read=None, cache_write=None))]
    tokens = {"input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0}

    assert usage.call_cost({**tokens, "input_tokens": 1_000_000}, tiers) == pytest.approx(10.0)
    assert usage.call_cost({**tokens, "input_tokens": 100_000}, tiers) == pytest.approx(0.1)
    assert usage.call_cost({**tokens, "input_tokens": 200_000}, tiers) == pytest.approx(0.2)
    assert usage.call_cost({**tokens, "input_tokens": 200_001}, tiers) == pytest.approx(2.00001)


# --- session totals ----------------------------------------------------------------

def test_every_model_call_of_a_turn_adds_to_the_session_totals(tmp_path, monkeypatch):
    cfg = _priced_cfg(tmp_path)
    target = tmp_path / "f.txt"
    target.write_text("x\n", encoding="utf-8")
    _run(cfg, monkeypatch, [
        _reply(calls=[("c1", "read", json.dumps({"file_path": str(target)}))],
               use=_usage(1000, 50, cache_read=200, reasoning=10)),
        _reply(text="done", use=_usage(3000, 70, cache_read=1000)),
    ])

    live = usage.totals(cfg.session_file)
    assert live.calls == 2
    assert (live.input_tokens, live.output_tokens) == (4000, 120)
    assert (live.cache_read_tokens, live.reasoning_tokens) == (1200, 10)
    expected = ((800 + 2000) * 1.25 + 1200 * 0.125 + 120 * 10) / 1_000_000
    assert live.cost == pytest.approx(expected)
    assert live.by_model["gpt-5"].calls == 2


def test_totals_survive_resume(tmp_path, monkeypatch):
    cfg = _priced_cfg(tmp_path)
    _run(cfg, monkeypatch, [_reply(text="one", use=_usage(100, 10))])
    before = usage.totals(cfg.session_file).as_dict()

    usage.forget(cfg.session_file)  # a new process knows only the file
    assert usage.totals(cfg.session_file).as_dict() == before

    _run(cfg, monkeypatch, [_reply(text="two", use=_usage(200, 20))])
    usage.forget(cfg.session_file)
    resumed = usage.totals(cfg.session_file)
    assert (resumed.calls, resumed.input_tokens, resumed.output_tokens) == (2, 300, 30)


def test_usage_records_stay_off_the_conversation(tmp_path, monkeypatch):
    from js import memory

    cfg = _priced_cfg(tmp_path)
    messages = _run(cfg, monkeypatch, [_reply(text="hi", use=_usage(100, 10))])
    memory.persist_messages(cfg.session_file, messages)

    assert memory.load_replay_messages(cfg.session_file) == messages
    records = [json.loads(line) for line in cfg.session_file.read_text().splitlines()]
    assert [r["kind"] for r in records].count("usage") == 1
    first_message = next(r for r in records if r["kind"] == "message")
    usage_ids = {r["id"] for r in records if r["kind"] == "usage"}
    assert first_message["parent"] not in usage_ids


def test_a_call_with_no_reported_usage_counts_as_an_unpriced_call(tmp_path, monkeypatch):
    cfg = _priced_cfg(tmp_path)
    _run(cfg, monkeypatch, [_reply(text="hi", use=None)])

    usage.forget(cfg.session_file)
    live = usage.totals(cfg.session_file).as_dict()
    # Unknown, not 0, once read back from the file too.
    assert (live["calls"], live["unpriced_calls"], live["input_tokens"], live["cost"]) == (1, 1, None, None)


_BEGUN = json.dumps({"id": "x", "choices": [{"index": 0, "delta": {"role": "assistant", "content": ""}}]})
_CLAUDE_BEGUN = json.dumps({"type": "message_start", "message": {
    "id": "m", "type": "message", "role": "assistant", "model": "m", "content": [], "stop_reason": None,
    "usage": {"input_tokens": 1000, "cache_read_input_tokens": 3000, "cache_creation_input_tokens": 2000, "output_tokens": 1}}})


@pytest.mark.parametrize("provider, model, status, sent, charged", [
    # The model thinks and the wire shows nothing of it.
    ("openai", "gpt-5", 200, f"data: {_BEGUN}\n\n", (None, None, None)),
    ("anthropic", "claude-sonnet-5", 200, f"event: message_start\ndata: {_CLAUDE_BEGUN}\n\n",
     (6000, None, (1000 * 2.0 + 3000 * 0.2 + 2000 * 2.5) / 1_000_000)),
    ("openai", "gpt-5", 400, '{"error": {"message": "no"}}', None),
    ("openai", "gpt-5", 200, 'data: {"error": {"message": "overloaded"}}\n\n', None),
])
def test_a_reply_that_broke_off_is_charged_what_the_provider_said_by_then(tmp_path, provider, model, status, sent, charged):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.send_response(status)
            self.send_header("Content-Type", "text/event-stream" if status == 200 else "application/json")
            self.send_header("Content-Length", str(len(sent) + (status == 200)))
            self.end_headers()
            self.wfile.write(sent.encode())

        def log_message(self, *_args):
            pass

    chat = tmp_path / "session.jsonl"
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        # No meter runs, as in a compaction between turns.
        with pytest.raises(ai.ProviderAPIError):
            model_client.stream_model(
                model_id=model, provider_id=provider, provider_base_url=f"http://127.0.0.1:{server.server_port}",
                provider_api_key="x", messages=[ai.user_message("hi")], tools=None, max_output_tokens=100,
                reasoning_effort=None, on_text=lambda _chunk: None, session_file=chat)
        server.shutdown()
    live = usage.totals(chat).as_dict()
    assert live["unpriced_calls"] == live["calls"] == (charged is not None)
    if charged:
        assert (live["input_tokens"], live["output_tokens"], live["cost"]) == (*charged[:2], pytest.approx(charged[2]))


def test_a_task_worker_call_is_charged_to_its_parent_session_too(tmp_path, monkeypatch):
    cfg = _priced_cfg(tmp_path)
    parent_file = tmp_path / "parent.jsonl"
    context = ToolContext(cwd=tmp_path, usage_chain=(parent_file,))
    _run(cfg, monkeypatch, [_reply(text="hi", use=_usage(100, 10))], context=context)

    usage.forget(parent_file)
    assert usage.totals(parent_file).input_tokens == 100
    assert usage.totals(cfg.session_file).input_tokens == 100


def test_compaction_summary_calls_are_charged_to_the_session(tmp_path, monkeypatch):
    cfg = _priced_cfg(tmp_path)

    async def summary(**kw):
        return _reply(text="## Goal\nsummary", use=_usage(5000, 300))

    monkeypatch.setattr(model_client, "stream_model_async", summary)
    asyncio.run(compaction_summary.summarize(cfg, "gpt-5", [{"role": "user", "content": "x"}], "", ""))

    assert usage.totals(cfg.session_file).input_tokens == 5000


# --- /stats and the status bar ------------------------------------------------------

def _repl(cfg, monkeypatch, lines, **kwargs) -> None:
    """Run the REPL on ``cfg`` over ``lines``."""
    cfg.prompts_dir.mkdir(parents=True, exist_ok=True)
    (cfg.prompts_dir / "01-prompt.md").write_text("SYSTEM\n", encoding="utf-8")
    run_async(monkeypatch, cfg, lines, **kwargs)


def _status_bar(cfg, monkeypatch, width: int) -> str:
    """The REPL's status bar at ``width`` for a session on ``cfg``."""
    built: dict = {}
    _repl(cfg, monkeypatch, [], screen_parts=built)
    return built["status"](width)


def test_stats_prints_the_totals(tmp_path, monkeypatch, capsys):
    cfg = _priced_cfg(tmp_path)
    _run(cfg, monkeypatch, [_reply(text="hi", use=_usage(12_345, 678, cache_read=2_000, cache_write=0))])
    live = usage.totals(cfg.session_file)

    capsys.readouterr()
    _repl(cfg, monkeypatch, ["/stats"])

    out = capsys.readouterr().out.replace(",", "")
    for figure in ("12345", "678", "2000", usage.format_dollars(live.cost), "gpt-5"):
        assert figure in out


def test_stats_shows_tokens_only_for_an_unpriced_model(tmp_path, monkeypatch, capsys):
    cfg = replace(config(tmp_path), model="no-such-model-anywhere", provider_id="openai")
    cfg.session_file.parent.mkdir(parents=True, exist_ok=True)
    _run(cfg, monkeypatch, [_reply(text="hi", use=_usage(4_321, 99))])

    capsys.readouterr()
    _repl(cfg, monkeypatch, ["/stats"])

    out = capsys.readouterr().out.replace(",", "")
    assert "4321" in out and "99" in out
    assert "$" not in out


def test_status_bar_shows_the_session_cost(tmp_path, monkeypatch):
    cfg = _priced_cfg(tmp_path)
    _run(cfg, monkeypatch, [_reply(text="hi", use=_usage(1_000_000, 0))])

    line = _status_bar(cfg, monkeypatch, 120)

    assert usage.format_dollars(1.25) in line


def test_the_status_bar_names_no_price_when_no_call_was_priced(tmp_path, monkeypatch):
    cfg = replace(config(tmp_path), model="no-such-model-anywhere", provider_id="openai")
    cfg.session_file.parent.mkdir(parents=True, exist_ok=True)
    _run(cfg, monkeypatch, [_reply(text="hi", use=_usage(40_000, 2_000))])

    line = _status_bar(cfg, monkeypatch, 120)

    assert "$" not in line


def test_new_starts_the_totals_again(tmp_path, monkeypatch, capsys):
    cfg = _priced_cfg(tmp_path)
    _run(cfg, monkeypatch, [_reply(text="hi", use=_usage(100, 10))])

    cfg.prompts_dir.mkdir(parents=True, exist_ok=True)
    (cfg.prompts_dir / "01-prompt.md").write_text("SYSTEM\n", encoding="utf-8")
    state = run_async(monkeypatch, cfg, ["/new"])

    # The chat it left keeps what it was charged; the new one starts at zero.
    assert usage.totals(Path(cfg.session_file)).calls == 1
    assert usage.totals(state.switch_session.path).calls == 0


def test_concurrent_charges_leave_the_file_with_the_final_totals(tmp_path):
    session_file = tmp_path / "s.jsonl"
    session_file.write_text("", encoding="utf-8")
    call = usage.CallUsage(model="m", provider=None, cost=None, input_tokens=1)
    threads = [threading.Thread(target=lambda: [usage.charge(session_file, call) for _ in range(25)])
               for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert usage.totals(session_file).input_tokens == 200
    assert usage.load(session_file).input_tokens == 200
    # A byte that is not UTF-8 in the last record does not take the chat back to the totals before it.
    head, last = session_file.read_bytes().rsplit(b'"model":"m"', 1)
    session_file.write_bytes(head + b'"model":"\xff"' + last)
    assert usage.load(session_file).input_tokens == 200


def test_sibling_task_workers_of_an_unsaved_session_do_not_see_each_other(tmp_path, monkeypatch):
    """Unsaved sessions all map to /dev/null; two `task` workers of an unsaved
    parent must each see only their own call, while the parent is charged
    for both."""
    import os

    cfg = replace(_priced_cfg(tmp_path), session_file=Path(os.devnull))
    usage.forget(cfg.session_file)
    parent = ToolContext(cwd=tmp_path)
    seen: list[int] = []
    for _ in range(2):
        worker = ToolContext(cwd=tmp_path, usage_chain=(usage.session_key(cfg.session_file, parent),))
        worker.task_depth = 1
        _run(cfg, monkeypatch, [_reply(text="hi", use=_usage(100, 10))], context=worker)
        seen.append(usage.totals(usage.session_key(cfg.session_file, worker)).input_tokens)
    assert seen == [100, 100]
    assert usage.totals(cfg.session_file).input_tokens == 200


def test_one_session_named_twice_is_charged_once(tmp_path):
    session = tmp_path / "s.jsonl"
    session.touch()
    (tmp_path / "link").symlink_to(tmp_path)
    rel = tmp_path / "link" / "s.jsonl"  # the same file through a symlink
    token = usage.start(usage.Meter((session, rel)))
    try:
        usage.record(_usage(100, 10), model="gpt-5", provider_id="openai")
    finally:
        usage.stop(token)
    assert usage.totals(session).calls == 1


def test_the_running_session_stays_first_when_an_ancestor_repeats(tmp_path):
    a, b = tmp_path / "a.jsonl", tmp_path / "b.jsonl"
    seen = []
    token = usage.start(usage.Meter((a, b, a), on_call=lambda call, totals: seen.append(totals)))
    try:
        usage.record(_usage(100, 10), model="gpt-5", provider_id="openai")
    finally:
        usage.stop(token)
    assert seen == [usage.totals(a)]
    assert usage.totals(a).calls == 1 and usage.totals(b).calls == 1


def test_a_real_file_named_like_an_unsaved_key_is_still_a_file(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    real = tmp_path / "unsaved:x.jsonl"
    call = usage.CallUsage(model="m", provider=None, cost=None, input_tokens=1)

    usage.charge(real, call)
    usage.charge(usage.UnsavedKey("unsaved:x"), call)

    assert usage.load(real).input_tokens == 1
    assert not (tmp_path / "unsaved:x").exists()
