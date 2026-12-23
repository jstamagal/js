from __future__ import annotations

import gc
import json
import re
import weakref
from pathlib import Path

from session_marks import append_compaction_mark

from js import history_record, memory as M, usage


def _assistant_toolcall(cid: str = "tc1") -> dict:
    return {
        "role": "assistant",
        "content": "",
        "tool_calls": [{"id": cid, "type": "function", "function": {"name": "read", "arguments": "{}"}}],
    }


def test_rollback_index_is_applied_in_post_heal_space(tmp_path: Path):
    """An interrupted turn leaves an orphan tool_call on disk; the next turn's
    ``rollback_to`` index was computed against the HEALED (live) list. On reload the
    healer inserts a synthetic tool result, so the index must be applied post-heal —
    otherwise the aborted prompt leaks back into the conversation."""
    f = tmp_path / "s.jsonl"
    M.append_message(f, {"role": "user", "content": "u1"})
    M.append_message(f, _assistant_toolcall())          # orphan: no tool result recorded
    M.append_mark(f, "turn_interrupted")
    M.append_message(f, {"role": "user", "content": "aborted-prompt"})
    M.append_mark(f, "rollback_to:3")                   # 3 = len of healed list before u2

    out = M.load_messages(f)

    assert [m.get("content") for m in out if m.get("role") == "user"] == ["u1"]
    assert not any(m.get("content") == "aborted-prompt" for m in out)
    assert any(m.get("role") == "tool" for m in out)    # synthetic result survived


def _tool_result(cid: str, text: str) -> dict:
    return {"role": "tool", "tool_call_id": cid, "content": text}


def _reappending_writer(f: Path) -> list[dict]:
    """The session file the writer left before 2026-08-14: each save appended
    the live history after its first message again, with no rollback mark,
    then the new turn. Returns the live history it held at the end."""
    u0, a1 = {"role": "user", "content": "yo"}, {"role": "assistant", "content": "yo KING"}
    u2 = {"role": "user", "content": "read it"}
    a3, t4 = _assistant_toolcall("call_X"), _tool_result("call_X", "file text")
    a5, u6 = {"role": "assistant", "content": "read it all"}, {"role": "user", "content": "count"}
    a7, t8 = _assistant_toolcall("call_Y"), _tool_result("call_Y", "42")
    a9 = {"role": "assistant", "content": "counted"}
    for message in (u0, a1, u2, a1, u2, a3, t4, a5, u6, a1, u2, a3, t4, a5, u6, a7, t8, a9):
        M.append_message(f, message)
    return [u0, a1, u2, a3, t4, a5, u6, a7, t8, a9]


def test_history_the_old_writer_appended_again_replays_once(tmp_path: Path):
    f = tmp_path / "s.jsonl"
    live = _reappending_writer(f)

    assert M.load_replay_messages(f) == live


def test_a_rollback_after_the_appended_runs_counts_in_the_live_history(tmp_path: Path):
    f = tmp_path / "s.jsonl"
    live = _reappending_writer(f)
    M.append_mark(f, "rollback_to:6")
    M.append_message(f, {"role": "user", "content": "again"})

    assert M.load_replay_messages(f) == [*live[:6], {"role": "user", "content": "again"}]


def test_a_provider_reusing_a_tool_call_id_keeps_every_message(tmp_path: Path):
    f = tmp_path / "s.jsonl"
    written = [
        {"role": "user", "content": "one"}, _assistant_toolcall("call_0"), _tool_result("call_0", "a"),
        {"role": "assistant", "content": "first"},
        {"role": "user", "content": "two"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "call_0", "type": "function", "function": {"name": "read", "arguments": '{"path": "b"}'}}]},
        _tool_result("call_0", "b"), {"role": "assistant", "content": "second"},
    ]
    for message in written:
        M.append_message(f, message)

    assert M.load_replay_messages(f) == written


def test_a_repeated_exchange_in_a_sendable_history_is_kept(tmp_path: Path):
    f = tmp_path / "s.jsonl"
    written = [{"role": "user", "content": "APE"}, {"role": "assistant", "content": "*grunt*"}] * 2
    for message in written:
        M.append_message(f, message)

    assert M.load_replay_messages(f) == written


def test_version_mismatch_warns_instead_of_silently_dropping_history(tmp_path: Path, capsys):
    """Bumping SCHEMA_VERSION must never make old sessions load as empty with no
    signal — js never crashes on bad input, but it must also never go silent."""
    f = tmp_path / "s.jsonl"
    M.append_message(f, {"role": "user", "content": "kept"})
    with f.open("a") as fh:
        fh.write(json.dumps({"kind": "message", "ts": 0.0, "version": 999, "message": {"role": "user", "content": "old"}}) + "\n")

    out = M.load_messages(f)

    assert [m.get("content") for m in out] == ["kept"]   # current-version record survives
    err = capsys.readouterr().err
    assert str(f) in err
    assert re.search(r"(?<!\d)1(?!\d)", err.replace(str(f), ""))  # the count of skipped records


