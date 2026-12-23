from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from js import memory, session_store, settings
from js.config import from_env, resolve_session_file


def test_memory_loader_ignores_noise_and_honors_reset_and_rollback_marks(tmp_path):
    session = tmp_path / "session.jsonl"
    records = [
        {"kind": "message", "version": 1, "ts": 1, "message": {"role": "user", "content": "before reset"}},
        {"kind": "mark", "version": 1, "ts": 2, "marker": "session_reset"},
        {"kind": "message", "version": 1, "ts": 3, "message": {"role": "user", "content": "kept"}},
        {"kind": "message", "version": 99, "ts": 4, "message": {"role": "assistant", "content": "old schema"}},
        "{not json",
        {"kind": "message", "version": 1, "ts": 5, "message": {"role": "developer", "content": "bad role"}},
        {"kind": "message", "version": 1, "ts": 6, "message": {"role": "assistant", "content": "rolled back"}},
        {"kind": "mark", "version": 1, "ts": 7, "marker": "rollback_to:1"},
        {"kind": "message", "version": 1, "ts": 8, "message": {"role": "assistant", "content": "after rollback"}},
    ]
    session.write_text(
        "\n".join(json.dumps(record) if isinstance(record, dict) else record for record in records) + "\n",
        encoding="utf-8",
    )

    actual = memory.load_replay_messages(session)

    expected = [
        {"role": "user", "content": "kept"},
        {"role": "assistant", "content": "after rollback"},
    ]
    assert actual == expected


def test_memory_loader_heals_orphaned_tool_calls(tmp_path):
    """Sessions persisted by the pre-fix runtime can carry assistant tool_calls with
    missing tool results; the loader backfills synthetic results so providers that
    enforce tool_call/tool pairing (DeepSeek) accept the replayed history."""
    session = tmp_path / "session.jsonl"
    batch = {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {"id": "call_a", "type": "function", "function": {"name": "fs_search", "arguments": "{}"}},
            {"id": "call_b", "type": "function", "function": {"name": "fs_search", "arguments": "{}"}},
            {"id": "call_c", "type": "function", "function": {"name": "fs_search", "arguments": "{}"}},
        ],
    }
    records = [
        {"kind": "message", "version": 1, "ts": 1, "message": {"role": "user", "content": "go"}},
        {"kind": "message", "version": 1, "ts": 2, "message": batch},
        {"kind": "message", "version": 1, "ts": 3,
         "message": {"role": "tool", "tool_call_id": "call_a", "name": "fs_search", "content": "ERROR: nope"}},
        {"kind": "message", "version": 1, "ts": 4,
         "message": {"role": "assistant", "content": "ERROR: tool retry limit reached after fs_search"}},
    ]
    session.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")

    actual = memory.load_replay_messages(session)

    tool_msgs = [m for m in actual if m.get("role") == "tool"]
    assert [m["tool_call_id"] for m in tool_msgs] == ["call_a", "call_b", "call_c"]
    assert tool_msgs[0]["content"] == "ERROR: nope"
    for synthetic in tool_msgs[1:]:
        assert synthetic["name"] == "fs_search"
        assert synthetic["content"] == "ERROR: tool result was not recorded (session interrupted)"
    # synthetics sit between the real result and the failure message
    assert actual[-1] == {"role": "assistant", "content": "ERROR: tool retry limit reached after fs_search"}
    assert actual[0] == {"role": "user", "content": "go"}


def test_memory_append_mark_and_append_message_replay(tmp_path):
    session = tmp_path / "sessions" / "-project" / "active" / "session.jsonl"

    memory.append_mark(session, "session_start")
    memory.append_message(session, {"role": "user", "content": "hello"})
    memory.append_message(session, {"role": "assistant", "content": "world"})

    assert memory.load_replay_messages(session) == [
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": "world"},
    ]


