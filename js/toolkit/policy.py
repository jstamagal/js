"""Tool policy: the operator's tool entry chains and `tools.yaml`.

This is js's one grammar for a list of tools: agent.yaml `tools:`, tools.yaml
tags, `models:` profiles, `--tools`, `js init agent -t` and `/tools session`
all read it here. A chain entry is `NAME` or `NAME:modifier`. NAME is a tool
name or a glob over tool names; the modifier is `eager` (in the boot
surface), `lazy` (loadable through tool_discovery) or `ban` (absent for this
agent), and an entry without one is `eager`. `tag:NAME` expands the tag's own
entries in place. Written as one line (`parse_text`), entries are separated
by commas, spaces or both.

Resolution walks the expanded chain twice. First pass: the first entry that
names the tool (its exact name, or an intrinsic tag it carries) decides.
Second pass, only when nothing named it: the first glob that matches decides.
So `"*:ban"` denies by default wherever it sits and a name allows past it,
while two entries of the same kind resolve by position: in
`[tavily_search:ban, tag:read_only]` the ban fires, in the reverse order the
tag claims tavily_search first. A tool no entry matches is not on the
agent's surface.

`~/.js/tools.yaml` holds the shared parts:

    tags:                 # named entry lists, usable as tag:NAME
      code_editor: ["*:ban", read:eager]
    ban:                  # argument patterns refused before dispatch
      shell: ["rm -rf"]

Intrinsic tags are computed from tool properties: `tag:read_only` matches
every tool whose `read_only` is true. An intrinsic tag takes an optional
modifier (`tag:read_only:lazy`); without one it means eager.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any

import yaml

from .. import messages as msgs, output, paths, settings as _settings
from . import tool_suites
from .core import Tool

MODIFIERS = ("eager", "lazy", "ban")
# What an entry without a modifier means, a tag's included.
DEFAULT_MODIFIER = "eager"
_GLOB_CHARS = "*?["

INTRINSIC_TAGS: dict[str, Callable[[Tool], bool]] = {
    "read_only": lambda tool: tool.read_only,
}


class ToolPolicyError(ValueError):
    """A chain entry, tag or tools.yaml that cannot be resolved."""


def tools_config_path() -> Path:
    return paths.find("tools.yaml") or (paths.layers()[-1] / "tools.yaml")


@dataclass(frozen=True)
class ToolsConfig:
    tags: Mapping[str, tuple[Any, ...]] = field(default_factory=dict)
    bans: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    path: Path | None = None

    @property
    def where(self) -> str:
        return str(self.path) if self.path is not None else "tools.yaml"


def load_tools_config(path: Path | None = None) -> ToolsConfig:
    """Read tools.yaml; a missing file is an empty config."""
    path = path or tools_config_path()
    if not path.is_file():
        return ToolsConfig(path=path)
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ToolPolicyError(msgs.POLICY_UNREADABLE.said(path=path, error=' '.join(str(exc).split()))) from exc
    if data is None:
        return ToolsConfig(path=path)
    if not isinstance(data, dict):
        raise ToolPolicyError(msgs.POLICY_NOT_A_MAPPING.said(path=path))
    unknown = sorted(str(key) for key in data if key not in ("tags", "ban"))
    if unknown:
        raise ToolPolicyError(msgs.POLICY_UNKNOWN_KEYS.said(path=path, keys=', '.join(unknown)))

    tags: dict[str, tuple[Any, ...]] = {}
    raw_tags = data.get("tags") or {}
    if not isinstance(raw_tags, dict):
        raise ToolPolicyError(msgs.POLICY_TAGS_NOT_A_MAPPING.said(path=path))
    for name, entries in raw_tags.items():
        if not isinstance(name, str) or not name.strip():
            raise ToolPolicyError(msgs.POLICY_TAG_NAME_EMPTY.said(path=path, name=name))
        if name in INTRINSIC_TAGS:
            raise ToolPolicyError(msgs.POLICY_TAG_INTRINSIC.said(path=path, name=name))
        if not isinstance(entries, list):
            raise ToolPolicyError(msgs.POLICY_TAG_NOT_A_LIST.said(path=path, name=name))
        tags[name] = tuple(entries)

    bans: dict[str, tuple[str, ...]] = {}
    raw_bans = data.get("ban") or {}
    if not isinstance(raw_bans, dict):
        raise ToolPolicyError(msgs.POLICY_BAN_NOT_A_MAPPING.said(path=path))
    for tool_name, patterns in raw_bans.items():
        if not isinstance(patterns, list) or not all(isinstance(p, str) and p for p in patterns):
            raise ToolPolicyError(msgs.POLICY_BAN_NOT_A_LIST.said(path=path, tool=tool_name))
        bans[str(tool_name).strip().lower()] = tuple(patterns)
    return ToolsConfig(tags=tags, bans=bans, path=path)


@dataclass(frozen=True)
class Entry:
    """One parsed `noun[:modifier]` or `tag:NAME[:modifier]` entry."""

    text: str
    noun: str
    modifier: str
    tag: str = ""

    @property
    def is_glob(self) -> bool:
        return any(ch in self.noun for ch in _GLOB_CHARS)


def parse_entry(raw: Any, where: str) -> Entry:
    if not isinstance(raw, str):
        raise ToolPolicyError(msgs.POLICY_ENTRY_NOT_A_STRING.said(where=where, entry=raw))
    text = raw.strip()
    noun, sep, rest = text.partition(":")
    noun, rest = noun.strip().lower(), rest.strip()
    if not noun or (sep and not rest):
        raise ToolPolicyError(msgs.POLICY_ENTRY_SHAPE.said(where=where, entry=text))
    if noun == "tag":
        name, _, modifier = rest.partition(":")
        name, modifier = name.strip(), modifier.strip()
        if not name:
            raise ToolPolicyError(msgs.POLICY_ENTRY_SHAPE.said(where=where, entry=text))
        if modifier and name not in INTRINSIC_TAGS:
            raise ToolPolicyError(msgs.POLICY_TAG_MODIFIER.said(where=where, entry=text))
        if modifier and modifier not in MODIFIERS:
            raise ToolPolicyError(msgs.POLICY_BAD_MODIFIER.said(where=where, entry=text))
        return Entry(text, "tag", modifier or DEFAULT_MODIFIER, tag=name)
    if sep and rest not in MODIFIERS:
        raise ToolPolicyError(msgs.POLICY_BAD_MODIFIER.said(where=where, entry=text))
    return Entry(text, noun, rest or DEFAULT_MODIFIER)


def parse_entries(raw: Any, where: str) -> tuple[str, ...]:
    """Validate an entry list's grammar; return the entries as written."""
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ToolPolicyError(msgs.POLICY_TOOLS_NOT_A_LIST.said(where=where))
    return tuple(parse_entry(item, where).text for item in raw)


