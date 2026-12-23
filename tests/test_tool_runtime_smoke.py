from __future__ import annotations

import asyncio
import base64
import json
import re
import shutil

import ai
import pytest
from tool_loading import after_loading
from turn_driver import config as turn_config, one_turn, registry as turn_registry, run as run_turn

from js import (
    capped_process,
    history_record,
    model_client,
    result_caps,
    setcmd,
    settings,
    tool_args,
    tool_calls,
    tool_errors,
    tool_result_messages,
    toolkit as runtime_tools,
)
from js.model_client import ModelStreamResult, ModelToolCall
from js.toolkit import (
    Tool,
    ToolContext,
    file_search,
    fs,
    fs_tools,
    outcome,
    patch,
    shell,
    subagents,
)
from js.toolkit.core import ToolResult
from js.toolkit.registry import ToolRegistry, build_default_registry

NUMBERED_RE = re.compile(r"^1\|alpha$", re.MULTILINE)


def test_numbered_read_patch_and_undo_are_grounded_in_temp_cwd(tmp_path):
    target = tmp_path / "sample.txt"
    target.write_text("alpha\nbeta\n", encoding="utf-8")
    context = ToolContext(cwd=tmp_path, file_require_read=True)

    unread_patch = patch.patch(path="sample.txt", old_string="alpha", new_string="ALPHA", context=context)
    assert unread_patch.startswith("ERROR") and "sample.txt" in unread_patch

    read_result = fs.fs_read("sample.txt", context=context)
    assert NUMBERED_RE.search(read_result)
    assert "2" in read_result and "|beta" in read_result

    patch_result = patch.patch(path="sample.txt", old_string="alpha", new_string="ALPHA", context=context)
    assert patch_result.startswith(f"patched {target}")
    assert target.read_text(encoding="utf-8") == "ALPHA\nbeta\n"

    undo_result = fs.undo("sample.txt", context=context)
    assert undo_result.startswith(f"restored {target}")
    assert target.read_text(encoding="utf-8") == "alpha\nbeta\n"


def test_read_prefix_is_the_line_number_alone(tmp_path):
    target = tmp_path / "numbered.txt"
    target.write_text("alpha\nbeta\n", encoding="utf-8")
    context = ToolContext(cwd=tmp_path)

    rendered = fs.fs_read("numbered.txt", context=context)

    assert rendered.splitlines() == ["1|alpha", "2|beta"]


def _read_file(tmp_path, name: str, body: str) -> tuple:
    """A file plus a context that has already read it, so the read-before-edit
    guard is satisfied and the test is about patching, not about the guard."""
    target = tmp_path / name
    target.write_text(body, encoding="utf-8")
    context = ToolContext(cwd=tmp_path)
    fs.fs_read(name, context=context)
    return target, context


def test_patch_scalar_form_accepts_search_and_content_aliases(tmp_path):
    target, context = _read_file(tmp_path, "aliased.txt", "alpha\nbeta\n")

    named = patch.patch(file_path="aliased.txt", old_string="alpha", new_string="ALPHA", context=context)
    aliased = patch.patch(path="aliased.txt", search="beta", content="BETA", context=context)

    assert named.startswith(f"patched {target} (1 replacement, hash ")
    assert aliased.startswith(f"patched {target} (1 replacement, hash ")
    assert "+BETA" in aliased
    assert target.read_text(encoding="utf-8") == "ALPHA\nBETA\n"


def test_patch_edits_list_applies_in_order_so_later_edits_see_earlier_results(tmp_path):
    target, context = _read_file(tmp_path, "chain.txt", "one\ntwo\n")

    result = patch.patch(
        file_path="chain.txt",
        edits=[
            {"old_string": "one", "new_string": "two"},   # file now has two\ntwo
            {"old_string": "two\ntwo", "new_string": "three"},  # only matches after edit 1
        ],
        context=context,
    )

    assert result.startswith(f"patched {target} (2 edits, hash ")
    assert target.read_text(encoding="utf-8") == "three\n"


def test_patch_edits_arriving_as_a_json_string_are_parsed_before_dispatch(tmp_path, monkeypatch):
    """Grammar-constrained backends hand back a nested array as an escaped JSON
    string. The batch form was then rejected by schema validation before `patch`
    ever ran, so only the scalar form worked."""
    target, context = _read_file(tmp_path, "serialized.txt", "one\ntwo\n")
    tool = next(item for item in fs_tools.tools() if item.name == "patch")
    arguments = json.dumps({
        "file_path": "serialized.txt",
        "edits": json.dumps([
            {"old_string": "one", "new_string": "ONE"},
            {"old_string": "two", "new_string": "TWO"},
        ]),
    })

    turn = run_turn(tmp_path, monkeypatch, turn_registry(tool), [[("call_1", "patch", arguments)]],
                    context=context)

    assert [event["invalid"] for event in turn.events("tool_call_batch_normalized")] == [0]
    assert turn.results()["call_1"].startswith(f"patched {target} (2 edits, hash ")
    assert target.read_text(encoding="utf-8") == "ONE\nTWO\n"


def test_patch_edits_list_is_atomic_when_a_later_edit_cannot_match(tmp_path):
    target, context = _read_file(tmp_path, "atomic.txt", "alpha\nbeta\n")
    before = target.read_bytes()

    result = patch.patch(
        file_path="atomic.txt",
        edits=[
            {"old_string": "alpha", "new_string": "ALPHA"},
            {"old_string": "gamma", "new_string": "GAMMA"},
        ],
        context=context,
    )

    assert result.startswith("ERROR: edit 2: Could not find match for search text: 'gamma'")
    # The first edit resolved cleanly; nothing may reach disk regardless.
    assert target.read_bytes() == before
    assert not context.undo.count(target)


def test_patch_identical_edit_is_skipped_in_both_scalar_and_list_form(tmp_path):
    target, context = _read_file(tmp_path, "noop.txt", "alpha\nbeta\n")
    before = target.read_bytes()

    scalar = patch.patch(file_path="noop.txt", old_string="alpha", new_string="alpha", context=context)
    assert not scalar.startswith("ERROR")
    assert target.read_bytes() == before

    listed = patch.patch(
        file_path="noop.txt",
        edits=[
            {"old_string": "alpha", "new_string": "ALPHA"},
            {"old_string": "beta", "new_string": "beta"},
        ],
        context=context,
    )

    assert listed.startswith(f"patched {target}")
    assert "edit 2" in listed
    assert target.read_text(encoding="utf-8") == "ALPHA\nbeta\n"


def test_patch_ambiguous_match_needs_replace_all_in_both_forms(tmp_path):
    target, context = _read_file(tmp_path, "dupes.txt", "x = 1\ny = 1\n")

    scalar_rejected = patch.patch(file_path="dupes.txt", old_string="1", new_string="2", context=context)
    list_rejected = patch.patch(
        file_path="dupes.txt",
        edits=[{"old_string": "1", "new_string": "2"}],
        context=context,
    )
    assert scalar_rejected.startswith("ERROR: Multiple matches found for search text: '1'")
    assert list_rejected.startswith("ERROR: edit 1: Multiple matches found for search text: '1'")
    assert target.read_text(encoding="utf-8") == "x = 1\ny = 1\n"

    scalar_ok = patch.patch(file_path="dupes.txt", old_string="1", new_string="2", replace_all=True, context=context)
    assert scalar_ok.startswith(f"patched {target} (2 replacements, hash ")
    assert target.read_text(encoding="utf-8") == "x = 2\ny = 2\n"

    list_ok = patch.patch(
        file_path="dupes.txt",
        edits=[{"old_string": "2", "new_string": "3", "replace_all": True}],
        context=context,
    )
    assert list_ok.startswith(f"patched {target} (1 edit, hash ")
    assert target.read_text(encoding="utf-8") == "x = 3\ny = 3\n"