def test_compaction_keep_from_is_applied_in_post_heal_space(tmp_path: Path):
    """keep_from is computed against the healed list too; on reload the tail must be
    retained from the same message the caller intended, not shifted by the synthetic
    heal insertion."""
    f = tmp_path / "s.jsonl"
    M.append_message(f, {"role": "user", "content": "u1"})
    M.append_message(f, _assistant_toolcall())          # orphan -> heals to +1 message
    M.append_mark(f, "turn_interrupted")
    M.append_message(f, {"role": "user", "content": "keep-user"})
    M.append_message(f, {"role": "assistant", "content": "keep-assistant"})
    # healed live space: [u1, assistant(tc), synthetic-tool, keep-user, keep-assistant]
    append_compaction_mark(f, summary="S", keep_from=3)

    out = M.load_messages(f)

    assert out[0]["content"] == "<compaction-summary>\nS\n</compaction-summary>"
    assert [m.get("content") for m in out[1:]] == ["keep-user", "keep-assistant"]


def test_heal_drops_duplicate_and_orphaned_tool_results():
    from ai.providers import history_utils


    messages = [
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "shell", "arguments": "{}"}},
            {"id": "c2", "type": "function", "function": {"name": "shell", "arguments": "{}"}},
        ]},
        {"role": "tool", "tool_call_id": "c1", "name": "shell", "content": "one"},
        {"role": "tool", "tool_call_id": "c2", "name": "shell", "content": "ERROR: tool result was not recorded (session interrupted)"},
        {"role": "tool", "tool_call_id": "c2", "name": "shell", "content": "two (landed late)"},
        {"role": "tool", "tool_call_id": "never-called", "name": "shell", "content": "stray"},
        {"role": "user", "content": "again"},
        {"role": "tool", "tool_call_id": "c1", "name": "shell", "content": "stray after user"},
    ]

    healed = M.balance_orphaned_tool_calls(messages)

    assert [m.get("tool_call_id") for m in healed if m["role"] == "tool"] == ["c1", "c2"]
    assert healed[-1] == {"role": "user", "content": "again"}
    assert history_utils.check_tool_ids(history_record.history_to_ai_messages("", healed)) == []


def test_a_steered_message_between_a_call_and_its_result_costs_no_result():
    """Q214: only tool messages directly after the assistant counted as its
    answers, so a steered message between the tool_calls and the result made
    the real one be replaced by the synthetic error and dropped."""
    messages = [
        {"role": "user", "content": "go"},
        _assistant_toolcall("c1"),
        {"role": "user", "content": "steer", "steered": True},
        _tool_result("c1", "REAL"),
    ]

    healed = M.balance_orphaned_tool_calls(messages)

    assert [m for m in healed if m["role"] == "tool"] == [_tool_result("c1", "REAL")]
    assert any(m.get("steered") for m in healed)          # the steer survives


def test_a_result_whose_id_was_seen_in_an_earlier_turn_is_not_dropped():
    """Q213: a tool result whose id was seen in an earlier assistant turn was
    dropped, while the synthetic backfill only covered the current call list."""
    messages = [
        _assistant_toolcall("c1"),
        _assistant_toolcall("c2"),
        _tool_result("c1", "REAL"),
    ]

    healed = M.balance_orphaned_tool_calls(messages)

    tools = [m for m in healed if m["role"] == "tool"]
    assert [m["tool_call_id"] for m in tools] == ["c1", "c2"]
    assert tools[0]["content"] == "REAL"                   # the real result, moved up to its call
    assert tools[1]["content"].startswith("ERROR")         # c2's synthetic backfill


def test_a_tool_call_with_no_usable_id_is_dropped_not_left_unanswered():
    """Q215: an id-less tool call got no synthetic result and stayed in the
    assistant message, so the every-tool_call-answered invariant did not hold."""
    messages = [
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": "thinking", "tool_calls": [
            {"id": "", "function": {"name": "shell", "arguments": "{}"}},
            {"id": "c1", "function": {"name": "shell", "arguments": "{}"}},
        ]},
        _tool_result("c1", "REAL"),
    ]

    healed = M.balance_orphaned_tool_calls(messages)

    assert healed[1]["tool_calls"] == [{"id": "c1", "function": {"name": "shell", "arguments": "{}"}}]
    assert healed[1]["content"] == "thinking"              # the text survives
    assert [m["tool_call_id"] for m in healed if m["role"] == "tool"] == ["c1"]

    stripped = M.balance_orphaned_tool_calls([
        {"role": "assistant", "content": "x",
         "tool_calls": [{"id": None, "function": {"name": "f", "arguments": "{}"}}]}])
    assert "tool_calls" not in stripped[0]                 # every call dropped: the key goes too


