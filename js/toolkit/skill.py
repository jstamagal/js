"""The skill tool: loads a model-invocable skill's instructions by name."""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import replace

from ..skills import SkillMetadata, catalog_block, discover_skills, load_skill
from ..text_bytes import byte_size
from .core import Tool, ToolContext
from .descriptions import load_description, load_parameter_description
from .presentation import Presentation, Row, outcome

_CATALOG_BYTES_MAX = 32_768


def skill(name: str, context: ToolContext | None = None, *, user_command: str = "/skill") -> str:
    assert context is not None
    catalog = context.skill_catalog
    if catalog is None:
        catalog = discover_skills(context.cwd, disabled=context.skills_disabled)
    metadata = catalog.get(name)
    if metadata is not None and not metadata.model_invocable:
        return f"ERROR: skill {metadata.name!r} is user-only; the user loads it with {user_command} {metadata.name}"
    try:
        loaded = load_skill(catalog, name, tool_registry=context.tool_registry)
    except (OSError, ValueError):
        return f"ERROR: skill {name!r} instructions could not be read"
    if loaded is not None:
        return loaded.render(getattr(context.tool_registry, "public_name", None))
    available = ", ".join(skill.name for skill in catalog.model_skills) or "none"
    return f"ERROR: no skill named {name!r}; the skills you can load are: {available}"


def with_catalog(tool: Tool, skills: Sequence[SkillMetadata]) -> Tool | None:
    """Advertise available skills within the schema budget, using discovery
    for larger catalogs. Return None when no skill is available."""
    if not skills:
        return None
    names = [skill.name for skill in skills]
    enum_bytes = byte_size(json.dumps(names))
    name = dict(tool.params["name"])
    if enum_bytes <= _CATALOG_BYTES_MAX:
        name["enum"] = names
    catalog = _fitted_catalog(skills, _CATALOG_BYTES_MAX - enum_bytes)
    if catalog:
        listing = catalog
    else:
        listing = 'Search available skills with tool_discovery and kind="skill".'
    description = tool.description.rstrip("\n") + "\n\n" + listing
    return replace(tool, description=description, params={**tool.params, "name": name})


def _clipped(text: str, limit: int) -> str:
    """``text`` cut to ``limit`` characters at a word boundary, marked with an ellipsis."""
    if len(text) <= limit:
        return text
    cut = text[:max(limit - 1, 0)]
    if " " in cut:
        cut = cut[:cut.rindex(" ")]
    return cut.rstrip(" ,;:") + "…"


def _fitted_catalog(skills: Sequence[SkillMetadata], budget: int) -> str:
    """The catalog block within ``budget`` bytes, or "" when even bare names do not fit.

    Every skill stays listed. When the full block is too big, the longest
    descriptions are clipped to one shared length, the largest that fits, so a
    few long descriptions cost their own tails instead of every description.
    """
    catalog = catalog_block(skills)
    if byte_size(catalog) <= budget:
        return catalog
    def clipped(limit: int) -> str:
        return catalog_block([replace(s, description=_clipped(s.description, limit)) for s in skills])
    low, high = 0, max(len(s.description) for s in skills)
    if byte_size(clipped(low)) > budget:
        return ""
    while low < high:
        mid = (low + high + 1) // 2
        if byte_size(clipped(mid)) <= budget:
            low = mid
        else:
            high = mid - 1
    return clipped(low)


def _row(args: dict, text: str | None) -> Row:
    """`skill`'s row: the skill, and whether its instructions loaded."""
    about = str(args.get("name") or "").strip()
    if text is None:
        return about, ""
    return about, outcome(text) if text.startswith("ERROR") else "loaded"


def tools() -> tuple[Tool, ...]:
    return (
        Tool("skill", load_description("skill"), skill, {"name": {"type": "string", "description": load_parameter_description('skill', 'name')}}, required=("name",), read_only=True,
             presentation=Presentation(key=("name",), row=_row, counts="skill")),
    )
