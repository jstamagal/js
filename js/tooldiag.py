"""Totals leave out tool names and JSON wrapping; the specs sent are a little larger."""
from __future__ import annotations

from . import messages as msgs
from .toolkit import policy
from .toolkit.core import compact_json
from .toolkit.descriptions import render_tool_name_sections
from .toolkit.registry import ToolRegistry, build_default_registry


def surface_row(tool, surface: list[str]) -> tuple[int, int, int]:
    raw = len(tool.description.encode("utf-8"))
    rendered = len(render_tool_name_sections(tool.description, surface, tool=tool.name).encode("utf-8"))
    schema = len(compact_json(tool.openai_spec()["function"]["parameters"]).encode("utf-8"))
    return raw, rendered, schema


def render_table(registry: ToolRegistry, surface: list[str]) -> str:
    rows = [(tool.name, *surface_row(tool, surface)) for tool in registry.tools]
    # The model is charged for the rendered description and the schema; the raw
    # markdown is a diagnostic column and never counted in the total.
    rows.sort(key=lambda row: row[2] + row[3], reverse=True)

    lines = [
        f"surface: {', '.join(surface)} ({len(surface)} tools)",
        f"{'tool':<20}{'raw.md':>10}{'rendered':>10}{'schema':>10}{'total':>10}",
    ]
    rows.append(("TOTAL", *(sum(row[at] for row in rows) for at in (1, 2, 3))))
    lines += [f"{name:<20}{raw:>10}{rendered:>10}{schema:>10}{rendered + schema:>10}"
              for name, raw, rendered, schema in rows]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = msgs.ArgumentParser(prog="js.tooldiag", description=msgs.TOOLDIAG_DESCRIPTION.words())
    parser.add_argument("--surface", default=None, help=msgs.OPT_TOOLDIAG_SURFACE.words())
    args = parser.parse_args(argv)
    try:
        entries = policy.parse_text(args.surface or "", "--surface")
        registry = build_default_registry()
        if entries:
            registry = registry.select(entries)
    except policy.ToolPolicyError as exc:
        msgs.warn(msgs.FAILED, error=exc)
        return 2
    # `--surface ,` named nothing; the full table would answer another question.
    if not registry.tools or (args.surface is not None and not entries):
        msgs.warn(msgs.TOOLDIAG_NO_TOOLS)
        return 1
    print(render_table(registry, [tool.name for tool in registry.tools]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
