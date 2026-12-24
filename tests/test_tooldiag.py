"""tooldiag totals count only the columns the model is charged for."""
from __future__ import annotations

import re

from js.tooldiag import render_table, surface_row
from js.toolkit.core import Tool
from js.toolkit.registry import ToolRegistry, build_default_registry


def _registry(*tools: Tool) -> ToolRegistry:
    return ToolRegistry(tuple(tools), {})


def test_totals_are_the_rendered_description_plus_the_schema():
    tool = Tool("sample", "core\n{{#if shell}}shell-only detail{{/if}}", lambda: "", {})
    registry = _registry(tool)

    raw, rendered, schema = surface_row(tool, ["sample"])
    # The conditional section is absent on this surface, so raw and rendered differ.
    assert rendered != raw

    table = render_table(registry, ["sample"]).splitlines()

    # The tool's own numbers, and the sums over the one tool.
    numbers = [sorted(map(int, re.findall(r"\d+", line))) for line in table]
    assert [row for row in numbers if len(row) > 1] == [sorted([raw, rendered, schema, rendered + schema])] * 2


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


def _tools_named(out: str) -> set[str]:
    """The default registry's tools that have a word of ``out``."""
    return {tool.name for tool in build_default_registry().tools} & set(re.findall(r"[\w-]+", out))


def test_no_surface_flag_still_prints_the_full_table(capsys):
    assert tooldiag.main([]) == 0
    assert _tools_named(capsys.readouterr().out) == {tool.name for tool in build_default_registry().tools}


def test_surface_takes_the_tool_policys_entries(capsys):
    from js import tooldiag

    assert tooldiag.main(["--surface", "*:ban, read fs_search"]) == 0
    assert _tools_named(capsys.readouterr().out) == {"read", "fs_search"}
    assert tooldiag.main(["--surface", "read:weird"]) == 2