def parse_text(text: str, where: str) -> tuple[str, ...]:
    """An entry list written as one line (`*:ban, shell fetch:lazy`): the
    entries are separated by commas, spaces or both. Returns them as written."""
    return parse_entries([item for item in re.split(r"[,\s]+", text) if item], where)


@dataclass(frozen=True)
class Rule:
    """A leaf entry of the expanded chain and the tag entries that led to it."""

    entry: Entry
    via: tuple[str, ...] = ()
    where: str = ""

    @property
    def label(self) -> str:
        return " > ".join((*self.via, self.entry.text))

    def matches(self, tool: Tool) -> bool:
        if self.entry.noun == "tag":
            return INTRINSIC_TAGS[self.entry.tag](tool)
        names = (tool.name.lower(), *(alias.lower() for alias in tool.aliases))
        if self.entry.is_glob:
            return any(fnmatchcase(name, self.entry.noun) for name in names)
        return self.entry.noun in names


def expand(entries: Iterable[Any], config: ToolsConfig, where: str) -> tuple[Rule, ...]:
    """Expand tags in place, keeping each leaf's position in the chain."""
    rules: list[Rule] = []

    def walk(items: Iterable[Any], where: str, via: tuple[str, ...], stack: tuple[str, ...]) -> None:
        for raw in items:
            entry = parse_entry(raw, where)
            if entry.noun != "tag":
                rules.append(Rule(entry, via, where))
                continue
            if entry.tag in INTRINSIC_TAGS:
                rules.append(Rule(entry, via, where))
                continue
            if entry.tag not in config.tags:
                known = ", ".join(sorted((*config.tags, *INTRINSIC_TAGS)))
                raise ToolPolicyError(
                    msgs.POLICY_UNKNOWN_TAG.said(where=where, entry=entry.text, config=config.where, known=known))
            if entry.tag in stack:
                cycle = " > ".join(f"tag:{name}" for name in (*stack, entry.tag))
                raise ToolPolicyError(msgs.POLICY_TAG_CYCLE.said(config=config.where, cycle=cycle))
            walk(config.tags[entry.tag], f"{config.where} tags.{entry.tag}",
                 (*via, entry.text), (*stack, entry.tag))

    walk(entries, where, (), ())
    return tuple(rules)


