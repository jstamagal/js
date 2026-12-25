"""One process holds a chat at a time, but a subagent's window keeps the history
of a run whose chat it has let go. Another js may resume that chat before the
next line typed in the window: the window's save must not cut its turn."""

import errno
import shutil
import subprocess
import sys

import pytest

from js import (
    memory,
    messages as msgs,
    run_assembly,
    run_opening,
    session_catalog,
    session_store,
    session_text,
)
from js.config import InvocationSources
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


@pytest.mark.parametrize("lost", ["the file", "its last line", "its last line, and more was written since",
                                  "half of its last line, and more was written since"])
def test_what_a_chat_file_loses_while_it_is_open_is_written_back(tmp_path, lost, capsys):
    path = tmp_path / "chat" / "session.jsonl"
    session_catalog.record_session_start(path, cwd=tmp_path, agent="first", model="m")
    session_catalog.append_title(path, "its title")
    live = memory.load_replay_messages(path)
    memory.hand_over(path, live, "first", memory.agent_marks("second", {}, "", ""))
    live = memory.load_replay_messages(path)
    live += [{"role": "user", "content": "task"}, {"role": "assistant", "content": "done"}]
    memory.persist_messages(path, live)
    if lost == "the file":
        shutil.rmtree(path.parent)
    else:
        *kept, last = path.read_bytes().splitlines(keepends=True)
        path.write_bytes(b"".join(kept) + (last[:len(last) // 2] if "half" in lost else b""))
    if lost != "its last line":
        # As a turn does: its message goes out before anything is compared.
        live.append({"role": "user", "content": "the next prompt, longer than what was lost " * 5})
        memory.append_message(path, live[-1])

    memory.persist_messages(path, live)
    assert str(path) in capsys.readouterr().err
    assert memory.load_replay_messages(path) == live
    assert (session_catalog.session_title(path), session_catalog.last_agent(path)) == ("its title", "second")
    assert not capsys.readouterr().err
    assert session_store.text_path(path).read_bytes() == session_text.parse(path).text()


@pytest.mark.parametrize(("damage", "said"), [
    (lambda line: b"#" * 20 + b"\n", True),
    (lambda line: b"\0" * len(line) + b"\n", True),
    (lambda line: b"[]\n", True),
    (lambda line: line[:len(line) // 2] + b"\n", True),
    (lambda line: line.replace(b'"message":{', b'"messag":{'), True),
    (lambda line: line.replace(b'"user"', b'"usex"'), True),
    # What a kill in the middle of a write leaves.
    (lambda line: line[:len(line) // 2] + b'\n{"kind":"session_metadata"}\n', False),
])
def test_an_unreadable_record_costs_only_itself_and_the_run_says_so(tmp_path, monkeypatch, damage, said):
    monkeypatch.chdir(tmp_path)
    path = session_store.session_file_of(session_store.project_folder(tmp_path) / "damaged")
    memory.persist_messages(path, [{"role": "user", "content": str(number)} for number in range(3)])
    lines = path.read_bytes().splitlines(keepends=True)
    path.write_bytes(lines[0] + damage(lines[1]) + lines[2])
    opened = run_opening.open_run("damaged", InvocationSources(), run_assembly.REPL, save=False)
    assert [m["content"] for m in opened.messages] == ["0", "2"]
    assert (msgs.SESSION_RECORDS_UNREADABLE in [notice.message for notice in opened.notices]) is said
