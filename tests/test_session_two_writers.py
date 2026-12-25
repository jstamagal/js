"""One process holds a chat at a time, but a subagent's window keeps the history
of a run whose chat it has let go. Another js may resume that chat before the
next line typed in the window: the window's save must not cut its turn."""

import errno
import shutil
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


@pytest.mark.parametrize("lost", ["the file", "its last line", "its last line, and more was written since"])
def test_what_a_chat_file_loses_while_it_is_open_is_written_back(tmp_path, lost, capsys):
    path = tmp_path / "chat" / "session.jsonl"
    live = memory.load_replay_messages(path)
    live += [{"role": "user", "content": "task"}, {"role": "assistant", "content": "done"}]
    memory.persist_messages(path, live)
    if lost == "the file":
        shutil.rmtree(path.parent)
    else:
        path.write_bytes(b"".join(path.read_bytes().splitlines(keepends=True)[:-1]))
    if lost != "its last line":
        # As a turn does: its message goes out before anything is compared.
        live.append({"role": "user", "content": "the next prompt, longer than what was lost " * 5})
        memory.append_message(path, live[-1])

    memory.persist_messages(path, live)
    assert memory.load_replay_messages(path) == live
    assert str(path) in capsys.readouterr().err


def test_an_unreadable_record_is_said_and_costs_only_itself(tmp_path, capsys):
    path = tmp_path / "chat" / "session.jsonl"
    memory.persist_messages(path, [{"role": "user", "content": str(number)} for number in range(3)])
    lines = path.read_bytes().splitlines(keepends=True)
    path.write_bytes(lines[0] + lines[1].replace(b'"message"', b'"mess\x00age"') + lines[2])
    assert [m["content"] for m in memory.load_replay_messages(path)] == ["0", "2"]
    assert str(path) in capsys.readouterr().err