def test_patch_rejects_mixing_the_scalar_form_with_edits(tmp_path):
    target, context = _read_file(tmp_path, "mixed.txt", "alpha\n")
    before = target.read_bytes()

    mixed = patch.patch(
        file_path="mixed.txt",
        old_string="alpha",
        new_string="ALPHA",
        edits=[{"old_string": "alpha", "new_string": "OMEGA"}],
        context=context,
    )
    with_flag = patch.patch(
        file_path="mixed.txt",
        replace_all=True,
        edits=[{"old_string": "alpha", "new_string": "OMEGA"}],
        context=context,
    )

    expected = (
        "ERROR: pass either the scalar form (old_string/new_string/replace_all) "
        "or edits, not both"
    )
    assert mixed == expected
    assert with_flag == expected
    assert target.read_bytes() == before


def test_patch_edits_list_still_requires_a_prior_read(tmp_path):
    target = tmp_path / "unread.txt"
    target.write_text("alpha\n", encoding="utf-8")
    context = ToolContext(cwd=tmp_path, file_require_read=True)

    result = patch.patch(
        file_path="unread.txt",
        edits=[{"old_string": "alpha", "new_string": "ALPHA"}],
        context=context,
    )

    assert result.startswith("ERROR") and "unread.txt" in result
    assert target.read_text(encoding="utf-8") == "alpha\n"


def test_patch_refuses_a_match_outside_the_ranges_actually_read(tmp_path):
    target = tmp_path / "ranged.txt"
    target.write_text("one\ntwo\nthree\nfour\nfive\nsix\n", encoding="utf-8")
    context = ToolContext(cwd=tmp_path, file_require_read=True)
    fs.fs_read("ranged.txt", start_line=1, end_line=2, context=context)

    blocked = patch.patch(
        file_path="ranged.txt",
        old_string="five",
        new_string="FIVE",
        context=context,
    )

    assert blocked == "ERROR: You must read the target line (5) before attempting to edit it."
    assert target.read_text(encoding="utf-8") == "one\ntwo\nthree\nfour\nfive\nsix\n"


def test_patch_accepts_target_covered_by_union_of_ranged_reads(tmp_path):
    target = tmp_path / "pieces.txt"
    target.write_text("one\ntwo\nthree\nfour\nfive\nsix\n", encoding="utf-8")
    context = ToolContext(cwd=tmp_path, file_require_read=True)
    fs.fs_read("pieces.txt", start_line=1, end_line=2, context=context)
    fs.fs_read("pieces.txt", start_line=4, end_line=5, context=context)

    # The guard is on: line 3, between the two reads, is still refused.
    gap = patch.patch(file_path="pieces.txt", old_string="three", new_string="THREE", context=context)
    assert gap == "ERROR: You must read the target line (3) before attempting to edit it."

    result = patch.patch(
        file_path="pieces.txt",
        old_string="four\nfive",
        new_string="FOUR\nFIVE",
        context=context,
    )

    assert result.startswith(f"patched {target}")
    assert target.read_text(encoding="utf-8") == "one\ntwo\nthree\nFOUR\nFIVE\nsix\n"


def test_implicit_read_page_does_not_unlock_unrendered_remainder(tmp_path):
    target = tmp_path / "paged.txt"
    target.write_text("one\ntwo\nthree\nfour\n", encoding="utf-8")
    context = ToolContext(cwd=tmp_path, max_read_lines=2, file_require_read=True)
    fs.fs_read("paged.txt", context=context)

    result = patch.patch(
        file_path="paged.txt",
        old_string="four",
        new_string="FOUR",
        context=context,
    )

    assert result == "ERROR: You must read the target line (4) before attempting to edit it."
    assert target.read_text(encoding="utf-8") == "one\ntwo\nthree\nfour\n"


def test_undo_reverts_a_whole_multi_edit_patch_in_one_step(tmp_path):
    target, context = _read_file(tmp_path, "undoable.txt", "one\ntwo\nthree\n")

    patched = patch.patch(
        file_path="undoable.txt",
        edits=[
            {"old_string": "one", "new_string": "ONE"},
            {"old_string": "two", "new_string": "TWO"},
            {"old_string": "three", "new_string": "THREE"},
        ],
        context=context,
    )
    assert patched.startswith(f"patched {target} (3 edits, hash ")
    assert target.read_text(encoding="utf-8") == "ONE\nTWO\nTHREE\n"

    undone = fs.undo("undoable.txt", context=context)

    assert undone.startswith(f"restored {target}")
    assert target.read_text(encoding="utf-8") == "one\ntwo\nthree\n"


def test_patch_empty_or_malformed_edits_list_is_rejected(tmp_path):
    target, context = _read_file(tmp_path, "shape.txt", "alpha\n")
    before = target.read_bytes()

    empty = patch.patch(file_path="shape.txt", edits=[], context=context)
    missing_new = patch.patch(file_path="shape.txt", edits=[{"old_string": "alpha"}], context=context)
    not_an_object = patch.patch(file_path="shape.txt", edits=["alpha"], context=context)

    assert empty == "ERROR: edits must be a non-empty list of {old_string, new_string} objects"
    assert missing_new == "ERROR: edit 1: every edit requires old_string and new_string"
    assert not_an_object == "ERROR: edit 1: each edit must be an object with old_string and new_string"
    assert target.read_bytes() == before


def test_patch_matches_crlf_search_text_per_edit(tmp_path):
    # An old_string the model wrote with CRLF must match, and must keep
    # matching for a later edit against the already-rewritten text.
    target = tmp_path / "crlf.txt"
    target.write_bytes(b"alpha\r\nbeta\r\ngamma\r\n")
    context = ToolContext(cwd=tmp_path)
    fs.fs_read("crlf.txt", context=context)

    result = patch.patch(
        file_path="crlf.txt",
        edits=[
            {"old_string": "alpha\r\nbeta", "new_string": "one\r\ntwo"},
            {"old_string": "two\r\ngamma", "new_string": "three"},
        ],
        context=context,
    )

    assert result.startswith(f"patched {target} (2 edits, hash ")
    assert target.read_text(encoding="utf-8") == "one\nthree\n"
    assert target.read_bytes() == b"one\r\nthree\r\n"


def test_read_boolean_line_range_values_are_ignored(tmp_path):
    target = tmp_path / "lines.txt"
    target.write_text("alpha\nbeta\n", encoding="utf-8")
    context = ToolContext(cwd=tmp_path)

    actual = fs.fs_read("lines.txt", start_line=True, end_line=True, context=context)

    assert "alpha" in actual
    assert "beta" in actual
    assert "invalid line range" not in actual


def test_read_start_past_eof_returns_non_error_note(tmp_path):
    target = tmp_path / "lines.txt"
    target.write_text("alpha\nbeta\n", encoding="utf-8")
    context = ToolContext(cwd=tmp_path)

    actual = fs.fs_read("lines.txt", start_line=50, end_line=80, context=context)

    assert not actual.startswith("ERROR")
    assert "2 total lines" in actual
    assert "start_line=50" in actual


def test_write_replaces_an_existing_file_once_it_has_been_read(tmp_path):
    target = tmp_path / "known.txt"
    target.write_text("old\n", encoding="utf-8")
    context = ToolContext(cwd=tmp_path, file_require_read=True)

    assert fs.write("known.txt", "new\n", context=context).startswith("ERROR")
    assert fs.write("known.txt", "new\n", overwrite=True, context=context).startswith("ERROR")
    assert target.read_text(encoding="utf-8") == "old\n"
    fs.fs_read("known.txt", context=context)

    assert fs.write("known.txt", "new\n", context=context).startswith(f"wrote 4 bytes to {target}")
    assert target.read_text(encoding="utf-8") == "new\n"


def test_write_require_overwrite_also_demands_the_flag_on_a_read_file(tmp_path):
    target = tmp_path / "guarded.txt"
    target.write_text("old\n", encoding="utf-8")
    context = ToolContext(cwd=tmp_path, write_require_overwrite=True)
    fs.fs_read("guarded.txt", context=context)

    refused = fs.write("guarded.txt", "new\n", context=context)
    assert refused.startswith("ERROR") and "overwrite=true" in refused
    assert target.read_text(encoding="utf-8") == "old\n"

    assert fs.write("guarded.txt", "new\n", overwrite=True, context=context).startswith(f"wrote 4 bytes to {target}")
    assert target.read_text(encoding="utf-8") == "new\n"


