import pytest
from repl_driver import run_async
from turn_driver import config

from js import memory, session_store


@pytest.mark.parametrize("append_mark", [False, True])
def test_wipe_allows_first_new_turn_to_save(monkeypatch, tmp_path, append_mark):
    session = session_store.claim(tmp_path / "sessions" / "-proj", "repl")
    old_messages = [{"role": "user", "content": "old turn"}]
    memory.persist_messages(session, old_messages)
    cfg = config(tmp_path, session_file=session)
    cfg.prompts_dir.mkdir()
    (cfg.prompts_dir / "01-prompt.md").write_text("SYSTEM\n", encoding="utf-8")

    state = run_async(monkeypatch, cfg, ["/wipe"])

    assert state.messages == []
    if append_mark:
        memory.append_mark(session, "turn_mode:test")
    new_messages = [
        {"role": "user", "content": "new question"},
        {"role": "assistant", "content": "new answer"},
    ]
    state.messages.extend(new_messages)
    memory.persist_messages(session, state.messages)
    assert memory.load_messages(session) == new_messages
    archives = [path for path in session.parent.parent.glob("*/session.jsonl") if path != session]
    assert len(archives) == 1
    assert memory.load_messages(archives[0]) == old_messages


def test_wipe_moves_subagent_runs_with_session(tmp_path):
    session = session_store.claim(tmp_path / "sessions" / "-proj", "repl")
    memory.append_message(session, {"role": "user", "content": "old turn"})
    text = session_store.text_path(session)
    text.write_text("old transcript\n")
    runs = (session_store.chat_of(session) / "agents")
    nested_run = runs / "worker-01" / "session.jsonl"
    nested_run.parent.mkdir(parents=True)
    nested_run.write_text("child record\n")
    unrelated = session.parent.parent / "other" / "session.jsonl"
    unrelated.parent.mkdir()
    unrelated.write_text("unrelated\n")

    moved = memory.wipe(session)

    assert moved is not None
    assert not session.exists()
    assert not text.exists()
    assert not runs.exists()
    assert session_store.text_path(moved).read_text() == "old transcript\n"
    assert ((session_store.chat_of(moved) / "agents") / nested_run.relative_to(runs)).read_text() == "child record\n"
    assert unrelated.read_text() == "unrelated\n"
    assert memory.load_messages(moved) == [{"role": "user", "content": "old turn"}]
    assert moved.parent.parent == session.parent.parent and moved.parent.name.startswith("repl-")
