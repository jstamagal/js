"""What a chat's turn counts count: the messages that opened a turn, not what
js or a line typed meanwhile added to one."""

import pytest

from js import memory, session_text

PROMPT = {"role": "user", "content": "write the report"}
JOINED = [
    {"role": "user", "content": "and the title", "steered": True},
    {"role": "user", "content": "Output token limit hit.", "resume_nudge": True},
]
REMINDER = {"role": "user", "content": "<js-reminder>your prompt changed</js-reminder>"}


def _counts(path):
    transcript = session_text.current(path)
    return transcript.turns(), transcript.summary()["turns"], transcript.summary()["user_records"]


@pytest.mark.parametrize("extra", [*JOINED, REMINDER])
def test_only_a_message_that_opens_a_turn_counts_as_one(tmp_path, extra):
    path = tmp_path / "chat" / "session.jsonl"
    path.parent.mkdir()
    memory.persist_messages(path, [PROMPT, {"role": "assistant", "content": "part one"}, extra,
                                   {"role": "assistant", "content": "part two"}])
    assert _counts(path) == (1, 1, 1)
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
