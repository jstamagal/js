"""What a chat's turn counts count: the messages that opened a turn, not what
js or a line typed meanwhile added to one."""

import pytest

from js import history_record, memory, session_text

PROMPT = {"role": "user", "content": "write the report"}
JOINED = [
    {"role": "user", "content": "and the title", "steered": True},
    {"role": "user", "content": "Output token limit hit.", "resume_nudge": True},
]
REMINDER = {"role": "user", "content": "<js-reminder>your prompt changed</js-reminder>"}
WAKE = history_record.js_message("--- messages ---\n[#4 reply a -> you]\nThanks!", author="a")


def _counts(path):
    transcript = session_text.current(path)
    return transcript.turns(), transcript.summary()["turns"], transcript.summary()["user_records"]


@pytest.mark.parametrize("extra", [*JOINED, REMINDER, WAKE])
def test_only_a_message_that_opens_a_turn_counts_as_one(tmp_path, extra):
    path = tmp_path / "chat" / "session.jsonl"
    path.parent.mkdir()
    memory.persist_messages(path, [PROMPT, {"role": "assistant", "content": "part one"}, extra,
                                   {"role": "assistant", "content": "part two"}])
    assert _counts(path) == (1, 1, 1)
    # The picker's preview shows what the user typed last.
    typed = extra if extra.get("steered") else PROMPT
    assert session_text.current(path).summary()["preview"][0] == typed["content"]
    # It is still in the transcript.
    assert len(session_text.current(path).rows()) == 4


def test_a_turn_taken_back_leaves_the_header_count_only(tmp_path):
    path = tmp_path / "chat" / "session.jsonl"
    path.parent.mkdir()
    memory.persist_messages(path, [PROMPT, {"role": "assistant", "content": "done"}, {**PROMPT, "content": "again"}])
    memory.append_mark(path, "rollback_to:2")
    assert _counts(path) == (1, 1, 2)


@pytest.mark.parametrize("content", [
    "go\n\n<js-reminder>background task done</js-reminder>",
    "<js-reminder>\nnote\n</js-reminder>\nwhat broke?",
    [{"type": "text", "text": "see this"}],
    "",     # an image alone
])
def test_a_prompt_with_js_text_around_it_is_a_turn(tmp_path, content):
    path = tmp_path / "chat" / "session.jsonl"
    path.parent.mkdir()
    memory.persist_messages(path, [{"role": "user", "content": content}])
    assert _counts(path) == (1, 1, 1)


def test_no_provider_is_sent_the_author():
    said = history_record.js_message("go on", steered=True)
    assert history_record.author(said) == "js" and history_record.author(PROMPT) is None
    assert history_record.author(JOINED[1]) == "js"     # a nudge from before the field
    [sent] = history_record.history_to_ai_messages("", [said])
    assert [part.text for part in sent.parts] == ["go on"]
    assert "author" not in sent.model_dump_json()
