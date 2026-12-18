from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from js import memory, paths, session_store, settings
from js.config import derive_session_name, from_env, resolve_session_file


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

    actual = memory.load_messages(session)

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

    actual = memory.load_messages(session)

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

    assert memory.load_messages(session) == [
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


@pytest.mark.parametrize(
    "session",
    [
        "",
        ".",
        "..",
        "../outside",
        "nested/../outside",
        "nested//outside",
        "nested/./outside",
        "session.jsonl",
        r"nested\outside",
        "nested/new",
        " padded",
        "padded ",
        "nul\x00name",
        "line\nbreak",
        "bad\udcffbytes",
        "x" * 256,
    ],
)
def test_resolve_session_file_rejects_unsafe_names_without_creating_files(tmp_path, session):
    sessions_dir = tmp_path / "agent" / "sessions"

    with pytest.raises(ValueError):
        resolve_session_file(sessions_dir, session, create=True)

    assert not sessions_dir.exists()


def test_resolve_session_file_resumes_pasted_relative_path_of_existing_session(tmp_path):
    # A path pasted back out of `--list`/`latest.json` names the session it points
    # at. Taken literally the leading components are mkdir'd under the agent dir
    # and the resume silently lands in a new empty session.
    sessions_dir = tmp_path / "sessions" / "-project"
    existing = sessions_dir / "repl-2026-08-30-13-02" / "session.jsonl"
    existing.parent.mkdir(parents=True)
    existing.write_text("history\n", encoding="utf-8")

    for pasted in (
        ".js/sessions/-project/repl-2026-08-30-13-02",
        "-project/repl-2026-08-30-13-02",
        "repl-2026-08-30-13-02",
    ):
        assert resolve_session_file(sessions_dir, pasted, create=True) == existing
    # A name is used as given: one naming the record, not the chat, is refused.
    for pasted in ("-project/repl-2026-08-30-13-02/session.jsonl", "repl-2026-08-30-13-02/session.jsonl"):
        with pytest.raises(ValueError):
            resolve_session_file(sessions_dir, pasted, create=True)

    assert existing.read_text(encoding="utf-8") == "history\n"
    assert not (sessions_dir / ".local").exists()


def test_a_new_nested_name_is_refused_and_creates_nothing(tmp_path):
    # Tail matching only ever finds; a new chat's name is one directory name.
    sessions_dir = tmp_path / "sessions" / "agent"

    with pytest.raises(ValueError):
        resolve_session_file(sessions_dir, "batch/slice01", create=True)
    assert not (sessions_dir / "batch").exists()


def test_resolve_session_file_rejects_relative_traversal_even_when_target_exists(tmp_path):
    sessions_dir = tmp_path / "agent" / "sessions"
    outside = tmp_path / "outside.jsonl"
    sessions_dir.mkdir(parents=True)
    outside.write_text("", encoding="utf-8")

    with pytest.raises(ValueError):
        resolve_session_file(sessions_dir, "../../outside.jsonl", create=True)
    assert outside.read_text(encoding="utf-8") == ""


def test_resolve_session_file_only_resumes_existing_absolute_path_inside_the_sessions_tree(tmp_path):
    sessions_dir = paths.sessions_root() / "-work"
    sessions_dir.mkdir(parents=True)
    existing = sessions_dir / "existing" / "session.jsonl"
    existing.parent.mkdir()
    existing.write_text("history\n", encoding="utf-8")
    elsewhere = paths.sessions_root() / "-other" / "there" / "session.jsonl"
    elsewhere.parent.mkdir(parents=True)
    elsewhere.write_text("there\n", encoding="utf-8")
    outside = tmp_path / "outside.jsonl"
    outside.write_text("outside\n", encoding="utf-8")

    assert resolve_session_file(sessions_dir, str(existing), create=True) == existing
    assert resolve_session_file(sessions_dir, str(existing.parent), create=True) == existing
    assert existing.read_text(encoding="utf-8") == "history\n"
    assert resolve_session_file(sessions_dir, str(elsewhere), create=True) == elsewhere
    with pytest.raises(ValueError):
        resolve_session_file(sessions_dir, str(outside), create=True)

    missing = sessions_dir / "missing" / "session.jsonl"
    with pytest.raises(ValueError):
        resolve_session_file(sessions_dir, str(missing), create=True)
    assert not missing.exists()


def test_generated_sessions_remain_unique_and_latest_tracks_each(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("JS_SESSION", raising=False)

    first = from_env()
    second = from_env()
    latest = json.loads((second.agent_dir / "latest.json").read_text(encoding="utf-8"))

    assert first.session_file != second.session_file
    assert first.session_file.is_file()
    assert second.session_file.is_file()
    assert session_store.read_latest(second.agent_dir) == second.session_file
    assert latest["session_name"] == session_store.display_name(second.session_file)


def test_derived_session_names_are_stable_safe_and_isolated(tmp_path):
    cwd = tmp_path / "project"
    same = derive_session_name("agent-a", cwd / "missing" / "..", "opaque-key")

    assert same == derive_session_name("agent-a", cwd, "opaque-key")
    assert same.startswith("derived-")
    assert len(same) == len("derived-") + 64
    assert same != derive_session_name("agent-b", cwd, "opaque-key")
    assert same != derive_session_name("agent-a", tmp_path / "elsewhere", "opaque-key")
    assert same != derive_session_name("agent-a", cwd, "other-key")


def test_load_messages_strips_orphan_reasoning_without_rewriting_file(tmp_path):
    """Pre-fix sessions (or any provider that bill-then-discard reasoning) can
    carry ``reasoning_content`` on a tool-free assistant turn. The loader MUST
    strip it from the rebuilt in-memory conversation (DeepSeek token-efficiency
    fix: the field is wasted on a tool-free turn) while leaving the JSONL bytes
    on disk untouched (archive value)."""
    session = tmp_path / "session.jsonl"
    pre_fix_records = [
        {"kind": "message", "version": 1, "ts": 1,
         "message": {"role": "user", "content": "go"}},
        {"kind": "message", "version": 1, "ts": 2,
         "message": {
             "role": "assistant",
             "content": "no tools used",
             "reasoning_content": "wasted-deepseek-thoughts-that-cost-tokens",
         }},
        {"kind": "message", "version": 1, "ts": 3,
         "message": {
             "role": "assistant",
             "content": "",
             "tool_calls": [
                 {"id": "call_x", "type": "function",
                  "function": {"name": "fs_search", "arguments": "{}"}},
             ],
             "reasoning_content": "needed-because-tool-call",
         }},
        {"kind": "message", "version": 1, "ts": 4,
         "message": {"role": "tool", "tool_call_id": "call_x", "name": "fs_search", "content": "ok"}},
    ]
    raw_bytes = "\n".join(json.dumps(r) for r in pre_fix_records) + "\n"
    session.write_text(raw_bytes, encoding="utf-8")

    rebuilt = memory.load_messages(session)

    # The tool-free assistant turn loses its reasoning_content in the rebuilt convo.
    assert rebuilt[1] == {"role": "assistant", "content": "no tools used"}
    # The tool-call assistant turn keeps it (DeepSeek requires it there).
    assert rebuilt[2]["role"] == "assistant"
    assert rebuilt[2].get("reasoning_content") == "needed-because-tool-call"
    assert rebuilt[2].get("tool_calls")
    # The on-disk bytes are untouched — the archive copy of the tool-free
    # assistant turn still has the wasted reasoning_content.
    assert session.read_text(encoding="utf-8") == raw_bytes
    assert "wasted-deepseek-thoughts-that-cost-tokens" in session.read_text(encoding="utf-8")
