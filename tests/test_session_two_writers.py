"""One process holds a chat at a time, but a subagent's window keeps the history
of a run whose chat it has let go. Another js may resume that chat before the
next line typed in the window: the window's save must not cut its turn."""

import errno
import subprocess
import sys

import pytest

from js import memory
from js.toolkit import subagents

RESUME = """
import sys
from pathlib import Path
from js import memory, session_catalog
path = Path(sys.argv[1])
with session_catalog.acquire_session(path):
    messages = memory.load_replay_messages(path)
    messages.append({"role": "user", "content": "typed in another js"})
    memory.persist_messages(path, messages)
"""


def test_a_window_cannot_cut_the_turn_another_process_added(tmp_path):
    path = tmp_path / "chat" / "session.jsonl"
    path.parent.mkdir()
    with subagents.worker_session(path):
        window = memory.load_replay_messages(path)
        window += [{"role": "user", "content": "task"}, {"role": "assistant", "content": "done"}]
        memory.persist_messages(path, window)

    subprocess.run([sys.executable, "-c", RESUME, str(path)], check=True, timeout=60)

    before = path.read_bytes()
    with subagents.worker_session(path):
        window.append({"role": "user", "content": "typed in the window"})
        with pytest.raises(OSError) as refused:
            memory.persist_messages(path, window)
    assert refused.value.errno == errno.ESTALE
    assert path.read_bytes() == before
    assert [m["content"] for m in memory.load_replay_messages(path)] == ["task", "done", "typed in another js"]