def test_a_result_the_heal_drops_at_a_rollback_is_taken_out_of_retained_messages(tmp_path):
    """Q218: ``messages[:] = _heal(...)`` bypassed ``_History.__delitem__``, so
    heal-dropped messages were not recorded in ``_RetainedLog`` and
    retained_messages kept them."""
    f = tmp_path / "s.jsonl"
    M.append_message(f, {"role": "user", "content": "u1"})
    M.append_message(f, _assistant_toolcall("c1"))
    M.append_message(f, _tool_result("c1", "one"))
    M.append_message(f, _tool_result("c1", "two (landed late)"))   # a duplicate the heal drops
    M.append_mark(f, "rollback_to:4")

    retained = M.retained_messages(f)

    assert [m.get("content") for m in retained if m["role"] == "tool"] == ["one"]


def test_undo_reset_runs_only_for_a_history_rewriting_mark(tmp_path, monkeypatch):
    """Q219: undo.reset() ran after every mark, including non-rewriting
    ones (prompt_seen:, turn_mode:, workspace:, tool_surface:), re-indexing
    the whole history each time."""
    f = tmp_path / "s.jsonl"
    M.append_message(f, {"role": "user", "content": "u1"})
    M.append_message(f, _assistant_toolcall("c1"))
    M.append_message(f, _tool_result("c1", "one"))
    M.append_mark(f, "prompt_seen:abc")
    M.append_mark(f, "turn_mode:repl")
    M.append_mark(f, "rollback_to:3")

    resets = []
    real = M._Reappends

    class Counting(real):
        def reset(self):
            resets.append(1)
            super().reset()

    monkeypatch.setattr(M, "_Reappends", Counting)
    M.load_replay_messages(f)

    # One from the construction and one from the rewriting mark; the two
    # non-rewriting marks leave the index alone.
    assert len(resets) == 2


def test_restarting_thinking_keeps_steered_attachments_between_completed_rounds():
    import ai


    earlier = {"role": "assistant", "content": "earlier", "reasoning_parts": [
        {"text": "thought", "provider_metadata": {"anthropic": {"signature": "S0"}}}],
        "reasoning_from": {"provider": "anthropic", "model": "m"}}
    prefix = [{"role": "user", "content": "first"}, earlier, {"role": "user", "content": "go"}]
    first = [_assistant_toolcall("c1"), _tool_result("c1", "first result")]
    second = [_assistant_toolcall("c2"), _tool_result("c2", "second result")]
    attachment = ai.types.messages.FilePart(data=b"image", media_type="image/png")
    steered = {"role": "user", "steered": True,
               "content": [ai.types.messages.TextPart(text="use this"), attachment]}
    nudge = {"role": "user", "resume_nudge": True, "content": "continue"}
    messages = [*prefix, *first, steered, *second, nudge]

    assert history_record.restart_thinking_turn(messages, require_tool_calls=True) == 6

    assert messages[:3] == prefix
    assert messages[4] is steered
    assert messages[6] is nudge
    assert json.loads(messages[3]["content"].split("\n", 1)[1]) == first
    assert json.loads(messages[5]["content"].split("\n", 1)[1]) == second
    projected = history_record.history_to_ai_messages("", messages, provider_id="anthropic", model_id="m")
    assert projected[4].parts[-1] is attachment


def test_compaction_keeps_the_stamp_of_a_retained_signed_reply(tmp_path):
    path = tmp_path / "signed.jsonl"
    stamp = M.stamp_for("model-y", "anthropic", "high")
    M.append_message(path, {"role": "user", "content": "question"})
    M.append_message(path, {"role": "assistant", "content": "answer",
                            "reasoning_parts": [{"type": "thinking", "signature": "sig"}],
                            "reasoning_from": {"provider": "anthropic", "model": "model-y"}}, stamp=stamp)
    append_compaction_mark(path, summary="earlier work", keep_from=1)

    assert M.load_replay_messages(path)[-1] == {"role": "assistant", "content": "answer"}
    assert M.last_reply_stamp(path) == stamp


def test_the_history_a_compaction_mark_leaves_is_the_history_replay_rebuilds(tmp_path: Path):
    f = tmp_path / "s.jsonl"
    live = [
        {"role": "user", "content": "u1"},
        _assistant_toolcall("tc1"),                      # no result: replay heals it
        {"role": "tool", "tool_call_id": "stray", "content": "no call"},
        {"role": "user", "content": "u2"},
        {"role": "assistant", "content": "a2", "reasoning_parts": [{"signature": "s"}]},
    ]
    M.persist_messages(f, live)

    marker, after = M.compaction_mark(live, 3, summary="S", rehydrated={"role": "user", "content": "files"})
    M.append_mark(f, marker)

    assert list(M.load_replay_messages(f)) == after
    assert [m.get("content") for m in after] == [
        "<compaction-summary>\nS\n</compaction-summary>", "files", "u2", "a2"]
    assert "reasoning_parts" not in after[-1] and "reasoning_parts" in live[-1]


