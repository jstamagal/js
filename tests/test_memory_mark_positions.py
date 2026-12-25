"""A rollback and a compaction mark hold a position in the history. The writer
counts it in the list it saves and replay counts it in the one it rebuilds:
whatever a chat goes through, those are the same list."""

import contextlib
import random

import pytest

from js import memory, session_store, session_text


class _Chat:
    def __init__(self, path, seed):
        self.path, self.random, self.calls = path, random.Random(seed), 0
        self.live = memory.load_replay_messages(path)

    def turn(self):
        self.live.append({"role": "user", "content": self.random.choice(["go", "continue", ""])})
        for _ in range(self.random.randint(0, 2)):
            ids = [f"c{self.calls + n}" for n in range(self.random.randint(1, 3))]
            self.calls += len(ids)
            self.live.append({"role": "assistant", "content": "", "tool_calls": [
                {"id": cid, "type": "function", "function": {"name": "shell", "arguments": "{}"}} for cid in ids],
                "reasoning_parts": [{"type": "thinking", "signature": "s"}]})
            # A cut-off turn leaves calls without results.
            self.live += [{"role": "tool", "tool_call_id": cid, "name": "shell", "content": cid}
                          for cid in ids if self.random.random() < .8]
        if self.random.random() < .8:
            self.live.append({"role": "assistant", "content": "done", "reasoning_content": "thought"})

    def abort(self):
        del self.live[self.random.randint(0, len(self.live)):]

    def edit(self):
        if self.live:
            at = self.random.randrange(len(self.live))
            self.live[at] = {**self.live[at], "content": "edited"}

    def heal(self):
        self.live[:] = memory.balance_orphaned_tool_calls(self.live)

    def compact(self):
        self.heal()
        memory.persist_messages(self.path, self.live)
        mark, after = memory.compaction_mark(self.live, self.random.randint(0, len(self.live)), summary="S")
        memory.append_mark(self.path, mark)
        self.live[:] = after

    def rewind(self):
        self.heal()
        with contextlib.suppress(ValueError):  # not that many messages, or no tool call
            memory.rewind(self.path, self.live, self.random.choice([None, 1, 2, 5]))
        called = {call["id"] for message in self.live for call in message.get("tool_calls", ())}
        assert called == {message["tool_call_id"] for message in self.live if message["role"] == "tool"}

    def reopen(self):
        self.live = memory.load_replay_messages(self.path)

    def forget(self):
        # A caller that saves a plain list, not the one it loaded.
        self.live = list(self.live)


def _healed(messages):
    """The first heal puts a missing result behind its batch's real ones, the
    second puts the batch in call order."""
    return memory.balance_orphaned_tool_calls(memory.balance_orphaned_tool_calls(messages))


@pytest.mark.parametrize("seed", range(30))
def test_the_saved_history_replays_to_the_live_one(tmp_path, monkeypatch, seed):
    # Every chat is one long enough for its text to be gone on from.
    monkeypatch.setattr(session_text, "_LONG", 0)
    monkeypatch.setattr(session_text, "_COMPARED", 1 + seed % 8)
    monkeypatch.setattr(session_text, "_index", lambda *_: None)    # it reads the whole chat again
    path = tmp_path / "chat" / "session.jsonl"
    path.parent.mkdir()
    chat = _Chat(path, seed)
    for _ in range(30):
        chat.random.choice([chat.turn, chat.turn, chat.turn, chat.abort, chat.edit, chat.heal, chat.compact,
                            chat.rewind, chat.reopen, chat.forget])()
        memory.persist_messages(path, chat.live)
        if chat.random.random() < .4:
            session_text._parsed.clear()    # as in the next js
        if path.exists():
            session_text.refresh(path)
            assert session_store.text_path(path).read_bytes() == session_text.parse(path).text()
        live = _healed(chat.live)
        assert _healed(memory.load_replay_messages(path)) == live
        # The transcript holds at least every message the history does.
        kept = [m["content"] for m in memory.retained_messages(path)]
        shown = [m["content"] for m in live if not m["content"].startswith(("<compaction", "ERROR: tool result was not"))]
        assert not [content for content in set(shown) if shown.count(content) > kept.count(content)]