def test_write_overwrite_is_authorized_by_a_partial_read(tmp_path):
    target = tmp_path / "partial.txt"
    target.write_text("one\ntwo\nthree\n", encoding="utf-8")
    context = ToolContext(cwd=tmp_path)
    fs.fs_read("partial.txt", start_line=1, end_line=1, context=context)

    written = fs.write("partial.txt", "replacement\n", overwrite=True, context=context)

    assert written.startswith(f"wrote 12 bytes to {target}")
    assert target.read_text(encoding="utf-8") == "replacement\n"


def test_undo_restores_created_file_to_nonexistent_state(tmp_path):
    context = ToolContext(cwd=tmp_path)
    target = tmp_path / "created.txt"

    write_result = fs.write("created.txt", "new file\n", context=context)
    undo_result = fs.undo("created.txt", context=context)

    assert write_result.startswith(f"wrote 9 bytes to {target}")
    assert undo_result.startswith(f"restored deletion state for {target}")
    assert not target.exists()


def test_remove_directory_snapshot_can_be_restored_by_undo(tmp_path):
    context = ToolContext(cwd=tmp_path)
    root = tmp_path / "tree"
    nested = root / "nested"
    nested.mkdir(parents=True)
    (root / "top.txt").write_text("top\n", encoding="utf-8")
    (nested / "child.txt").write_text("child\n", encoding="utf-8")

    remove_result = fs.remove("tree", context=context)
    undo_result = fs.undo("tree", context=context)

    assert remove_result == f"removed {root}"
    assert undo_result == f"restored directory {root}"
    assert (root / "top.txt").read_text(encoding="utf-8") == "top\n"
    assert (nested / "child.txt").read_text(encoding="utf-8") == "child\n"


def test_remove_small_file_deletes_it_and_keeps_a_snapshot(tmp_path):
    context = ToolContext(cwd=tmp_path)
    target = tmp_path / "small.txt"
    target.write_text("small\n", encoding="utf-8")

    result = fs.remove("small.txt", context=context)

    assert result == f"removed {target}"
    assert not target.exists()
    assert context.undo.count(target) == 1
    assert fs.undo("small.txt", context=context).startswith("restored")
    assert target.read_text(encoding="utf-8") == "small\n"


def test_remove_chonker_deletes_without_a_snapshot(tmp_path, monkeypatch):
    context = ToolContext(cwd=tmp_path)
    target = tmp_path / "big.log"
    target.write_text("not actually big\n", encoding="utf-8")

    maximum = settings.default_value("UNDO_SNAPSHOT_BYTES_MAX")
    monkeypatch.setattr(fs, "_path_size_no_follow", lambda path, *, cap: maximum + 1)

    result = fs.remove("big.log", context=context)

    assert result == f"removed {target} (over UNDO_SNAPSHOT_BYTES_MAX, so undo cannot restore it)"
    assert not target.exists()
    assert fs.undo("big.log", context=context).startswith("ERROR: discarded unusable snapshot")
    assert not target.exists()