@dataclass(frozen=True)
class Decision:
    tool: Tool
    modifier: str | None
    rule: Rule | None


def resolve(tools: Sequence[Tool], rules: Sequence[Rule]) -> tuple[Decision, ...]:
    """Names and tags first, then globs, first match within each pass."""
    named = [rule for rule in rules if not rule.entry.is_glob]
    globs = [rule for rule in rules if rule.entry.is_glob]
    decisions = []
    for tool in tools:
        rule = next((rule for rule in (*named, *globs) if rule.matches(tool)), None)
        decisions.append(Decision(tool, rule.entry.modifier if rule else None, rule))
    return tuple(decisions)


def unmatched(tools: Sequence[Tool], rules: Sequence[Rule]) -> tuple[Rule, ...]:
    """The rules whose exact noun names no tool at all; `mcp` names the MCP servers."""
    return tuple(rule for rule in rules if rule.entry.noun not in ("tag", "mcp") and not rule.entry.is_glob
                 and not any(rule.matches(tool) for tool in tools))


def mcp_allowed(rules: Sequence[Rule]) -> bool:
    """Whether the MCP_SERVERS servers reach the agent: an `mcp` entry, else
    the first glob matching `mcp`, decides; nothing naming it allows them.
    An empty chain is an agent with no tools, and gets none."""
    leaves = [rule for rule in rules if rule.entry.noun != "tag"]
    rule = next((rule for rule in leaves if rule.entry.noun == "mcp"), None) or next(
        (rule for rule in leaves if rule.entry.is_glob and fnmatchcase("mcp", rule.entry.noun)), None)
    return rule.entry.modifier != "ban" if rule is not None else bool(rules)


def warn_unmatched(tools: Sequence[Tool], rules: Sequence[Rule], agent_id: str | None = None) -> None:
    """One warning event per exact noun that names no tool at all."""
    for rule in unmatched(tools, rules):
        where = rule.where or (f"agent {agent_id!r}" if agent_id else "the run's tool list")
        output.notice(msgs.TOOL_ENTRY_UNMATCHED, entry=rule.label, where=where)


@dataclass(frozen=True)
class Selection:
    eager: frozenset[str]
    lazy: frozenset[str]
    decisions: tuple[Decision, ...]
    mcp: bool = True


def select(
    tools: Sequence[Tool],
    entries: Iterable[Any],
    config: ToolsConfig,
    *,
    agent_id: str | None = None,
    where: str = "",
    warn: bool = True,
) -> Selection:
    rules = expand(entries, config, where or (f"agent {agent_id!r}" if agent_id else "the run's tool list"))
    if warn:
        warn_unmatched(tools, rules, agent_id)
    decisions = resolve(tools, rules)
    return Selection(
        eager=frozenset(d.tool.name for d in decisions if d.modifier == "eager"),
        lazy=frozenset(d.tool.name for d in decisions if d.modifier == "lazy"),
        decisions=decisions,
        mcp=mcp_allowed(rules),
    )


