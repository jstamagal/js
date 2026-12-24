"""AUTO_TITLE_CHECK: after so many messages of the user's the smol role looks
whether the title js wrote still fits, and renames the chat when another
subject has taken over (`chat_title.check_due`, `_check`)."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from js import chat_title, history_record, memory, model_roles, session_catalog


class Chat:
    """A saved chat, and a model that gives the verdicts it is told."""

    def __init__(self, tmp_path, monkeypatch, every: int) -> None:
        self.file = tmp_path / "chat" / "session.jsonl"
        self.file.parent.mkdir()
        self.file.write_text("")
        self.cfg = SimpleNamespace(settings={"AUTO_TITLE": True, "AUTO_TITLE_CHECK": every}, session_file=self.file)
        self.messages: list[dict] = []
        self.answers: list[dict] = []
        self.asked: list[str] = []
        self.meanwhile = lambda: None
        monkeypatch.setattr(model_roles, "ask", self.ask)

    async def ask(self, role, prompt, cfg, **kwargs) -> str:
        self.asked.append(prompt)
        self.meanwhile()
        return json.dumps(self.answers.pop(0))

    def add(self, *messages: dict) -> None:
        for message in messages:
            memory.append_message(self.file, message)
            self.messages.append(message)

    def turn(self, text: str | dict, *answers: dict) -> str | None:
        """One turn on ``text``, then what the background does, with
        ``answers`` from the title model. Returns the chat's title."""
        self.add(text if isinstance(text, dict) else {"role": "user", "content": text},
                 {"role": "assistant", "content": "done"})
        self.answers = list(answers)

        async def after() -> None:
            if (task := chat_title.after_turn(self.cfg, self.messages)) is not None:
                await task

        asyncio.run(after())
        assert self.answers == [], "the title model was not asked"
        return self.title

    @property
    def title(self) -> str | None:
        return session_catalog.session_title(self.file)


FIRST, KEEP = {"title": "Slimming js"}, {"verdict": "keep", "title": "Slimming js"}


@pytest.fixture
def chat(tmp_path, monkeypatch):
    return lambda every: Chat(tmp_path, monkeypatch, every)


def test_zero_titles_a_chat_once(chat):
    it = chat(0)
    assert it.turn("slim js", FIRST) == "Slimming js"
    for _ in range(3):
        it.turn("go on")
    assert len(it.asked) == 1


def test_a_check_comes_after_so_many_messages_of_the_users_own(chat):
    it = chat(2)
    it.turn("slim js", FIRST)
    it.turn("go on")
    # A wake js wrote is no message of the user's; a line typed into a running turn is.
    it.turn(history_record.js_message("Background work finished.\n\n<js-reminder>secret note</js-reminder>"))
    assert it.turn("and the login", KEEP) == "Slimming js"
    it.turn("one")
    it.add({"role": "user", "content": "two", "steered": True})
    it.turn(history_record.js_message("wake"), KEEP)
    assert "Background work" not in it.asked[1] and "secret note" not in it.asked[1]


def test_a_side_trip_keeps_the_title(chat):
    it = chat(1)
    it.turn("slim js", FIRST)
    assert it.turn("my screenshot key is dead", {"verdict": "unsure", "title": "Screenshot key"}) == "Slimming js"
    # The next look is told what the last one was unsure of, and the one after a keep is not.
    assert it.turn("back to js", KEEP) == "Slimming js"
    assert "Screenshot key" in it.asked[2]
    it.turn("go on", KEEP)
    assert "Screenshot key" not in it.asked[3]


def test_a_new_subject_renames_the_chat_at_once_or_on_the_second_look(chat):
    it = chat(1)
    it.turn("slim js", FIRST)
    assert it.turn("js is done. plan the garden", {"verdict": "new", "title": "Garden plan"}) == "Garden plan"
    it.turn("which trains go to Rome", {"verdict": "unsure", "title": "Trains to Rome"})
    assert it.turn("book the night train", {"verdict": "new", "title": "Night train to Rome"}) == "Night train to Rome"


@pytest.mark.parametrize("answer", ["no idea", '{"title": "Other"}', '{"verdict": "new"}', '{"verdict": "new", "title": ""}'])
def test_an_answer_that_is_no_verdict_keeps_the_title(answer):
    assert chat_title.parse_check(answer) == ("keep", None)


def test_a_title_the_user_gave_is_theirs_until_name_auto(chat):
    it = chat(1)
    it.turn("slim js", FIRST)
    session_catalog.append_title(it.file, "Mine")
    assert it.turn("plan the garden") == "Mine"

    it.answers = [{"title": "Garden plan"}]
    assert asyncio.run(chat_title.title_now(it.cfg, it.messages)) == "Garden plan"
    assert it.turn("now Rome", {"verdict": "new", "title": "Trip to Rome"}) == "Trip to Rome"


def test_a_title_given_while_the_model_writes_stays(chat):
    it = chat(1)
    it.meanwhile = lambda: session_catalog.append_title(it.file, "Mine")
    assert it.turn("slim js", FIRST) == "Mine"

    it.meanwhile = lambda: None
    it.answers = [{"title": "Slimming js"}]
    asyncio.run(chat_title.title_now(it.cfg, it.messages))
    it.meanwhile = lambda: session_catalog.append_title(it.file, "Mine")
    assert it.turn("plan the garden", {"verdict": "new", "title": "Garden plan"}) == "Mine"


def test_a_check_reads_the_last_twenty_exchanges_without_tools(chat, monkeypatch):
    monkeypatch.setattr(chat_title, "CHECK_EXCHANGES", 20)
    it = chat(30)
    it.turn("slim js", FIRST)
    call = {"id": "c1", "type": "function", "function": {"name": "shell", "arguments": '{"command": "ls /secret"}'}}
    for n in range(28):
        it.turn(f"question {n}.")
    paste = "A" * 50_000 + "MIDDLE" + "Z" * 50_000
    it.add({"role": "user", "content": paste},
           {"role": "assistant", "content": "Looking first.", "tool_calls": [call], "reasoning_content": "thoughts"},
           {"role": "tool", "tool_call_id": "c1", "name": "shell", "content": "tool output"})
    memory.append_mark(it.file, "compaction:" + json.dumps({"summary": "gone", "keep_from": 50, "forced": False}))
    it.turn("last question", KEEP)

    prompt = it.asked[-1]
    # What a compaction left out of the history still counts among the last twenty.
    assert "question 9." not in prompt and "question 10." in prompt and "question 27." in prompt and "last question" in prompt
    assert "Looking first." in prompt
    assert not any(word in prompt for word in ("/secret", "tool output", "thoughts", "MIDDLE"))
    assert len(prompt) < len(paste)