def test_remove_symlink_does_not_follow_target_and_undo_restores_link(tmp_path):
    context = ToolContext(cwd=tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    kept = outside / "keep.txt"
    kept.write_text("keep\n", encoding="utf-8")
    link = tmp_path / "link"
    link.symlink_to(outside, target_is_directory=True)

    remove_result = fs.remove("link", context=context)
    undo_result = fs.undo("link", context=context)

    assert remove_result == f"removed {link}"
    assert kept.read_text(encoding="utf-8") == "keep\n"
    assert undo_result == f"restored symlink {link}"
    assert link.is_symlink()
    assert link.readlink() == outside

def test_fs_search_negative_offset_and_context_are_ignored(tmp_path):
    (tmp_path / "one.txt").write_text("needle\n", encoding="utf-8")
    (tmp_path / "two.txt").write_text("needle\n", encoding="utf-8")
    context = ToolContext(cwd=tmp_path)

    actual = file_search.fs_search("needle", path=".", offset=-1, context_lines=-1, context=context)

    assert str(tmp_path / "one.txt") in actual
    assert str(tmp_path / "two.txt") in actual


def test_fs_search_boolean_head_limit_is_ignored(tmp_path):
    (tmp_path / "one.txt").write_text("needle\n", encoding="utf-8")
    (tmp_path / "two.txt").write_text("needle\n", encoding="utf-8")
    context = ToolContext(cwd=tmp_path)

    actual = file_search.fs_search("needle", path=".", head_limit=True, context=context)

    assert str(tmp_path / "one.txt") in actual
    assert str(tmp_path / "two.txt") in actual

def test_fs_search_repeated_query_is_deduplicated(tmp_path):
    (tmp_path / "one.txt").write_text("needle\n", encoding="utf-8")
    context = ToolContext(cwd=tmp_path)

    first = file_search.fs_search("needle", path="one.txt", output_mode="files_with_matches", context=context)
    second = file_search.fs_search("needle", path="one.txt", output_mode="files_with_matches", context=context)

    assert str(tmp_path / "one.txt") in first
    assert second == first + "\n[deduplicated repeated search]"


def test_tool_resolution_is_canonical_case_insensitive_and_not_compat_alias_based():
    registry = build_default_registry()

    assert registry.resolve("read").name == "read"
    assert registry.resolve("Read").name == "read"
    assert registry.resolve("write").name == "write"
    assert registry.resolve("Write").name == "write"
    assert registry.resolve("task").name == "task"
    assert registry.resolve("Task").name == "task"
    assert registry.resolve("grep") is None
    assert registry.resolve("rg") is None
    assert registry.resolve("cat") is None
    assert registry.resolve("delete") is None


def test_runtime_repairs_common_jsonish_argument_shapes():
    assert tool_args.repair_jsonish('{"path":"a",}') == {"path": "a"}
    assert tool_args.repair_jsonish('"{\\"path\\":\\"a\\"}"') == {"path": "a"}
    assert tool_args.repair_jsonish('{"path":"a"') == {"path": "a"}
    assert tool_args.repair_jsonish("") == {}

    with pytest.raises(ValueError, match="tool args must be an object"):
        tool_args.repair_jsonish('["not", "an", "object"]')


def test_canonical_tool_args_preserves_valid_and_repairs_blankable():
    # Valid JSON is returned byte-for-byte (model's exact bytes preserved).
    valid = '{"file_path": "/tmp/out.md", "content": "hi"}'
    assert tool_args.canonical_tool_args(valid) == valid

    # Trailing comma / unclosed brace: js repairs for execution, but the raw
    # string would be blanked to "{}" by the SDK's integrity pass on resend.
    # _canonical_tool_args must substitute the repaired, json-decodable form.
    for bad in ('{"file_path": "/tmp/out.md", "content": "hi",}',
                '{"file_path": "/tmp/out.md", "content": "hi"'):
        fixed = tool_args.canonical_tool_args(bad)
        import json as _json
        assert _json.loads(fixed) == {"file_path": "/tmp/out.md", "content": "hi"}


def test_canonical_tool_args_unwraps_double_encoded_object():
    # O2: a double-encoded payload — valid JSON, but a STRING wrapping the real
    # object — is what local OpenAI-shaped servers (vLLM/llama.cpp/qwen) tend to
    # emit. Execution unwraps it via _repair_jsonish; history must match, or the
    # model is shown its own prior call as a quoted blob and imitates it. The bug
    # was returning the raw string untouched because it happens to be valid JSON.
    import json as _json
    double = '"{\\"file_path\\": \\"/tmp/out.md\\", \\"content\\": \\"hi\\"}"'
    fixed = tool_args.canonical_tool_args(double)
    assert _json.loads(fixed) == {"file_path": "/tmp/out.md", "content": "hi"}
    assert isinstance(_json.loads(fixed), dict)


def test_canonical_tool_args_survives_sdk_integrity_pass():
    """The end-to-end guarantee: a malformed-but-repairable tool call, once
    canonicalized and round-tripped through the SDK's integrity pass, retains
    non-empty json-decodable args instead of being blanked to "{}"."""
    from ai.providers import history_utils

    bad = '{"file_path": "/tmp/out.md", "content": "hi",}'  # trailing comma
    fixed = tool_args.canonical_tool_args(bad)

    asst = ai.assistant_message(
        ai.types.messages.ToolCallPart(
            tool_call_id="c1", tool_name="write", tool_args=fixed
        )
    )
    tool_res = ai.tool_message(
        ai.types.messages.ToolResultPart(
            tool_call_id="c1", tool_name="write", result="ok"
        )
    )
    prepared = history_utils.repair([ai.user_message("hi"), asst, tool_res])

    seen = [
        part.tool_args
        for msg in prepared
        for part in msg.parts
        if isinstance(part, ai.types.messages.ToolCallPart)
    ]
    assert seen, "expected a tool call in the prepared history"
    import json as _json
    for args in seen:
        assert args != "{}", "args were blanked by the integrity pass"
        assert _json.loads(args) == {"file_path": "/tmp/out.md", "content": "hi"}


def test_sanitize_assistant_message_repairs_sdk_tool_call_parts():
    bad = '{"file_path": "/tmp/out.md", "content": "hi"'  # unclosed brace
    msg = ai.assistant_message(
        ai.types.messages.ToolCallPart(
            tool_call_id="c1", tool_name="write", tool_args=bad
        )
    )
    fixed_msg = tool_calls.sanitize_assistant_message(msg)
    import json as _json
    parts = [
        p for p in fixed_msg.parts
        if isinstance(p, ai.types.messages.ToolCallPart)
    ]
    assert parts and _json.loads(parts[0].tool_args) == {
        "file_path": "/tmp/out.md",
        "content": "hi",
    }
    # Untouched when already valid: same object back.
    good = ai.assistant_message(
        ai.types.messages.ToolCallPart(
            tool_call_id="c2", tool_name="write",
            tool_args='{"file_path": "/tmp/out.md", "content": "hi"}',
        )
    )
    assert tool_calls.sanitize_assistant_message(good) is good


def test_an_error_streak_steers_at_its_limit_and_resets_after_success():
    tracker = tool_errors.ToolErrorTracker(limit=2)

    assert tracker.record("read", "ERROR: bad path") == "ERROR: bad path"
    assert tracker.steer_due() == []
    assert tracker.record("read", "ERROR: bad path") == "ERROR: bad path"
    assert tracker.steer_due() == [("read", 2)]

    assert tracker.record("read", "ok") == "ok"
    tracker.record("read", "ERROR: bad path")
    tracker.record("read", "ERROR: bad path")
    assert tracker.steer_due() == [("read", 2)]


def test_dispatch_uses_canonical_name_and_repairs_args(tmp_path, monkeypatch):
    context = ToolContext(cwd=tmp_path)

    turn = run_turn(tmp_path, monkeypatch, build_default_registry().select(["read:eager", "write:eager"]), [
        [("write", "write", '{"file_path":"created.txt","content":"ok",}')],
        [("missing", "missing_tool", "{}")],
        [("read", "read", '{"file_path":"does-not-exist.txt"}')],
    ], cfg=turn_config(tmp_path, settings={"TOOL_ERRORS_MAX": 2}), context=context)

    results = turn.results()
    assert json.loads(turn.calls()[0][2]) == {"file_path": "created.txt", "content": "ok"}
    assert results["write"].startswith(f"wrote 2 bytes to {tmp_path / 'created.txt'}")
    assert (tmp_path / "created.txt").read_text(encoding="utf-8") == "ok"
    assert [event["tool"] for event in turn.events("tool_ok") if event["call_id"] == "write"] == ["write"]

    error = results["missing"]
    assert "unknown tool" in error and "missing_tool" in error
    assert "tool_discovery" not in error
    assert results["read"].startswith("ERROR")


def _spill_to(tmp_path, monkeypatch) -> None:
    real_spill = result_caps.spill_oversized_result
    monkeypatch.setattr(
        result_caps,
        "spill_oversized_result",
        lambda text, cap, **kwargs: real_spill(text, cap, **{**kwargs, "spill_dir": tmp_path}),
    )


def _clipping_config(tmp_path, read_lines: int):
    """Reads of up to ``read_lines`` lines whose results spill past 2000 bytes,
    with the read-before-edit guard on."""
    return turn_config(tmp_path, file_require_read=True, max_read_lines=read_lines, max_read_bytes=0,
                       max_tool_result_inline_bytes=2000, max_tool_result_bytes=0)


def test_a_read_clipped_by_the_inline_cap_does_not_authorize_unseen_edits(tmp_path, monkeypatch):
    """The read handler records coverage for its full text, but the runtime
    clips the result before the model sees it. Only the delivered preview may
    count as read."""
    _spill_to(tmp_path, monkeypatch)
    context = ToolContext(cwd=tmp_path)
    target = tmp_path / "big.txt"
    target.write_text("".join(f"L{index:05d} filler\n" for index in range(3000)), encoding="utf-8")
    patch = {"file_path": str(target), "old_string": "L02000 filler\n", "new_string": "changed\n"}

    turn = run_turn(tmp_path, monkeypatch, build_default_registry().select(["read:eager", "patch:eager"]), [
        [("read", "read", json.dumps({"file_path": str(target)}))],
        [("late_line", "patch", json.dumps(patch))],
    ], cfg=_clipping_config(tmp_path, 5000), context=context)

    results = turn.results()
    assert len(results["read"].encode("utf-8")) < target.stat().st_size
    assert not context.reads.coverage(target.resolve()).whole
    assert results["late_line"].startswith("ERROR:")
    assert target.read_text(encoding="utf-8").startswith("L00000")
    assert target.read_text(encoding="utf-8").endswith("L02999 filler\n")


def test_a_clipped_read_does_not_revoke_an_earlier_read(tmp_path, monkeypatch):
    """A later clip narrows that read's coverage without erasing lines an
    earlier read already delivered in full."""
    _spill_to(tmp_path, monkeypatch)
    context = ToolContext(cwd=tmp_path)
    target = tmp_path / "big.txt"
    target.write_text("".join(f"L{index:05d} filler\n" for index in range(30000)), encoding="utf-8")

    def patch(line: str) -> str:
        return json.dumps({"file_path": str(target), "old_string": f"{line} filler\n", "new_string": "changed\n"})

    turn = run_turn(tmp_path, monkeypatch, build_default_registry().select(["read:eager", "patch:eager"]), [
        [("page", "read", json.dumps({"file_path": str(target), "start_line": 2500, "end_line": 2510}))],
        [("whole", "read", json.dumps({"file_path": str(target)}))],
        [("earlier", "patch", patch("L02505"))],
        [("unseen", "patch", patch("L20000"))],
    ], cfg=_clipping_config(tmp_path, 50_000), context=context)

    results = turn.results()
    assert "L02505 filler" in results["page"]
    assert len(results["whole"].encode("utf-8")) < target.stat().st_size
    assert not context.reads.coverage(target.resolve()).whole
    assert results["earlier"].startswith("patched ")
    assert results["unseen"].startswith("ERROR:")


_TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/p9sAAAAASUVORK5CYII="
)


