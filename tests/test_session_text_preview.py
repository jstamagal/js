"""The preview the session picker shows under a session, taken by the
transcript when the session is written (`session_text._Transcript.preview`):
the operator's last text without the harness blocks js wrote into it, and the
agent's last status line, else the last line of its last text."""

import json
from pathlib import Path

import pytest
from session_marks import append_compaction_mark

from js import memory, session_text


def _write(path: Path, *messages: dict) -> Path:
    for message in messages:
        memory.append_message(path, message)
    return path


def _preview(path: Path) -> list[str]:
    return session_text.parse(path).summary()["preview"]


def _call(call_id: str) -> dict:
    return {"id": call_id, "type": "function", "function": {"name": "shell", "arguments": "{}"}}


@pytest.mark.parametrize("tag", memory.HARNESS_USER_TAGS)
@pytest.mark.parametrize("content", [
    "<{tag}>\nhidden body\n</{tag}> trailing prose\nfollowing prose",
    "<{tag}>hidden body</{tag}> trailing prose\nfollowing prose",
    "<{tag}>\nhidden body </{tag}> trailing prose\nfollowing prose",
])
def test_preview_preserves_prose_after_matching_close(tmp_path, tag, content):
    path = _write(tmp_path / "session.jsonl", {"role": "user", "content": content.format(tag=tag)})

    assert _preview(path) == ["trailing prose following prose", ""]


def test_preview_uses_matching_close_and_handles_adjacent_blocks(tmp_path):
    content = (
        "before\n<js-reminder>\nhidden one\n</post-compaction-files>\nstill hidden\n"
        "</js-reminder> <compaction-summary>hidden two</compaction-summary> trailing\nafter"
    )
    path = _write(tmp_path / "session.jsonl", {"role": "user", "content": content})

    assert _preview(path)[0] == "before trailing after"


@pytest.mark.parametrize("content", [
    "literal <js-reminder> text", "<other-tag>ordinary</other-tag> tail", "</js-reminder> ordinary",
])
def test_preview_keeps_literal_or_unrecognized_tags_outside_harness(tmp_path, content):
    path = _write(tmp_path / "session.jsonl", {"role": "user", "content": content})

    assert _preview(path)[0] == content


def test_preview_unclosed_harness_stays_hidden(tmp_path):
    content = "visible\n<js-reminder>\nhidden\n</js-reminder-extra>\nstill hidden"
    path = _write(tmp_path / "session.jsonl", {"role": "user", "content": content})

    assert _preview(path)[0] == "visible"


def test_the_preview_keeps_the_tail_after_harness_and_the_last_reply(tmp_path):
    path = _write(tmp_path / "session.jsonl",
                  {"role": "user", "content": "<js-reminder>hidden</js-reminder> actual question"},
                  {"role": "assistant", "content": "answer"})

    assert _preview(path) == ["actual question", "answer"]


def test_two_messages_that_open_alike_preview_the_later_one(tmp_path):
    path = _write(tmp_path / "session.jsonl",
                  {"role": "user", "content": "go"},
                  {"role": "assistant", "content": "Checking now\nold tail", "tool_calls": [_call("c1")]},
                  {"role": "tool", "tool_call_id": "c1", "content": "ok"},
                  {"role": "assistant", "content": "Checking now", "tool_calls": [_call("c2")]},
                  {"role": "tool", "tool_call_id": "c2", "content": "ok"})

    assert _preview(path)[1] == "Checking now"


def test_text_beside_a_tool_call_still_waiting_for_its_result_is_previewed(tmp_path):
    path = _write(tmp_path / "session.jsonl",
                  {"role": "user", "content": "go"},
                  {"role": "assistant", "content": "📌 old diagnosis"},
                  {"role": "user", "content": "again"},
                  {"role": "assistant", "content": "📌 new diagnosis", "tool_calls": [_call("c1")]})

    assert _preview(path) == ["again", "📌 new diagnosis"]


def test_a_compacted_session_previews_what_its_transcript_still_holds(tmp_path):
    """Compaction drops summarized history from the model's replay, not from
    the session; the preview reads the session. A reattached file is js's,
    not the operator's."""
    path = _write(tmp_path / "session.jsonl",
                  {"role": "user", "content": "fix the nfs mount"},
                  {"role": "assistant", "content": "📌 mount fixed in fstab"})
    append_compaction_mark(path, summary="the operator fixed a mount", keep_from=2,
                           rehydrated={"role": "user", "content": "REATTACHED FILE BODY"})
    _write(path, {"role": "assistant", "content": "anything else?"})

    assert _preview(path) == ["fix the nfs mount", "📌 mount fixed in fstab"]


def test_a_signed_reply_kept_by_compaction_then_rolled_back_is_not_previewed(tmp_path):
    """Compaction replaces a signed reply with a copy without its signature;
    the rollback that takes the copy out takes the reply out."""
    path = _write(tmp_path / "session.jsonl",
                  {"role": "user", "content": "why is it slow"},
                  {"role": "assistant", "content": "📌 old diagnosis",
                   "reasoning_parts": [{"type": "thinking", "signature": "sig"}],
                   "reasoning_from": {"provider": "anthropic", "model": "m"}})
    append_compaction_mark(path, summary="asked why it is slow", keep_from=0)
    memory.append_mark(path, "rollback_to:2")
    _write(path, {"role": "assistant", "content": "current reply"})

    assert _preview(path) == ["why is it slow", "current reply"]


def test_a_session_from_before_the_record_envelope_is_previewed(tmp_path):
    path = tmp_path / "session.jsonl"
    path.write_text(json.dumps({"role": "user", "content": "old question"}) + "\n"
                    + json.dumps({"role": "assistant", "content": "📌 old answer"}) + "\n", encoding="utf-8")

    assert _preview(path) == ["old question", "📌 old answer"]


def test_a_long_preview_is_cut(tmp_path):
    path = _write(tmp_path / "session.jsonl", {"role": "user", "content": "word " * 500},
                  {"role": "assistant", "content": "x" * 5000})

    assert [len(text) for text in _preview(path)] == [200, 200]
