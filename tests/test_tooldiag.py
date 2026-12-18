"""tooldiag totals count only the columns the model is charged for."""
from __future__ import annotations

from js.tooldiag import render_table, surface_row
from js.toolkit.core import Tool
from js.toolkit.registry import ToolRegistry


def _registry(*tools: Tool) -> ToolRegistry:
    return ToolRegistry(tuple(tools), {})


def test_totals_are_the_rendered_description_plus_the_schema():
    tool = Tool("sample", "core\n{{#if shell}}shell-only detail{{/if}}", lambda: "", {})
    registry = _registry(tool)

    raw, rendered, schema = surface_row(tool, ["sample"])
    # The conditional section is absent on this surface, so raw and rendered differ.
    assert rendered != raw

    table = render_table(registry, ["sample"]).splitlines()

    assert table[2].split() == [
        "sample", str(raw), str(rendered), str(schema), str(rendered + schema),
    ]
    assert table[3].split() == [
        "TOTAL", str(raw), str(rendered), str(schema), str(rendered + schema),
    ]


def test_ranking_ignores_the_raw_markdown_column():
    heavy_raw = Tool("heavy", "core\n{{#if absent}}" + "x" * 1000 + "{{/if}}", lambda: "", {})
    plain = Tool("plain", "y" * 200, lambda: "", {})
    registry = _registry(heavy_raw, plain)

    table = render_table(registry, ["heavy", "plain"]).splitlines()

    assert table[2].split()[0] == "plain"


# --- the command line ---------------------------------

import pytest  # noqa: E402

from js import tooldiag  # noqa: E402


@pytest.mark.parametrize("surface", ["shell:lazy", "read:eager,shell"])
def test_noun_modifier_surfaces_are_taken_as_typed(surface, capsys):
    assert tooldiag.main(["--surface", surface]) == 0
    assert "shell" in capsys.readouterr().out


def test_a_bad_modifier_is_one_error_not_a_traceback(capsys):
    assert tooldiag.main(["--surface", "shell:sideways"]) == 2
    captured = capsys.readouterr()
    assert "Traceback" not in captured.err and captured.out == ""


@pytest.mark.parametrize("surface", [",", " , ", "", " ", "\t"])
def test_a_surface_naming_nothing_is_refused_not_the_full_table(surface, capsys):
    assert tooldiag.main(["--surface", surface]) == 1
    assert capsys.readouterr().out == ""


def test_no_surface_flag_still_prints_the_full_table(capsys):
    assert tooldiag.main([]) == 0
    assert "TOTAL" in capsys.readouterr().out


def test_surface_takes_the_tool_policys_entries(capsys):
    from js import tooldiag

    assert tooldiag.main(["--surface", "*:ban, read fs_search"]) == 0
    assert capsys.readouterr().out.splitlines()[0] == "surface: read, fs_search (2 tools)"
    assert tooldiag.main(["--surface", "read:weird"]) == 2
