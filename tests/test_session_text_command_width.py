"""Command summaries are bounded without altering session journal content."""

import copy
import json

import pytest

from js import memory, session_store, session_text


@pytest.mark.parametrize("length", [10, session_text._ARG_WIDTH - 2, session_text._ARG_WIDTH - 1, 1000])
@pytest.mark.parametrize("encoded", [False, True])
def test_shell_command_summary_uses_same_width_cap(tmp_path, length, encoded):
    arguments = {"command": "x" * length + "\nsecond line"}
    before = copy.deepcopy(arguments)
    path = session_store.claim(session_store.folder_for(tmp_path), "repl")
    memory.append_message(path, {"role": "assistant", "content": "", "tool_calls": [{
        "id": "c1", "function": {"name": "shell", "arguments": json.dumps(arguments) if encoded else arguments},
    }]})
    memory.append_message(path, {"role": "tool", "tool_call_id": "c1", "content": "done"})

    [row] = [row for row in session_text.parse(path).rows() if row.role == "tool"]
    result = row.call

    assert len(result) <= session_text._ARG_WIDTH
    # Whole, or cut only where the width ends.
    kept = result.count("x")
    assert "x" * kept in result
    assert kept == length or len(result) == session_text._ARG_WIDTH
    assert "second line" not in result
    assert arguments == before


def test_command_summary_cap_preserves_full_journal_and_tool_name(tmp_path):
    path = session_store.claim(session_store.folder_for(tmp_path), "repl")
    command = "x" * (5 * session_text._ARG_WIDTH) + "\nsecond line"
    message = {"role": "assistant", "content": "run command", "tool_calls": [{
        "id": "cmd1", "function": {"name": "shell", "arguments": json.dumps({"command": command})},
    }]}
    memory.append_message(path, message)
    memory.append_message(path, {"role": "tool", "tool_call_id": "cmd1", "content": "done"})
    journal = path.read_bytes()

    transcript = session_text.parse(path)
    rendered = transcript.text().decode()
    indexed = "\n".join(line[1] for line in transcript.search_lines())

    assert "shell" in rendered
    assert "x" * (session_text._ARG_WIDTH // 2) in rendered
    assert "x" * (5 * session_text._ARG_WIDTH) not in rendered
    assert "x" * (5 * session_text._ARG_WIDTH) not in indexed
    assert path.read_bytes() == journal
    stored = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    saved = next(record["message"] for record in stored if record.get("kind") == "message")
    assert json.loads(saved["tool_calls"][0]["function"]["arguments"])["command"] == command
