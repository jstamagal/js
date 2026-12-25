"""A tool call that is malformed, or has no result, costs the history nothing."""

import json

import pytest

from js import memory, session_text


@pytest.mark.parametrize("function", ["shell", ["shell"], 5, True])
def test_malformed_function_does_not_break_result_balancing_or_load(tmp_path, function):
    messages = [
        {"role": "assistant", "content": "calls", "tool_calls": [
            {"id": "bad", "function": function},
            {"id": "good", "function": {"name": "read", "arguments": "{}"}},
        ]},
        {"role": "user", "content": "later prompt"},
    ]
    balanced = memory.balance_orphaned_tool_calls(messages)
    assert balanced[0] == messages[0]
    assert balanced[-1] == messages[-1]
    assert [(result["tool_call_id"], result["name"]) for result in balanced[1:-1]] == [
        ("bad", ""), ("good", "read")]

    path = tmp_path / "session.jsonl"
    raw = "\n".join(json.dumps({"kind": "message", "version": 1, "ts": 1, "message": message})
                    for message in messages) + "\n"
    path.write_text(raw, encoding="utf-8")
    assert memory.load_replay_messages(path) == balanced
    assert path.read_text(encoding="utf-8") == raw


def test_a_call_without_a_result_is_saved_once_and_nothing_before_it_again(tmp_path):
    path = tmp_path / "chat" / "session.jsonl"
    live = memory.load_replay_messages(path)
    call = {"role": "assistant", "content": "Let me look.", "tool_calls": [
        {"id": "c1", "type": "function", "function": {"name": "read", "arguments": "{}"}}]}
    live += [{"role": "user", "content": "go"}, call]
    memory.persist_messages(path, live)
    for number in range(3):
        live.append({"role": "user", "content": f"more {number}"})
        memory.persist_messages(path, live)

    kept = [record["message"].get("content") for record in map(json.loads, path.read_text(encoding="utf-8").splitlines())]
    assert kept == ["go", "Let me look.", memory.NOT_RECORDED, "more 0", "more 1", "more 2"]
    assert memory.load_replay_messages(path) == live
    assert "Let me look." in session_text.parse(path).text().decode()

    # The result itself, come late, takes the place of the one js wrote.
    late = {"role": "tool", "tool_call_id": "c1", "name": "read", "content": "the file"}
    live[2] = late
    memory.persist_messages(path, live)
    assert memory.load_replay_messages(path) == live
