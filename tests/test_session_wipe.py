import pytest
from repl_driver import run_async
from turn_driver import config

from js import memory, session_store


@pytest.mark.parametrize("subagent", [False, True])
def test_new_leaves_the_chat_whole_and_continues_in_a_new_one(monkeypatch, tmp_path, subagent):
    session = session_store.claim(tmp_path / "sessions" / "-proj", "repl")
    old_messages = [{"role": "user", "content": "old turn"}]
    memory.persist_messages(session, old_messages)
    if subagent:
        run = session_store.claim_subagent(session_store.chat_of(session), "worker")
        run.write_text("child record\n")
    chat = session_store.chat_of(session)
    before = {path: path.read_bytes() for path in chat.rglob("*") if path.is_file()}
    cfg = config(tmp_path, session_file=session)
    cfg.prompts_dir.mkdir()
    (cfg.prompts_dir / "01-prompt.md").write_text("SYSTEM\n", encoding="utf-8")

    state = run_async(monkeypatch, cfg, ["/new"])

    assert state.messages == []
    # Nothing of the old chat moved or was cut: every file is where it was,
    # holding what it held (the run's start record and logs only add to it).
    for path, data in before.items():
        assert path.read_bytes().startswith(data)
    assert memory.load_replay_messages(session) == old_messages
    fresh = state.switch_session.path
    assert fresh != session and fresh.parent.parent == chat.parent
    assert fresh.parent.name.startswith("repl-") and fresh.is_file()
    assert memory.load_replay_messages(fresh) == []
