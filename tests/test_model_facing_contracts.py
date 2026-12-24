"""Model-facing schemas agree with callable tools and handler behavior."""

from __future__ import annotations

from js.mcp.host import MCPHost
from js.mcp_config import MCPConfiguration
from js.toolkit.registry import build_default_registry


def _specs(*names: str) -> dict[str, dict]:
    registry = build_default_registry().select([f"{name}:eager" for name in names])
    return {
        spec["function"]["name"]: spec["function"]
        for spec in registry.openai_specs()
    }


def test_fs_search_schema_exposes_filename_mode_and_readable_flag_names():
    params = _specs("fs_search")["fs_search"]["parameters"]

    assert {"files", "content", "files_with_matches", "count"} <= set(params["properties"]["output_mode"]["enum"])
    assert {
        "before_context", "after_context", "context_lines",
        "show_line_numbers", "case_insensitive", "file_type",
    }.issubset(params["properties"])


def test_patch_schema_has_complete_scalar_and_nonempty_batch_forms():
    schema = _specs("patch")["patch"]["parameters"]
    props = schema["properties"]

    # Flat, not oneOf: llama.cpp's schema-to-grammar path emits {} for a bare
    # oneOf with no top-level properties, so a grammar-constrained model cannot
    # call patch at all. patch() rejects mixing the two forms in code.
    assert "oneOf" not in schema
    assert schema["required"] == ["file_path"]
    assert schema["additionalProperties"] is False

    assert {"old_string", "new_string", "replace_all"}.issubset(props)
    assert props["edits"]["minItems"] == 1
    # Required names may be reordered, but duplicates make the schema invalid.
    assert sorted(props["edits"]["items"]["required"]) == ["new_string", "old_string"]
    assert props["edits"]["items"]["additionalProperties"] is False


def test_closed_sets_offer_every_value_the_handlers_take():
    specs = _specs("browse", "terminal_session")
    properties = {name: spec["parameters"]["properties"] for name, spec in specs.items()}

    assert {
        "markdown", "text", "html", "links", "original", "assets", "cookies",
    } <= set(properties["browse"]["dump"]["enum"])
    assert {
        "start", "send", "look", "resize", "stop", "list",
    } <= set(properties["terminal_session"]["action"]["enum"])


def test_mcp_control_catalog_ids_load_callable_tools():
    host = MCPHost(MCPConfiguration(()))
    entries = host.initial_catalog()
    assert {entry.name for entry in entries} == set(dict(host.control_tools()))
    for entry in entries:
        assert entry.loadable is True
        assert entry.description.strip()
        loaded = host.load(entry.id)
        assert loaded == [entry.name]
        tools = host.tools(loaded)
        assert [tool.openai_spec()["function"]["name"] for tool in tools] == [entry.name]