def _records(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def test_a_save_that_only_appends_does_not_replay_the_file(tmp_path: Path, monkeypatch):
    f = tmp_path / "s.jsonl"
    live = M.load_replay_messages(f)
    live += [{"role": "user", "content": "go"}, _assistant_toolcall("tc1")]
    live.append({"role": "tool", "tool_call_id": "tc1", "content": "ok"})
    M.persist_messages(f, live)
    replays = []
    real = M.load_replay_messages
    monkeypatch.setattr(M, "load_replay_messages", lambda path: replays.append(path) or real(path))

    # A reply's usage record comes between the saves of a turn.
    usage.charge(f, usage.CallUsage(model="m", provider="p", input_tokens=1, output_tokens=1))
    live.append({"role": "assistant", "content": "done"})
    M.persist_messages(f, live)

    assert replays == []
    assert list(real(f)) == live
    assert [r["kind"] for r in _records(f)] == ["message"] * 3 + ["usage", "message"]


def test_a_history_let_go_leaves_no_message_behind(tmp_path: Path):
    class Message(dict):
        """A message a weak reference can watch."""

    f = tmp_path / "s.jsonl"
    live = M.load_replay_messages(f)
    live.append(Message(role="user", content="go"))
    M.persist_messages(f, live)
    message = weakref.ref(live[0])

    del live
    gc.collect()

    assert message() is None


def test_a_message_replaced_in_its_slot_is_written_as_a_rollback(tmp_path: Path):
    f = tmp_path / "s.jsonl"
    live = M.load_replay_messages(f)
    live += [{"role": "user", "content": "go"}, {"role": "assistant", "content": "first"}]
    M.persist_messages(f, live)

    live[1] = {"role": "assistant", "content": "second"}
    M.persist_messages(f, live)

    assert list(M.load_replay_messages(f)) == live
    assert any(r.get("marker") == "rollback_to:1" for r in _records(f))


def test_a_save_that_fails_part_way_leaves_the_file_as_it_was(tmp_path: Path, monkeypatch):
    f = tmp_path / "s.jsonl"
    saved = [{"role": "user", "content": "go"}, {"role": "assistant", "content": "first"}]
    M.persist_messages(f, saved)
    before = f.read_bytes()
    append, calls = M.session_store.append, []

    def fail_second(path, record, **sync):
        calls.append(record)
        if len(calls) == 2:
            raise OSError(28, "No space left on device")
        return append(path, record, **sync)

    monkeypatch.setattr(M.session_store, "append", fail_second)
    live = [saved[0], {"role": "assistant", "content": "second"}]
    try:
        M.persist_messages(f, live)
    except OSError:
        pass

    assert len(calls) == 2
    assert f.read_bytes() == before
    monkeypatch.undo()
    assert list(M.load_replay_messages(f)) == saved


def test_a_file_another_writer_appended_to_is_replayed_before_saving(tmp_path: Path):
    f = tmp_path / "s.jsonl"
    live = M.load_replay_messages(f)
    live += [{"role": "user", "content": "go"}]
    M.persist_messages(f, live)
    M.append_message(f, {"role": "assistant", "content": "from elsewhere"})

    live.append({"role": "assistant", "content": "mine"})
    M.persist_messages(f, live)

    assert list(M.load_replay_messages(f)) == live


def test_an_unanswered_tool_call_saved_mid_history_replays_healed(tmp_path: Path):
    f = tmp_path / "s.jsonl"
    live = M.load_replay_messages(f)
    live += [{"role": "user", "content": "go"}, _assistant_toolcall("tc1")]
    M.persist_messages(f, live)

    live.append({"role": "user", "content": "next"})
    M.persist_messages(f, live)

    replayed = list(M.load_replay_messages(f))
    assert [m["role"] for m in replayed] == ["user", "assistant", "tool", "user"]
    assert replayed[2]["tool_call_id"] == "tc1"


def test_a_save_that_skipped_the_transcript_is_caught_up_by_the_next_one(tmp_path: Path):
    from js import session_store

    f = tmp_path / "s" / "session.jsonl"
    live = [{"role": "user", "content": "first words"}]
    M.persist_messages(f, live, refresh_text=False)
    assert not session_store.text_path(f).exists()

    M.persist_messages(f, live)

    assert "first words" in session_store.text_path(f).read_text()