def _string_values(value: Any) -> Iterable[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _string_values(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _string_values(item)


def argument_refusal(tool_name: str, args: Any, bans: Mapping[str, Sequence[str]]) -> str | None:
    """The one-line ERROR for a call whose arguments hit a ban pattern.

    A pattern with glob characters must match a whole string argument; any
    other pattern matches as a substring. Matching ignores case.
    """
    canonical = tool_name.lower()
    patterns = bans.get(canonical, ())
    if legacy := tool_suites.ARGUMENT_BAN_FALLBACKS.get(canonical):
        patterns = (*patterns, *bans.get(legacy, ()))
    if not patterns:
        return None
    values = [value.casefold() for value in _string_values(args)]
    for pattern in patterns:
        folded = pattern.casefold()
        glob = any(ch in folded for ch in _GLOB_CHARS)
        for value in values:
            if fnmatchcase(value, folded) if glob else folded in value:
                return (
                    f'ERROR: {tool_name} call refused before running: an argument matches ban pattern {pattern!r} in tools.yaml.'
                )
    return None


def render_table(decisions: Sequence[Decision], bans: Mapping[str, Sequence[str]] | None = None) -> list[str]:
    """The resolved chain as rows: tool, modifier, deciding entry."""
    bans = bans or {}
    order = {"eager": 0, "lazy": 1, "ban": 2, None: 3}
    rows = sorted(decisions, key=lambda d: (order[d.modifier], d.tool.name))
    width = max((len(d.tool.name) for d in rows), default=4)
    lines = [msgs.line_for(msgs.TOOL_CHAIN_ROW, tool=msgs.TOOL_CHAIN_TOOL.said(), width=width,
                                      state=msgs.TOOL_CHAIN_STATE.said(),
                                      decided=msgs.TOOL_CHAIN_DECIDED_BY.said())]
    for d in rows:
        state = d.modifier or "-"
        decided = d.rule.label if d.rule is not None else msgs.NONE_VALUE.said()
        lines.append(msgs.line_for(msgs.TOOL_CHAIN_ROW, tool=d.tool.name, width=width, state=state, decided=decided))
    shown = {d.tool.name.lower() for d in rows if d.modifier in ("eager", "lazy")}
    for name, patterns in sorted(bans.items()):
        if name in shown:
            lines.append(msgs.line_for(msgs.TOOL_CHAIN_BAN, tool=name, patterns=", ".join(repr(p) for p in patterns)))
    return lines


def removal_decision(context: Any, *, permanent: bool | None, size: int) -> tuple[bool, str | None]:
    """The removal mode and any refusal under the operator's trash policy."""
    permanent = bool(permanent) or not _settings.knob_attr(context, "remove_trash", "REMOVE_TRASH")
    maximum = int(_settings.knob_attr(context, "trash_bytes_max", "TRASH_BYTES_MAX"))
    if not permanent and size > maximum:
        limit = f"{maximum // (1024 * 1024)} MiB" if maximum % (1024 * 1024) == 0 else f"{maximum} bytes"
        return permanent, (f"ERROR: target is over the {limit} trash limit ({size} bytes); "
                           "confirm with the operator and pass permanent=true to delete directly.")
    return permanent, None


def schema_flags(config: Any) -> tuple[str, ...]:
    """Schema features allowed by this configuration's tool policy."""
    return () if getattr(config, "lock_subagent_model", False) else ("model_override",)


def legacy_entry(raw: Any) -> str:
    """An old bare selector written out with the modifier it means."""
    text = str(raw).strip()
    return text if ":" in text else f"{text}:{DEFAULT_MODIFIER}"
