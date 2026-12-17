from __future__ import annotations

import re
from pathlib import Path

import pytest

from js import paths, snippets
from js.toolkit import descriptions, subagents
from js.toolkit.core import Tool
from js.toolkit.registry import (
    ToolRegistry,
    _agent_directories,
    build_default_registry,
    described_agents,
)

CORE_TOOL_NAMES = {
    "read",
    "write",
    "fs_search",
    "remove",
    "patch",
    "undo",
    "shell",
    "fetch",
    "plan",
    "skill",
    "task",
}


def test_description_loader_rejects_missing_and_accepts_empty_files(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "defaults_dir", lambda root=tmp_path: root)
    tmp_path = tmp_path / "tool_descriptions"
    tmp_path.mkdir()
    descriptions.reset_cache()

    with pytest.raises(FileNotFoundError):
        descriptions.load_description("missing")

    (tmp_path / "empty.md").write_text("\n", encoding="utf-8")
    assert descriptions.load_description("empty") == ""

    descriptions.reset_cache()


def test_registered_tools_and_description_files_match():
    descriptions.reset_cache()
    registry = build_default_registry()
    registered = {tool.name for tool in registry.tools}
    files = {path.stem for path in descriptions.description_dir().glob("*.md")}
    from js.mcp.host import MCPHost
    turn_scoped_tools = {"tool_discovery", *(name for name, _ in MCPHost.control_tools())}

    assert CORE_TOOL_NAMES.issubset(registered)
    assert files - turn_scoped_tools == registered
    for tool in registry.tools:
        assert tool.description.strip()
        if tool.name in files:
            # The task tool's file holds the list of agents for delegated work
            # as {{AGENT_LIST}}, filled from the agents' descriptions.
            text = descriptions.load_description(tool.name)
            if tool.name == "task":
                text = snippets.substitute(text, {"AGENT_LIST": subagents._agent_list(
                    described_agents(_agent_directories(paths.defaults_dir() / "agents")))})
            assert text == tool.description


def test_fetch_description_discloses_inline_ceiling_and_request_deadline():
    description = descriptions.load_description("fetch")

    assert "32 MiB inline-read ceiling" in description
    assert "use `save`" in description
    assert "whole unsaved request" in description


def test_browse_description_discloses_settle_window_and_original_decoding():
    description = " ".join(descriptions.load_description("browse").split())

    assert "five-second post-load settle window" in description
    assert "changes scheduled later than that may be absent" in description
    assert "decoded as UTF-8 text" in description
    assert "`fetch(save=...)` when exact bytes matter" in description


def test_file_tool_rename_and_alias_resolution():
    registry = build_default_registry()

    assert {tool.name for tool in registry.tools if tool.name in CORE_TOOL_NAMES} == CORE_TOOL_NAMES
    assert registry.resolve("read").name == "read"
    assert registry.resolve("Read").name == "read"
    assert registry.resolve("write").name == "write"
    assert registry.resolve("Write").name == "write"
    assert registry.resolve("task").name == "task"
    assert registry.resolve("Task").name == "task"
    assert registry.resolve("fs_search").name == "fs_search"
    assert registry.resolve("remove").name == "remove"
    assert registry.resolve("patch").name == "patch"
    assert registry.resolve("undo").name == "undo"
    assert registry.resolve("fs_read") is None
    assert registry.resolve("cat") is None
    assert registry.resolve("grep") is None


def test_core_tool_schemas_match_canonical_surface_names():
    registry = build_default_registry()

    read = registry.resolve("read")
    write = registry.resolve("write")
    search = registry.resolve("fs_search")
    plan = registry.resolve("plan")
    task = registry.resolve("task")

    assert read.required == ("file_path",)
    assert set(read.params) == {"file_path", "start_line", "end_line", "start_byte", "end_byte", "show_line_numbers"}
    assert write.required == ("file_path",)
    assert set(write.params) == {"file_path", "content", "overwrite", "expected_hash", "from_held", "append"}
    assert {
        "before_context", "after_context", "context_lines",
        "case_insensitive", "show_line_numbers", "file_type",
    }.issubset(search.params)
    # rg-style spellings still reach the handler through **rg_flags but are not
    # declared: the schema is what the model reads, and declaring both doubled it.
    assert not {"-A", "-B", "-C", "-i", "-n", "type"} & set(search.params)
    assert plan.required == ("plan_name", "version", "content")
    assert set(plan.params) == {"plan_name", "version", "content", "overwrite"}
    # The schema requires agent_id; a call that leaves it out (poll, wait and
    # kill do not need it) reaches the handler with it blank.
    assert task.required == ("agent_id",)
    assert task.prepare_args({"action": "poll"}) == {"action": "poll", "agent_id": ""}
    assert set(task.params) == {"tasks", "labels", "agent_id", "session_id", "model", "reasoning", "background",
                                "action", "message", "detail",
                                "handle", "timeout"}


def test_tools_reference_fs_search_section_matches_the_published_schema():
    page = (Path(__file__).resolve().parents[1] / "docs" / "tools-reference.md").read_text(encoding="utf-8")
    section = page.split("### `fs_search`", 1)[1].split("\n### ", 1)[0]
    documented = set(re.findall(r"^- `([a-z_]+)`", section, flags=re.MULTILINE))
    search = build_default_registry().resolve("fs_search")

    assert documented == set(search.params)
    modes = set(
        search.openai_spec()["function"]["parameters"]["properties"]["output_mode"]["enum"]
    )
    assert modes
    assert modes.issubset(set(re.findall(r"`([a-z_]+)`", section)))