def test_from_env_jsrc_boolean_numeric_settings_fall_back_to_defaults(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("JS_SESSION", raising=False)
    for name in (
        "JS_MAX_OUTPUT_TOKENS",
        "JS_PARALLEL_RESULTS_MAX",
        "JS_PARALLEL_TOOLS_MAX",
        "JS_SHELL_OUTPUT_MAX",
        "JS_TOOL_RESULT_MAX",
        "JS_FETCH_TIMEOUT",
        "JS_INLINE_CODE_TIMEOUT",
    ):
        monkeypatch.delenv(name, raising=False)
    config_dir = tmp_path / ".js"
    config_dir.mkdir(parents=True)
    (config_dir / "jsrc").write_text(
        """set OUTPUT_TOKENS_MAX true
set PARALLEL_RESULTS_MAX true
set PARALLEL_TOOLS_MAX true
set SHELL_OUTPUT_MAX true
set TOOL_RESULT_MAX true
set FETCH_TIMEOUT true
set INLINE_CODE_TIMEOUT true
set READ_LINES_MAX true
set FILE_BYTES_MAX true
set SUBAGENT_DEPTH_MAX true
""",
        encoding="utf-8",
    )

    actual = from_env(save_session=False)

    assert actual.max_output_tokens is None
    assert actual.max_tool_results_per_turn_bytes == settings.default_value("PARALLEL_RESULTS_MAX")
    assert actual.max_parallel_tools == settings.default_value("PARALLEL_TOOLS_MAX")
    assert actual.max_bash_output_bytes == settings.default_value("SHELL_OUTPUT_MAX")
    assert actual.max_tool_result_bytes == settings.default_value("TOOL_RESULT_MAX")
    assert actual.fetch_timeout_s == settings.default_value("FETCH_TIMEOUT")
    assert actual.inline_code_timeout_s == settings.default_value("INLINE_CODE_TIMEOUT")
    assert actual.max_read_lines == settings.default_value("READ_LINES_MAX")
    assert actual.max_file_bytes == settings.default_value("FILE_BYTES_MAX")
    assert actual.task_max_depth == settings.default_value("SUBAGENT_DEPTH_MAX")

def test_from_env_respects_provider_runtime_caps_agent_and_no_save(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("JS_PROVIDER", "openai")
    monkeypatch.setenv("JS_MODEL", "custom-model")
    monkeypatch.setenv("JS_BASE_URL", "http://proxy.test/v1")
    monkeypatch.setenv("JS_API_KEY", "sk-proxy")
    monkeypatch.setenv("JS_DEFAULT_AGENT", "agent_one")
    monkeypatch.setenv("JS_DEBUG_LOG", "1")
    monkeypatch.setenv("JS_TRACE", "0")
    monkeypatch.setenv("JS_REASONING", "max")
    monkeypatch.setenv("JS_MAX_OUTPUT_TOKENS", "1234")
    monkeypatch.setenv("JS_PARALLEL_RESULTS_MAX", "7")
    monkeypatch.setenv("JS_PARALLEL_TOOLS_MAX", "23")
    monkeypatch.setenv("JS_SHELL_OUTPUT_MAX", "4567")
    monkeypatch.setenv("JS_TOOL_RESULT_MAX", "8910")
    monkeypatch.setenv("JS_FETCH_TIMEOUT", "42")
    monkeypatch.setenv("JS_INLINE_CODE_TIMEOUT", "77")
    monkeypatch.setenv("JS_VISION", "0")
    monkeypatch.delenv("JS_SESSION", raising=False)

    actual = from_env(save_session=False)

    expected_state_dir = tmp_path / ".js" / "var" / "cache" / "agents" / "agent_one"
    assert actual.agent_id == "agent_one"
    assert actual.agent_dir == expected_state_dir
    assert actual.session_file == Path(os.devnull)
    assert actual.history_file == tmp_path / ".js" / "var" / "sessions" / "history.jsonl"
    assert all(path.name == "agent_one" for path in actual.prompts_dir)
    assert actual.model == "custom-model"
    assert actual.provider_id == "openai"
    assert actual.provider_base_url == "http://proxy.test/v1"
    assert actual.provider_api_key == "sk-proxy"
    # Official OPENAI_* env vars are NOT copied into Config.
    assert not hasattr(actual, "OPENAI_API_BASE")
    assert not hasattr(actual, "OPENAI_API_KEY")
    assert actual.trace is False
    # `max` is a real ladder stop (reasoning.py), kept as it is.
    assert actual.reasoning_effort == "max"
    assert actual.max_output_tokens == 1234
    assert actual.max_tool_results_per_turn_bytes == 7
    assert actual.max_parallel_tools == 23
    assert actual.max_bash_output_bytes == 4567
    assert actual.max_tool_result_bytes == 8910
    assert actual.fetch_timeout_s == 42
    assert actual.inline_code_timeout_s == 77
    assert actual.vision_enabled is False
    # save_session=False means no session file, no latest.json.
    assert not (expected_state_dir / "latest.json").exists()
    assert not (tmp_path / ".js" / "var" / "sessions").exists()
    # JS_DEBUG_LOG of a run that saves no chat writes under var/log/, outside the sessions.
    assert actual.debug_log == tmp_path / ".js" / "var" / "log" / "agent_one" / "events.jsonl"


def test_resolve_session_file_creates_and_resumes_a_named_session(tmp_path):
    sessions_dir = tmp_path / "sessions" / "agent"

    created = resolve_session_file(sessions_dir, "mcp-lazy-integration.slice02", create=True)
    created.write_text("keep me\n", encoding="utf-8")
    resumed = resolve_session_file(sessions_dir, "mcp-lazy-integration.slice02", create=True)

    assert created == sessions_dir / "mcp-lazy-integration.slice02" / "session.jsonl"
    assert resumed == created
    assert resumed.read_text(encoding="utf-8") == "keep me\n"


def test_named_session_creation_respects_save_flag_and_updates_latest(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("JS_SESSION", raising=False)

    with pytest.raises(ValueError):
        from_env(session="batch-slice01", save_session=False)

    actual = from_env(session="batch-slice01", save_session=True)
    latest = json.loads((actual.agent_dir / "latest.json").read_text(encoding="utf-8"))

    assert actual.session_file == actual.sessions_dir / "batch-slice01" / "session.jsonl"
    assert actual.session_file.is_file()
    assert latest["session_name"] == "batch-slice01"
    assert session_store.read_latest(actual.agent_dir) == actual.session_file