def _simple_pdf_bytes(text: str) -> bytes:
    stream = f"BT /F1 24 Tf 72 72 Td ({text}) Tj ET".encode("ascii")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 144] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length " + str(len(stream)).encode("ascii") + b" >>\nstream\n" + stream + b"\nendstream",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for idx, obj in enumerate(objects, 1):
        offsets.append(len(out))
        out.extend(f"{idx} 0 obj\n".encode("ascii"))
        out.extend(obj)
        out.extend(b"\nendobj\n")
    xref = len(out)
    out.extend(f"xref\n0 {len(objects)+1}\n".encode("ascii"))
    out.extend(b"0000000000 65535 f \n")
    for offset in offsets[1:]:
        out.extend(f"{offset:010d} 00000 n \n".encode("ascii"))
    out.extend(f"trailer\n<< /Size {len(objects)+1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode("ascii"))
    return bytes(out)


def test_fs_read_image_returns_marker_without_inline_base64(tmp_path):
    image = tmp_path / "pixel.png"
    image.write_bytes(_TINY_PNG)
    context = ToolContext(cwd=tmp_path, vision_enabled=True)

    result = fs.fs_read("pixel.png", context=context)

    assert result.startswith("IMAGE_RESULT\t")
    _, path, mime, stub = result.split("\t", 3)
    assert path == str(image)
    assert mime == "image/png"
    assert "VISUAL_FILE" in stub
    assert base64.b64encode(_TINY_PNG).decode("ascii") not in result


def test_fs_read_image_oversize_and_vision_off_fallback(tmp_path):
    from PIL import Image

    image = tmp_path / "pixel.png"
    image.write_bytes(_TINY_PNG)

    # An image over 2000 px is not refused, whatever FILE_BYTES_MAX says: the
    # marker names a copy that fits 2000 x 2000, and the text says so.
    tall = tmp_path / "tall.png"
    Image.new("RGB", (600, 5000), (10, 120, 40)).save(tall)
    original = tall.read_bytes()
    small_cap = ToolContext(cwd=tmp_path, max_file_bytes=4, vision_enabled=True)
    _prefix, sent_path, mime, stub = fs.fs_read("tall.png", context=small_cap).split("\t", 3)
    with Image.open(sent_path) as sent:
        assert sent.size == (240, 2000)
    assert mime == "image/png"
    assert "600x5000" in stub and "240x2000" in stub
    assert tall.read_bytes() == original

    # Vision off (the default): a plain text descriptor, never an image marker.
    vision_off = ToolContext(cwd=tmp_path)
    result = fs.fs_read("pixel.png", context=vision_off)
    assert result.startswith(f"VISUAL_FILE {image} mime=image/png")
    assert not result.startswith("IMAGE_RESULT")


def test_build_tool_result_messages_expands_image_marker_with_user_file_part(tmp_path):
    image = tmp_path / "pixel.png"
    image.write_bytes(_TINY_PNG)
    marker = f"IMAGE_RESULT\t{image}\timage/png\tvisual stub"
    messages = tool_result_messages.build_tool_result_messages("call_1", "read", marker)

    assert [msg.role for msg in messages] == ["tool", "user"]
    trp = messages[0].parts[0]
    assert isinstance(trp, ai.types.messages.ToolResultPart)
    assert trp.tool_call_id == "call_1"
    assert trp.tool_name == "read"
    assert not trp.is_error
    assert trp.result == "visual stub"
    assert isinstance(messages[1].parts[0], ai.types.messages.TextPart)
    # The stub goes once, in the tool message; the media message has the label.
    assert messages[1].parts[0].text == history_record.media_label("call_1", "visual stub")
    assert isinstance(messages[1].parts[1], ai.types.messages.FilePart)
    assert messages[1].parts[1].data == _TINY_PNG
    assert messages[1].parts[1].media_type == "image/png"


@pytest.mark.skipif(shutil.which("pdftotext") is None, reason="pdftotext is not installed")
def test_fs_read_pdf_uses_pdftotext(tmp_path):
    pdf = tmp_path / "sample.pdf"
    pdf.write_bytes(_simple_pdf_bytes("Hello PDF Text"))
    context = ToolContext(cwd=tmp_path)

    result = fs.fs_read("sample.pdf", context=context)

    assert "Hello PDF Text" in result
    assert not result.startswith("IMAGE_RESULT")


def test_fs_read_pdf_honors_the_file_cap(tmp_path):
    """A PDF is gauged by max_file_bytes before any bytes are loaded."""
    pdf = tmp_path / "sample.pdf"
    pdf.write_bytes(_simple_pdf_bytes("Hello PDF Text"))
    size = pdf.stat().st_size

    over_file_cap = ToolContext(cwd=tmp_path, max_file_bytes=size - 1, max_read_bytes=size)
    refused_file = fs.fs_read("sample.pdf", context=over_file_cap)

    assert refused_file.startswith("ERROR")
    assert "FILE_BYTES_MAX" in refused_file


@pytest.mark.skipif(shutil.which("pdftotext") is None, reason="pdftotext is not installed")
def test_fs_read_pdf_over_the_read_cap_still_reads(tmp_path):
    """max_read_bytes bounds delivered text, and PDFs have no ranged alternative."""
    pdf = tmp_path / "sample.pdf"
    pdf.write_bytes(_simple_pdf_bytes("Hello PDF Text"))
    size = pdf.stat().st_size

    over_read_cap = ToolContext(cwd=tmp_path, max_file_bytes=size, max_read_bytes=size - 1)
    read_result = fs.fs_read("sample.pdf", context=over_read_cap)

    assert "Hello PDF Text" in read_result


def test_fs_read_pdf_text_is_cut_by_bytes_to_the_result_cap(tmp_path, monkeypatch):
    """Extracted text of multi-byte characters is cut to TOOL_RESULT_MAX bytes,
    not characters, and says it was cut; a cap of 0 cuts nothing."""
    pdf = tmp_path / "sample.pdf"
    pdf.write_bytes(_simple_pdf_bytes("Hello PDF Text"))
    text = "\u00e9\u4e2d" * 400
    monkeypatch.setattr(fs, "run", lambda argv, context: (0, text, ""))

    capped = fs.fs_read("sample.pdf", context=ToolContext(cwd=tmp_path, max_tool_result_bytes=300))
    whole = fs.fs_read("sample.pdf", context=ToolContext(cwd=tmp_path, max_tool_result_bytes=0))

    assert len(capped.encode("utf-8")) <= 300
    assert capped.startswith("\u00e9\u4e2d" * 10)
    assert "TOOL_RESULT_MAX" in capped
    assert whole == text


def test_shell_sanitizes_bool_command_and_invalid_timeouts(tmp_path, monkeypatch):
    """A bool command is empty and refused; an invalid wait falls back to the
    configured window."""
    waits: list[float | None] = []

    class FakeProcess:
        pid = 1
        def running(self): return False
        def elapsed(self): return 0.0
        def snapshot(self): return b"", b""
        def stream(self, name): return capped_process._StreamCapture(0)
        def wait(self, timeout):
            waits.append(timeout)
            return shell.CappedProcessResult(returncode=0, stdout=b"", stderr=b"")

    monkeypatch.setattr(shell, "start_capped", lambda argv, **kw: FakeProcess())
    context = ToolContext(cwd=tmp_path, shell_wait_seconds=42, shell_program="/bin/sh")

    assert shell.shell(True, timeout=True, context=context).startswith("ERROR: command is required")
    shell.shell("echo ok", timeout=-1, context=context)
    shell.shell("echo ok", timeout="bad", context=context)

    assert waits == [42, 42]

def test_shell_runs_shell_program_with_dash_c(tmp_path, monkeypatch):
    fake_shell = tmp_path / "fake-shell"
    fake_shell.write_text(
        "#!/bin/sh\n"
        "printf 'argv0=%s\\n' \"$0\"\n"
        "printf 'arg1=%s\\n' \"$1\"\n"
        "printf 'arg2=%s\\n' \"$2\"\n",
        encoding="utf-8",
    )
    fake_shell.chmod(0o700)
    context = ToolContext(cwd=tmp_path, shell_program=str(fake_shell))

    actual = shell.shell("printf should-not-need-real-shell", context=context)

    assert outcome.shell_exit(actual) == (0, f"argv0={fake_shell}\n"
                                              "arg1=-c\n"
                                              "arg2=printf should-not-need-real-shell\n")


def test_tool_result_record_keeps_image_as_media_ref(tmp_path):
    from js import media

    image = tmp_path / "pixel.png"
    image.write_bytes(_TINY_PNG)
    marker = f"IMAGE_RESULT\t{image}\timage/png\tVISUAL_FILE stub"
    b64 = base64.b64encode(_TINY_PNG).decode("ascii")

    record = tool_result_messages.tool_result_record("c1", "read", marker)

    assert record["content"] == "VISUAL_FILE stub"
    [part] = record["media"]
    assert media.load(part) == _TINY_PNG
    assert b64 not in json.dumps(record)
    # The image outlives its file: replay reads the store, not the path.
    image.unlink()
    wire = history_record.history_to_ai_messages("", [record], vision=True)
    assert [m.role for m in wire] == ["tool", "user"]
    assert wire[1].parts[-1].data == _TINY_PNG
    assert tool_result_messages.tool_result_record("c1", "read", "plain done") == {
        "role": "tool", "tool_call_id": "c1", "name": "read", "content": "plain done"}


def test_alias_profile_rewrites_outgoing_spec_names_and_descriptions():
    registry = build_default_registry().select(["read:lazy", "write:lazy", "task:lazy", "shell:lazy", "fs_search:lazy"])
    specs = registry.openai_specs()
    alias_map = {"read": "Read", "write": "Write", "task": "Task"}

    aliased = tool_calls.aliased_tool_specs(specs, alias_map)
    actual_names = [spec["function"]["name"] for spec in aliased]

    assert actual_names == ["Read", "Write", "fs_search", "shell", "Task"]
    # Originals are untouched (deep-copied).
    assert [spec["function"]["name"] for spec in specs] == ["read", "write", "fs_search", "shell", "task"]
    # Backtick-wrapped cross-references inside descriptions follow the rename:
    # write.md references `read`, so the outgoing write spec must say `Read`.
    write_desc = next(s["function"]["description"] for s in aliased if s["function"]["name"] == "Write")
    assert "`Read`" in write_desc and "`read`" not in write_desc
    # Empty alias map is a no-op returning the same object.
    assert tool_calls.aliased_tool_specs(specs, {}) is specs


def test_alias_profile_skips_existing_tool_name_collisions_from_config():
    live_settings = settings.seed_defaults()
    result = setcmd.set_command(
        live_settings,
        'TOOL_ALIASES [{"match":["openai"],"aliases":{"read":"Write"}}]',
    )
    registry = build_default_registry().select(["read:lazy", "write:lazy"])

    assert result.error is None
    alias_map = tool_calls.resolve_alias_profile(live_settings, "openai-test", None)
    specs = tool_calls.aliased_tool_specs(registry.openai_specs(), alias_map)
    aliased_registry = registry.aliased(alias_map)

    assert [spec["function"]["name"] for spec in specs] == ["read", "write"]
    assert aliased_registry.resolve("WRITE").name == "write"


def test_resolve_alias_profile_matches_model_or_provider_substring():
    settings = {"TOOL_ALIASES": [
        {"match": ["claude"], "aliases": {"read": "Read", "write": "Write", "task": "Task"}},
    ]}
    assert tool_calls.resolve_alias_profile(settings, "openai/proxy-claude-sonnet-4", None) == {
        "read": "Read", "write": "Write", "task": "Task"}
    # Non-matching model id falls through to the default (empty) map.
    assert tool_calls.resolve_alias_profile(settings, "openai/proxy-gpt-5", None) == {}
    # The provider id is also matched against the substrings.
    prov = {"TOOL_ALIASES": [{"match": ["anthropic"], "aliases": {"read": "Read"}}]}
    assert tool_calls.resolve_alias_profile(prov, "some-model", "anthropic") == {"read": "Read"}
    # No profiles configured → empty map → default tool names.
    assert tool_calls.resolve_alias_profile({}, "openai/proxy-claude-sonnet-4", None) == {}


def test_registry_aliased_resolves_noncase_variant_alias_to_canonical():
    base = build_default_registry().select(["read:lazy", "write:lazy"])
    aliased = base.aliased({"read": "view_file"})
    # A non-case-variant alias dispatches back to the canonical handler.
    assert aliased.resolve("view_file").name == "read"
    # Case-insensitive resolution still works.
    assert aliased.resolve("Read").name == "read"
    # Empty/None profile returns the same registry object.
    assert base.aliased({}) is base
    assert base.aliased(None) is base


def test_long_lines_are_returned_whole_for_every_suffix(tmp_path):
    # `read` pages by line, not by column, so a truncated line would be
    # unreachable content. Whole-read caps bound the output instead.
    long_value = "x" * 64_000
    record = f'{{"k":"{long_value}"}}'
    context = ToolContext(cwd=tmp_path)

    (tmp_path / "data.jsonl").write_text(record + "\n", encoding="utf-8")
    (tmp_path / "data.py").write_text(record + "\n", encoding="utf-8")

    jsonl_out = fs.fs_read("data.jsonl", context=context)
    py_out = fs.fs_read("data.py", context=context)

    assert long_value in jsonl_out
    assert long_value in py_out


def test_task_tool_calls_from_one_assistant_batch_run_in_parallel_and_restore_order(tmp_path, monkeypatch):
    import time

    events: list[str] = []
    spans: dict[str, tuple[float, float]] = {}

    async def sleeper(tool, args: dict, context: ToolContext) -> str:
        label = args["label"]
        started = time.perf_counter()
        await asyncio.sleep(0.15 if label == "slow" else 0.01)
        events.append(label)
        spans[label] = (started, time.perf_counter())
        return label.upper()

    monkeypatch.setattr(subagents, "dispatch_fan_out_async", sleeper)
    registry = ToolRegistry(
        tools=(Tool("task", "test task", subagents.task, {"label": {"type": "string"}}, required=("label",)),),
        aliases={"task": "task"},
    )

    turn = run_turn(tmp_path, monkeypatch, registry, [
        [("slow", "task", '{"label":"slow"}'), ("fast", "Task", '{"label":"fast"}')],
    ])

    assert [(message["tool_call_id"], message["content"]) for message in turn.messages
            if message.get("role") == "tool"] == [("slow", "SLOW"), ("fast", "FAST")]
    assert events == ["fast", "slow"]
    # The fast call ran inside the slow one, and the batch took about as long
    # as the slow call alone. Timed from the calls themselves: the turn around
    # them first pays the process's one-time catalog and registry loads.
    assert spans["slow"][0] < spans["fast"][1] < spans["slow"][1]
    assert max(end for _, end in spans.values()) - min(start for start, _ in spans.values()) < 0.25


def test_vision_enabled_for_model_detects_families(monkeypatch):
    from js import config

    monkeypatch.delenv("JS_VISION", raising=False)
    assert config.vision_enabled_for_model("ollama_chat/gemma4:e4b") is True
    assert config.vision_enabled_for_model("openai/qwen3-vl:235b-instruct") is True
    assert config.vision_enabled_for_model("openai/claude-opus-5-5") is True
    assert config.vision_enabled_for_model("anthropic/claude-sonnet-5-5") is True
    # Ids no catalog lists yet fall to the family names.
    for future in ("cpa/claude-opus-6-high", "cpa/claude-7", "openai/gpt-7-xhigh", "xai/grok-5.0", "meta/muse-wonder-3"):
        assert config.vision_enabled_for_model(future) is True, future
    assert config.vision_enabled_for_model("openai/auto/glm-5.1") is False
    assert config.vision_enabled_for_model("gemma4-coder-q8-256k:latest") is False
    monkeypatch.setenv("JS_VISION", "1")
    assert config.vision_enabled_for_model("openai/auto/glm-5.1") is True
    monkeypatch.setenv("JS_VISION", "0")
    assert config.vision_enabled_for_model("ollama_chat/gemma4:e4b") is False


def test_run_turn_sends_image_once_and_persists_dehydrated_stub(tmp_path, monkeypatch):
    import json

    from js import config as js_config

    monkeypatch.delenv("JS_VISION", raising=False)
    monkeypatch.delenv("JS_IMAGE_RESULT_SHAPE", raising=False)
    image = tmp_path / "pixel.png"
    image.write_bytes(_TINY_PNG)
    b64 = base64.b64encode(_TINY_PNG).decode("ascii")

    context = ToolContext(cwd=tmp_path)
    monkeypatch.setattr(runtime_tools, "STOCK_CONTEXT", context)

    call_messages: list[list[ai.messages.Message]] = []

    def stream_model_stub(**kw):
        msgs = kw["messages"]
        call_messages.append(list(msgs))
        if len(call_messages) == 1:
            return ModelStreamResult(
                text="",
                tool_calls=[ModelToolCall(id="c1", name="read", arguments='{"file_path":"pixel.png"}')],
                reasoning="",
                usage=None,
                finish_reason="tool_calls",
                assistant_message=ai.messages.Message(
                    role="assistant",
                    parts=[ai.types.messages.ToolCallPart(
                        tool_call_id="c1", tool_name="read", tool_args='{"file_path":"pixel.png"}'
                    )],
                ),
            )
        return ModelStreamResult(
            text="I can see the image.",
            tool_calls=[],
            reasoning="",
            usage=None,
            finish_reason="stop",
            assistant_message=ai.messages.Message(
                role="assistant",
                parts=[ai.types.messages.TextPart(text="I can see the image.")],
            ),
        )

    monkeypatch.setattr(model_client, "stream_model_async", after_loading(stream_model_stub, "read"))

    prompts_dir = tmp_path / "prompts"
    prompts_dir.mkdir()
    agent_dir = tmp_path / ".js" / "var" / "sessions" / "test"
    cfg = js_config.Config(
        agent_id="test",
        agent_dir=agent_dir,
        model="vision-test-gemma4",
        provider_id=None,
        provider_base_url=None,
        provider_api_key=None,
        reasoning_effort=None,
        max_output_tokens=64,
        max_bash_output_bytes=65536,
        max_tool_result_bytes=256 * 1024,
        fetch_timeout_s=5,
        debug_log=None,
        trace=False,
        history_file=tmp_path / ".history",
        sessions_dir=agent_dir,
        session_file=agent_dir / "session.jsonl",
        prompts_dir=prompts_dir,
    )

    class _Tel:
        def event(self, *args, **kwargs):
            pass

    messages: list[dict] = [{"role": "user", "content": "what's in pixel.png?"}]
    one_turn(cfg, "system", messages, _Tel())

    # After discovery, image bytes appear only in the follow-up to the read.
    assert len(call_messages) == 2
    # Before the read: discovery history contains no image files.
    assert not any(msg.files for msg in call_messages[0])
    # Second call: has a direct user FilePart after the dehydrated tool-result stub.
    assert any(
        msg.role == "user" and msg.files
        for msg in call_messages[1]
    )
    # Persisted history carries the dehydrated stub, never the base64 — no re-bill on replay.
    persisted = json.dumps(messages, default=str)
    assert b64 not in persisted
    assert any(m.get("role") == "tool" and "VISUAL_FILE" in str(m.get("content", "")) for m in messages)
    # Vision auto-enabled for the gemma model via the name heuristic.
    assert context.vision_enabled is True


def test_parallel_image_reads_keep_tool_results_contiguous(tmp_path, monkeypatch):
    from js import config as js_config

    monkeypatch.delenv("JS_VISION", raising=False)
    monkeypatch.delenv("JS_IMAGE_RESULT_SHAPE", raising=False)
    for name in ("one.png", "two.png"):
        (tmp_path / name).write_bytes(_TINY_PNG)

    context = ToolContext(cwd=tmp_path)
    monkeypatch.setattr(runtime_tools, "STOCK_CONTEXT", context)

    call_messages: list[list[ai.messages.Message]] = []

    def stream_model_stub(**kw):
        call_messages.append(list(kw["messages"]))
        if len(call_messages) == 1:
            images = [("c1", "one.png"), ("c2", "two.png")]
            return ModelStreamResult(
                text="",
                tool_calls=[
                    ModelToolCall(id=cid, name="read", arguments=json.dumps({"file_path": name}))
                    for cid, name in images
                ],
                reasoning="",
                usage=None,
                finish_reason="tool_calls",
                assistant_message=ai.messages.Message(
                    role="assistant",
                    parts=[
                        ai.types.messages.ToolCallPart(
                            tool_call_id=cid,
                            tool_name="read",
                            tool_args=json.dumps({"file_path": name}),
                        )
                        for cid, name in images
                    ],
                ),
            )
        return ModelStreamResult(
            text="two images.",
            tool_calls=[],
            reasoning="",
            usage=None,
            finish_reason="stop",
            assistant_message=ai.messages.Message(
                role="assistant",
                parts=[ai.types.messages.TextPart(text="two images.")],
            ),
        )

    monkeypatch.setattr(model_client, "stream_model_async", after_loading(stream_model_stub, "read"))

    prompts_dir = tmp_path / "prompts"
    prompts_dir.mkdir()
    agent_dir = tmp_path / ".js" / "var" / "sessions" / "test"
    cfg = js_config.Config(
        agent_id="test",
        agent_dir=agent_dir,
        model="vision-test-gemma4",
        provider_id=None,
        provider_base_url=None,
        provider_api_key=None,
        reasoning_effort=None,
        max_output_tokens=64,
        max_bash_output_bytes=65536,
        max_tool_result_bytes=256 * 1024,
        fetch_timeout_s=5,
        debug_log=None,
        trace=False,
        history_file=tmp_path / ".history",
        sessions_dir=agent_dir,
        session_file=agent_dir / "session.jsonl",
        prompts_dir=prompts_dir,
    )

    class _Tel:
        def event(self, *args, **kwargs):
            pass

    messages: list[dict] = [{"role": "user", "content": "what is in these images?"}]
    # after_loading runs the SDK's history check before the follow-up request:
    # a user FilePart between two tool results orphans the later ones.
    one_turn(cfg, "system", messages, _Tel())

    assert len(call_messages) == 2
    followup = call_messages[1]
    assistant_idx = max(i for i, m in enumerate(followup) if m.role == "assistant")
    assert [m.role for m in followup[assistant_idx + 1:]] == ["tool", "tool", "user", "user"]


def test_undo_restores_removed_file_through_symlinked_parent(tmp_path):
    """remove keys its snapshot under the no-follow path; undo must find it even when
    a parent component is a symlink (resolve_path would key under the resolved path)."""
    real = tmp_path / "real"
    real.mkdir()
    (real / "f.txt").write_text("payload", encoding="utf-8")
    (tmp_path / "lnk").symlink_to(real)
    context = ToolContext(cwd=tmp_path)

    remove_result = fs.remove("lnk/f.txt", context=context)
    assert remove_result.startswith("removed")
    assert not (real / "f.txt").exists()

    undo_result = fs.undo("lnk/f.txt", context=context)
    assert undo_result.startswith("restored")
    assert (real / "f.txt").read_text(encoding="utf-8") == "payload"


def test_shell_returns_output_when_grandchild_holds_pipe(tmp_path, monkeypatch):
    # A backgrounded grandchild inherits the pipe and never closes it; the
    # child's own output must still come back instead of being lost to a
    # reader parked waiting for EOF.
    monkeypatch.setattr(capped_process, "READER_GRACE_S", 0.1)
    context = ToolContext(cwd=tmp_path)
    out = shell.shell("sleep 30 & printf done", context=context, timeout=20)
    assert "[exit 0, " in out
    assert "done" in out


def test_whole_file_read_is_capped_but_ranged_read_is_not(tmp_path):
    # max_read_bytes gates the unbounded read only; naming a range is the
    # caller saying "I know this file is big", so it stays addressable.
    target = tmp_path / "big.txt"
    target.write_text("".join(f"line {i}\n" for i in range(20_000)), encoding="utf-8")
    context = ToolContext(cwd=tmp_path, max_read_bytes=1024)

    whole = fs.fs_read("big.txt", context=context)
    assert whole.startswith("ERROR")
    assert "READ_BYTES_MAX" in whole
    assert "start_line" in whole

    ranged = fs.fs_read("big.txt", start_line=5, end_line=7, context=context)
    assert not ranged.startswith("ERROR")
    assert "|line 4" in ranged and "|line 6" in ranged

    # A bogus range must not smuggle the whole file past the cap.
    bogus = fs.fs_read("big.txt", start_line=True, end_line=True, context=context)
    assert bogus.startswith("ERROR")
    assert "READ_BYTES_MAX" in bogus


def test_whole_file_read_under_cap_is_untouched(tmp_path):
    target = tmp_path / "small.txt"
    target.write_text("alpha\nbeta\n", encoding="utf-8")
    context = ToolContext(cwd=tmp_path, max_read_bytes=1024)

    actual = fs.fs_read("small.txt", context=context)
    assert not actual.startswith("ERROR")
    assert "|alpha" in actual


@pytest.mark.parametrize(
    ("block", "payload"),
    [
        ({"type": "text", "text": "x" * 16}, "x" * 16),
        ({"type": "structured", "value": {"data": "x" * 5}}, '{"data":"xxxxx"}'),
        # A resource costs its whole final text, the header line included.
        ({"type": "resource", "resource": {"uri": "file:///x", "text": "x" * 16}},
         "[embedded resource file:///x]\n" + "x" * 16),
    ],
)
def test_tool_result_cap_preserves_boundary_and_spills_oversized_content(block, payload, tmp_path, monkeypatch):
    cap = len(payload)
    result = ToolResult([block])
    context = ToolContext(cwd=tmp_path)

    assert result_caps.cap_result(result, cap, context=context) is result
    capped = result_caps.cap_result(result, cap - 1, context=context)

    assert isinstance(capped, ToolResult)
    assert [item["type"] for item in capped.blocks] == ["text"]
    [spilled] = tmp_path.rglob("result-*.txt")
    assert str(spilled) in capped.dehydrated() and "over TOOL_RESULT_MAX" in capped.dehydrated()
    assert spilled.read_text(encoding="utf-8") == payload
    # A spill that cannot be written leaves the cut, inside the cap.
    monkeypatch.setattr(result_caps, "spill_oversized_result", lambda text, *args, **kwargs: text)
    cut = result_caps.cap_result(result, cap - 1, context=context)
    assert [item["type"] for item in cut.blocks] == ["text"]
    assert "truncated" in cut.dehydrated()
    assert len(cut.dehydrated().encode("utf-8")) <= cap - 1


@pytest.mark.parametrize(
    ("block", "payload"),
    [
        ({"type": "text", "text": "x" * 16}, "x" * 16),
        ({"type": "structured", "value": {"data": "x" * 5}}, '{"data":"xxxxx"}'),
        # A resource costs its whole final text, the header line included.
        ({"type": "resource", "resource": {"uri": "file:///x", "text": "x" * 16}},
         "[embedded resource file:///x]\n" + "x" * 16),
    ],
)
def test_batch_cap_preserves_tool_result_at_boundary_and_spills_when_over(block, payload, tmp_path, monkeypatch):
    result = ToolResult([block])
    size = len(payload)
    context = ToolContext(cwd=tmp_path)

    assert result_caps.cap_batch_results([result], size, context=context) == [result]
    capped = result_caps.cap_batch_results([result], size - 1, context=context)

    assert isinstance(capped[0], ToolResult)
    assert capped[0].blocks[0]["type"] == "text"
    [spilled] = tmp_path.rglob("result-*.txt")
    assert str(spilled) in capped[0].dehydrated()
    assert spilled.read_text(encoding="utf-8") == payload
    monkeypatch.setattr(result_caps, "spill_oversized_result", lambda text, *args, **kwargs: text)
    cut = result_caps.cap_batch_results([result], size - 1, context=context)
    assert "[truncated]" in cut[0].dehydrated()
    assert len(cut[0].dehydrated().encode("utf-8")) <= size - 1


def test_batch_result_cap_clips_the_fat_result_and_spares_the_small_ones(tmp_path):
    # One runaway result in a turn of seven must not cost the other six their
    # content — the aggregate cap takes bytes off the biggest first, and what
    # it takes goes to a file the preview names.
    results = ["x" * 400_000] + ["small"] * 6
    capped = result_caps.cap_batch_results(results, 200_000, context=ToolContext(cwd=tmp_path))

    assert capped[1:] == ["small"] * 6
    assert capped[0].startswith("x" * 1000)
    assert "over its share of PARALLEL_RESULTS_MAX" in capped[0]
    [spilled] = tmp_path.rglob("result-*.txt")
    assert str(spilled) in capped[0]
    assert spilled.read_text() == results[0]
    assert sum(len(r) for r in capped) <= 200_000


def test_batch_result_cap_is_a_noop_under_budget_and_when_disabled():
    results = ["small", "also small"]
    assert result_caps.cap_batch_results(results, 200_000) == results
    assert result_caps.cap_batch_results(["x" * 500_000], 0) == ["x" * 500_000]


def test_patch_exact_long_match_needs_no_prior_read(tmp_path):
    target = tmp_path / "unread_long.txt"
    target.write_text("def compute_total(items):\n    return sum(items)\n", encoding="utf-8")
    context = ToolContext(cwd=tmp_path, file_require_read=True)

    # The guard is on: a short exact match of the same unread file is refused.
    short = patch.patch(file_path="unread_long.txt", old_string="sum", new_string="total", context=context)
    assert short.startswith("ERROR") and "has not been read" in short

    result = patch.patch(
        file_path="unread_long.txt",
        old_string="def compute_total(items):\n    return sum(items)",
        new_string="def compute_total(items):\n    return sum(items) + 1",
        context=context,
    )

    assert result.startswith(f"patched {target}")
    assert target.read_text(encoding="utf-8") == "def compute_total(items):\n    return sum(items) + 1\n"
    assert context.reads.coverage(target).ranges == [(1, 2)]


def test_patch_fuzzy_match_still_requires_prior_read(tmp_path):
    target = tmp_path / "unread_fuzzy.txt"
    target.write_text("print(“hello there, world”)\n", encoding="utf-8")
    context = ToolContext(cwd=tmp_path, file_require_read=True)

    result = patch.patch(
        file_path="unread_fuzzy.txt",
        old_string='print("hello there, world")',
        new_string='print("goodbye there, world")',
        context=context,
    )

    assert result.startswith("ERROR") and "unread_fuzzy.txt" in result
    assert target.read_text(encoding="utf-8") == "print(“hello there, world”)\n"


def test_tool_error_tracker_uses_registered_limit():
    tracker = tool_errors.ToolErrorTracker.from_settings({"TOOL_ERRORS_MAX": 1})
    tracker.record("read", "ERROR: missing")
    assert tracker.steer_due() == [("read", 1)]


def test_remove_uses_the_configured_undo_snapshot_cap(tmp_path):
    from js import turn_settings
    from js.config import InvocationSources, from_env

    cfg = from_env(sources=InvocationSources(extras=("UNDO_SNAPSHOT_BYTES_MAX=4",)))
    context = ToolContext(cwd=tmp_path)
    turn_settings.install(context, cfg)
    small = tmp_path / "small.txt"
    small.write_bytes(b"1234")
    large = tmp_path / "large.txt"
    large.write_bytes(b"too large")

    assert fs.remove("small.txt", context=context) == f"removed {small}"
    assert fs.remove("large.txt", context=context) == (
        f"removed {large} (over UNDO_SNAPSHOT_BYTES_MAX, so undo cannot restore it)")
    assert not small.exists() and not large.exists()

    assert fs.undo("small.txt", context=context).startswith("restored")
    assert small.read_bytes() == b"1234"
    assert fs.undo("large.txt", context=context).startswith("ERROR")
    assert not large.exists()