def test_no_agent_directory_is_a_tool():
    registry = build_default_registry()
    agents = [name for name, _ in paths.walk_agent_dirs(paths.defaults_dir() / "agents")]

    assert agents
    assert not [name for name in agents if registry.resolve(name.replace("/", "__")) or registry.resolve(name)]


def test_wiki_tool_params_have_descriptions():
    registry = build_default_registry()

    for tool in registry.tools:
        if not tool.name.startswith("wiki_"):
            continue
        for name, schema in tool.params.items():
            assert schema.get("description", "").strip(), f"{tool.name}.{name}"


# --- co-present-tool-name conditional blocks -------------------------------- #

R = descriptions.render_tool_name_sections


def test_unless_block_kept_only_when_none_of_its_tools_present():
    text = "base\n{{#unless fs_search}}rg doctrine{{/unless}}\ntail"
    assert R(text, {"shell"}) == "base\nrg doctrine\ntail"
    assert R(text, {"shell", "fs_search"}) == "base\ntail"


def test_if_block_kept_only_when_any_of_its_tools_present():
    text = "x\n{{#if fs_search}}use fs_search{{/if}}\ny"
    assert R(text, {"fs_search"}) == "x\nuse fs_search\ny"
    assert R(text, {"shell"}) == "x\ny"


def test_multiple_names_unless_emits_only_when_none_present():
    text = "{{#unless fs_search read}}doctrine{{/unless}}"
    assert R(text, {"shell"}) == "doctrine"
    assert R(text, {"read"}) == ""
    assert R(text, {"fs_search"}) == ""


def test_multiple_names_if_emits_when_any_present():
    text = "{{#if fs_search read}}search doctrine{{/if}}"
    assert R(text, {"read"}) == "search doctrine"
    assert R(text, set()) == ""


def test_nested_block_is_rejected_and_left_literal(capsys):
    descriptions.reset_warnings()
    text = "{{#unless a}}outer {{#if b}}inner{{/if}}{{/unless}}"
    # Degrade to literal, never resolve a nested block.
    assert R(text, set()) == text
    assert capsys.readouterr().err


def test_malformed_unbalanced_block_degrades_to_literal(capsys):
    descriptions.reset_warnings()
    text = "{{#unless a}}no close tag here"
    assert R(text, set()) == text
    assert capsys.readouterr().err


def test_block_with_no_tool_name_degrades_to_literal(capsys):
    descriptions.reset_warnings()
    text = "{{#if   }}body{{/if}}"  # opener present but names its zero tools
    assert R(text, set()) == text
    assert capsys.readouterr().err


def test_mismatched_open_close_kinds_do_not_pair():
    # An {{#if}} must not close on {{/unless}}; the pair never matches, so the
    # text is emitted literally (and flagged as unbalanced).
    text = "{{#if a}}body{{/unless}}"
    assert R(text, {"a"}) == text


def test_backslash_escape_emits_block_verbatim_minus_one_backslash():
    text = r"\{{#unless fs_search}}doc{{/unless}}"
    assert R(text, {"shell"}) == "{{#unless fs_search}}doc{{/unless}}"


def test_backtick_span_keeps_block_literal():
    text = "`{{#if x}}doc{{/if}}`"
    assert R(text, {"x"}) == "`{{#if x}}doc{{/if}}`"


def test_kept_body_is_not_rescanned_for_directives():
    # Single-pass injection guard: a directive-looking string inside a kept body
    # is spliced in verbatim, not evaluated as another block.
    text = "{{#unless fs_search}}see {{#if evil}}x{{/if}} literally{{/unless}}"
    # The inner opener trips the nested guard -> whole outer block left literal.
    descriptions.reset_warnings()
    assert R(text, {"shell"}) == text


def test_text_without_markers_is_returned_unchanged():
    text = "plain description, no conditionals"
    assert R(text, {"shell"}) == text


def test_registry_renders_conditionals_for_selected_surface():
    registry = ToolRegistry(
        tools=(
            Tool("subject", "{{#if helper}}present{{/if}}{{#unless helper}}absent{{/unless}}", lambda: "", {}),
            Tool("helper", "helper", lambda: "", {}),
        ),
        aliases={"subject": "subject", "helper": "helper"},
    )
    for selectors, expected in [(["subject:eager"], "absent"), (["subject:eager", "helper:eager"], "present")]:
        specs = registry.select(selectors).openai_specs()
        assert next(spec["function"]["description"] for spec in specs
                    if spec["function"]["name"] == "subject") == expected


def test_shell_description_tells_the_model_it_is_jailed_only_under_a_jail(tmp_path, monkeypatch):
    from js import jail

    registry = build_default_registry().select(["shell:eager"])

    def shell_description() -> str:
        return next(spec["function"]["description"] for spec in registry.openai_specs()
                    if spec["function"]["name"] == "shell")

    monkeypatch.setattr(jail, "ACTIVE", None)
    assert "jail" not in shell_description().lower()

    root = tmp_path / "work"
    monkeypatch.setattr(jail, "ACTIVE", jail.Jail(root=root, bwrap="bwrap", private=tmp_path / "private"))
    jailed = shell_description()
    assert "jail" in jailed.lower() and str(root) in jailed
    assert "{{" not in jailed


def test_openai_specs_never_leak_raw_markers_on_any_surface():
    full = build_default_registry()
    surfaces = [
        ["shell"], ["read"], ["fs_search"], ["shell", "read"],
        ["read", "fs_search", "patch", "write", "task"], None,
    ]
    for sel in surfaces:
        registry = full if sel is None else full.select([f"{name}:eager" for name in sel])
        for spec in registry.openai_specs():
            desc = spec["function"]["description"]
            assert "{{#" not in desc and "{{/" not in desc, (sel, spec["function"]["name"])
