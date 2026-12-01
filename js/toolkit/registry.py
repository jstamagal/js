"""Tool registry assembly and per-agent selection."""

from __future__ import annotations

import difflib
import os
import re
import threading
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from functools import cache, lru_cache
from pathlib import Path
from typing import Any

from .. import messages as msgs, output, paths, snippets
from ..skills import SkillCatalog, ToolActivationResult, discover_skills, load_skill
from . import (
    browser,
    bus_tools,
    discovery,
    fetch,
    fs_tools,
    jev,
    lsp,
    notebook,
    plan,
    policy,
    python_kernel,
    shell,
    skill,
    subagents,
    terminal,
    tool_suites,
    toolbox,
    web_search,
    wiki,
)
from .core import CatalogEntry, Tool
from .descriptions import render_tool_name_sections


def _closest_tool_name(name: str, names: Iterable[str]) -> str:
    """The published tool a mistyped ``name`` most likely meant, or ""."""
    candidates = list(names)
    lowered = name.lower()
    suffixed = [c for c in candidates if lowered.endswith(f"_{c.lower()}")]
    if suffixed:
        return max(suffixed, key=len)
    close = difflib.get_close_matches(name, candidates, n=1)
    return close[0] if close else ""


# CLIProxyAPI's Claude OAuth path publishes each tool as
# `mcp__<word>_<word>__<word>_<tool>` and does not always restore the name it
# gets back: js receives `promote_shell`, `promote_shell_placeholder` or
# `mcp__exile_poem__fs_search_placeholder_never_called`.
_CLOAK_PREFIX = re.compile(r"^mcp__.+?__")
_CLOAK_SUFFIX = re.compile(r"_placeholder(?:_never_called)?$")


@dataclass(frozen=True)
class ToolRegistry:
    tools: tuple[Tool, ...]
    aliases: dict[str, str]
    known_names: frozenset[str] | None = None
    unavailable_errors: dict[str, str] = field(default_factory=dict)
    # Tools the chain made loadable through tool_discovery; every other tool
    # in `tools` is eager.
    lazy: frozenset[str] = frozenset()
    # tools.yaml `ban:` argument patterns, by lowercased tool name.
    arg_bans: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    public_aliases: dict[str, str] = field(default_factory=dict)
    # Whether MCP servers reach this surface (`policy.mcp_allowed`).
    mcp: bool = True

    def resolve(self, name: str) -> Tool | None:
        trimmed = str(name).strip()
        if trimmed in self.by_name:
            return self.by_name[trimmed]
        canonical = self.aliases.get(trimmed.lower(), trimmed)
        return self.by_name.get(canonical)

    def repaired_name(self, name: str) -> str:
        """The published tool a proxy-cloaked ``name`` stands for, or "".

        The name loses an `mcp__<server>__` prefix and a `_placeholder` or
        `_placeholder_never_called` suffix; what is left, as it is or without
        its first `<word>_`, has to resolve to exactly one tool on this
        registry."""
        bare = _CLOAK_SUFFIX.sub("", _CLOAK_PREFIX.sub("", str(name).strip()))
        found = {
            tool.name
            for candidate in (bare, bare.partition("_")[2])
            if candidate and (tool := self.resolve(candidate)) is not None
        }
        return found.pop() if len(found) == 1 else ""

    def runnable(self, context: Any) -> tuple[ToolRegistry, dict[str, str]]:
        """This registry without the tools that cannot run for ``context``,
        and the ERROR line a call to each of them gets: `kernel` without its
        packages, a keyed search tool without its API key."""
        left_out: dict[str, str] = {}
        for tool in self.tools:
            if tool.name == "kernel":
                problem = python_kernel.missing_dependencies()
                if problem:
                    left_out[tool.name] = problem
                continue
            setting = web_search.missing_api_key(tool.name, context)
            if setting is not None:
                left_out[tool.name] = f"ERROR: {tool.name} needs {setting}, which is not set, so it is not on this agent's tools."
        if not left_out:
            return self, left_out
        return replace(
            self,
            tools=tuple(tool for tool in self.tools if tool.name not in left_out),
            unavailable_errors={**self.unavailable_errors, **left_out},
        ), left_out

    def unavailable_error(self, name: str) -> str:
        canonical = self.aliases.get(str(name).strip().lower(), str(name).strip())
        if canonical in self.unavailable_errors:
            return self.unavailable_errors[canonical]
        names = self.by_name
        discovery_name = discovery.DISCOVERY_TOOL_NAME
        has_discovery = discovery_name in names
        public_discovery_name = self.public_aliases.get(discovery_name, discovery_name)
        if canonical in (self.known_names or ()):
            error = f"ERROR: {canonical} is not allowed by this agent's tool policy."
            return f'{error} {public_discovery_name} cannot load it here.' if has_discovery else error
        error = f'ERROR: unknown tool {canonical}.'
        closest = _closest_tool_name(canonical, names)
        if closest:
            error += f' Did you mean {closest}?'
        if has_discovery:
            return (f'{error} Use {public_discovery_name} to find an allowed tool and load its exact catalog id before calling it.')
        return "{error} This agent's tools: {join_names}.".format(error=error, join_names=', '.join(names))

    @property
    def by_name(self) -> dict[str, Tool]:
        return {tool.name: tool for tool in self.tools}

    def openai_specs(self) -> list[dict]:
        # Resolve each description's co-present-tool-name blocks against the tools
        # actually on this surface. This is the one model-facing chokepoint every
        # path funnels through (select()'d surfaces and the raw full registry that
        # commit/wiki hand straight to the model), so it is leak-proof: a
        # {{#unless fs_search}} block never reaches the model unresolved.
        present = frozenset(self.by_name)
        specs = []
        for tool in self.tools:
            spec = tool.openai_spec()
            spec["function"]["description"] = _rendered_description(tool.description, present, tool.name)
            specs.append(spec)
        return specs

    def names(self) -> str:
        return "/".join(tool.name for tool in self.tools)

    def select(
        self,
        entries: Iterable[str] | None,
        agent_id: str | None = None,
        config: policy.ToolsConfig | None = None,
        *,
        warn: bool = True,
        tool_aliases: Mapping[str, str] | None = None,
    ) -> ToolRegistry:
        """The agent's surface: the tools its `noun:modifier` chain makes
        eager or lazy, with tools.yaml's tags and argument bans applied.
        `warn` prints the one-line notice for entries that match no tool."""
        config = config if config is not None else policy.load_tools_config()
        chosen = policy.select(self.tools, entries or (), config, agent_id=agent_id, warn=warn)
        selected = tuple(tool for tool in self.tools if tool.name in chosen.eager | chosen.lazy)
        known_names = self.known_names or frozenset(self.by_name)
        return replace(
            _registry_from_tools(selected, known_names=known_names),
            lazy=chosen.lazy,
            mcp=chosen.mcp,
            unavailable_errors=dict(self.unavailable_errors),
            arg_bans=dict(config.bans),
        ).with_public_aliases(tool_aliases or {}, strict=True)

    def within(self, names: frozenset[str]) -> ToolRegistry:
        """This registry holding only the tools named in ``names``."""
        return replace(self, tools=tuple(tool for tool in self.tools if tool.name in names),
                       lazy=self.lazy & names)

    def with_public_aliases(self, profile: Mapping[str, str], *, strict: bool = False) -> ToolRegistry:
        """Add public names to the selected surface, keeping canonical policy keys."""
        if not profile:
            return self
        names = self.by_name
        known = self.known_names or frozenset(names)
        candidates = {
            canonical: public for canonical, public in profile.items()
            if canonical not in self.public_aliases
            and (canonical in names or (strict and canonical not in known))
        }
        reserved = set(names) | set(candidates) | {discovery.DISCOVERY_TOOL_NAME}
        owners = {**self.aliases, **{name.lower(): name for name in reserved}}
        aliases = dict(self.public_aliases)
        for canonical, public in candidates.items():
            owner = owners.get(public.lower())
            if owner is not None and owner != canonical:
                if strict:
                    raise policy.ToolPolicyError(f"tool alias {public!r} for {canonical!r} conflicts with {owner!r}")
                continue
            owners[public.lower()] = canonical
            aliases[canonical] = public
        return replace(self.aliased(aliases), public_aliases=aliases)

    def argument_refusal(self, name: str, args: Any) -> str | None:
        return policy.argument_refusal(name, args, self.arg_bans)

    def aliased(self, profile: dict[str, str] | None) -> ToolRegistry:
        """Return a registry that also resolves model-facing aliases back to
        canonical handlers.

        ``profile`` maps canonical tool name -> model-facing alias (e.g.
        ``{"read": "Read"}``). Only entries whose canonical name is a real
        tool are honoured. The original tool set is untouched; only the alias
        resolution table grows, so ``resolve("Read")`` dispatches to ``read``.
        Empty/falsey ``profile`` returns ``self`` unchanged.
        """
        if not profile:
            return self
        merged = dict(self.aliases)
        names = self.by_name
        for canonical, alias in profile.items():
            key = str(alias).strip().lower()
            existing = merged.get(key)
            if canonical in names and key and existing in (None, canonical):
                merged[key] = canonical
        return replace(self, aliases=merged)

    def lazy_surface(
        self, cwd: Path, mcp_host: object | None = None, disabled_skills: Iterable[str] = (),
        *, skill_catalog: SkillCatalog | None = None,
    ) -> TurnToolSurface:
        """Create a fresh view; the runtime restores session visibility within selection.
        ``skill_catalog`` supplies the discovery policy; otherwise discover with
        ``disabled_skills`` (SKILLS_DISABLED) left out of the catalog."""
        return TurnToolSurface(self, cwd, mcp_host=mcp_host, disabled_skills=disabled_skills,
                               skill_catalog=skill_catalog)


def _search_text(tool: Tool, present: set[str]) -> str:
    """The full description and schema text discovery ranks a native tool on."""
    rendered = render_tool_name_sections(tool.description, present, tool=tool.name)
    schema = tool.openai_spec()["function"]["parameters"]
    return f"{rendered} {discovery.schema_search_text(schema)}"


def _catalog_summary(description: str, present: set[str], tool: str) -> str:
    """Index the opening paragraph, not the first hard-wrapped line.

    Descriptions wrap at 80 columns, so the first line alone often stops before
    the sentence that names what the tool can do. Collapsing the whole first
    paragraph keeps the capability in the catalog entry.
    """
    rendered = render_tool_name_sections(description, present, tool=tool)
    for paragraph in rendered.split("\n\n"):
        collapsed = " ".join(paragraph.split())
        if collapsed:
            return collapsed[:240]
    return ""


class TurnToolSurface:
    """A selected registry split into deterministic eager and loaded subsets."""

    def __init__(
        self, allowed: ToolRegistry, cwd: Path, mcp_host: object | None = None,
        disabled_skills: Iterable[str] = (),
        *, skill_catalog: SkillCatalog | None = None,
    ) -> None:
        self.allowed = allowed
        self.on_change: Callable[[dict], None] | None = None
        self.mcp_host = mcp_host if allowed.mcp else None
        self.aliases = {
            alias: canonical
            for alias, canonical in allowed.aliases.items()
            if alias != discovery.DISCOVERY_TOOL_NAME
        }
        self.public_aliases = allowed.public_aliases
        if self.mcp_host is not None:
            reserved = {tool.name for tool in allowed.tools}
            reserved.update(self.aliases)
            reserved.update(public for canonical, public in self.public_aliases.items()
                            if canonical.lower() != public.lower())
            reserved.add(discovery.DISCOVERY_TOOL_NAME)
            self.mcp_host.reserve_public_names(reserved)
        self._skill_catalog = (
            (skill_catalog if skill_catalog is not None else discover_skills(cwd, disabled=disabled_skills))
            if allowed.resolve("skill") is not None else SkillCatalog()
        )
        self._skills = {
            f"skill:{skill.name}": skill for skill in self._skill_catalog.model_skills
        }
        # The skill tool carries the catalog of the skills the model may load,
        # and is left out when there are none.
        surface_tools = tuple(
            tool for tool in (
                skill.with_catalog(tool, self._skill_catalog.model_skills) if tool.name == "skill" else tool
                for tool in allowed.tools)
            if tool is not None)
        # The catalog's native entries are exactly the chain's lazy set.
        self._lazy: dict[str, Tool] = {
            f"native:{tool.name}": tool for tool in surface_tools if tool.name in allowed.lazy
        }
        self._eager = tuple(tool for tool in surface_tools if tool.name not in allowed.lazy)
        self._loaded: set[str] = set()
        self._mcp_loaded: set[str] = set()
        self._loaded_ids: set[str] = set()
        # Skills a path-scoped offer already named this session.
        self._offered_skills: set[str] = set()
        # `skill` is read-only, so two of its calls can activate tools at once.
        self._activation_lock = threading.Lock()
        self._discovery = discovery.discovery_tool(self)

    @property
    def tools(self) -> tuple[Tool, ...]:
        eager_names = {tool.name for tool in self._eager}
        loaded = tuple(
            tool for tool in self._lazy.values()
            if tool.name in self._loaded and tool.name not in eager_names
        )
        mcp_tools = self.mcp_host.tools(self._mcp_loaded) if self.mcp_host is not None else ()
        include_discovery = bool(self._lazy or self._skills or self.mcp_host is not None)
        return self._eager + loaded + tuple(mcp_tools) + ((self._discovery,) if include_discovery else ())

    def dispatch_registry(self) -> ToolRegistry:
        """Freeze the tools available for one model response's dispatch batch."""
        tools = self.tools
        unavailable = self._unavailable_errors()
        candidates = {tool.name for tool in tools} | set(unavailable)
        return ToolRegistry(
            tools=tools,
            aliases={**self.aliases, **{public.lower(): canonical
                                     for canonical, public in self.public_aliases.items()
                                     if canonical in candidates}},
            known_names=self.allowed.known_names,
            unavailable_errors=unavailable,
            arg_bans=self.allowed.arg_bans,
            public_aliases=self.public_aliases,
        )

    @property
    def by_name(self) -> dict[str, Tool]:
        return {tool.name: tool for tool in self.tools}

    def resolve(self, name: str) -> Tool | None:
        trimmed = str(name).strip()
        if trimmed in self.by_name:
            return self.by_name[trimmed]
        canonical = self.aliases.get(trimmed.lower(), trimmed)
        return self.by_name.get(canonical) or next(
            (tool for tool in self.tools if self.public_name(tool.name).lower() == trimmed.lower()), None,
        )

    def public_name(self, canonical: str) -> str:
        return self.public_aliases.get(canonical, canonical)

    def openai_specs(self) -> list[dict]:
        return _registry_from_tools(self.tools).openai_specs()

    def names(self) -> str:
        return "/".join(tool.name for tool in self.tools)

    def _unavailable_errors(self) -> dict[str, str]:
        errors = dict(self.allowed.unavailable_errors)
        discover = self.public_name(discovery.DISCOVERY_TOOL_NAME)
        for item in self.catalog():
            if item.kind == "skill":
                continue
            canonical = (
                self._lazy[item.id].name if item.id in self._lazy
                else item.id.removeprefix("mcp:") if item.loadable
                else item.name
            )
            if item.loadable:
                errors[canonical] = (
                    f'ERROR: {item.name} is not in the published tool set for this call. Fix: {discover} {{"load":"{item.id}"}} then re-issue on the next model call. Retrying unchanged will fail again.'
                )
            else:
                errors[canonical] = f'ERROR: {item.name} is a catalog status entry, not a loadable tool.'
        if self.mcp_host is not None:
            for name in self.mcp_host.remote_tools:
                if self.mcp_host.load(f"mcp:{name}") is not None:
                    errors[name] = (
                        f'ERROR: {self.public_name(name)} is not in the published tool set for this call. Fix: {discover} {{"load":"mcp:{name}"}} then re-issue on the next model call. Retrying unchanged will fail again.'
                    )
        return errors

    def unavailable_error(self, name: str) -> str:
        return self.dispatch_registry().unavailable_error(name)

    def snapshot(self) -> dict:
        sources = set()
        if self.mcp_host is not None:
            for name in self._mcp_loaded:
                remote = self.mcp_host.remote_tools.get(name)
                if remote is not None:
                    sources.add(remote[0])
        state: dict = {"ids": sorted(self._loaded_ids), "mcp_sources": sorted(sources)}
        if self._offered_skills:
            state["offered_skills"] = sorted(self._offered_skills)
        return state

    def _state_changed(self) -> None:
        if self.on_change is not None:
            self.on_change(self.snapshot())

    async def restore(self, state: dict) -> None:
        """Restore visibility through current policy; never replay skill instructions."""
        offered = state.get("offered_skills", [])
        if isinstance(offered, list):
            self._offered_skills.update(name for name in offered if isinstance(name, str))
        ids = state.get("ids", [])
        if not isinstance(ids, list):
            return
        sources = state.get("mcp_sources", [])
        if self.mcp_host is not None and isinstance(sources, list):
            for source in sources:
                if isinstance(source, str) and self.mcp_host.is_server_source(source):
                    await self.mcp_host.discover(source=source)
        for item_id in ids:
            if not isinstance(item_id, str):
                continue
            if item_id in self._lazy:
                self._loaded.add(self._lazy[item_id].name)
                self._loaded_ids.add(item_id)
            elif item_id in self._skills:
                self._loaded_ids.add(item_id)
            elif item_id.startswith("mcp:") and self.mcp_host is not None:
                loaded = self.mcp_host.load(item_id)
                if loaded is not None:
                    self._mcp_loaded.update(loaded)
                    self._loaded_ids.add(item_id)

    def activate_tools(self, names: Iterable[str]) -> ToolActivationResult:
        """Activate declared native tools without widening selected policy."""
        with self._activation_lock:
            return self._activate_tools(names)

    def _activate_tools(self, names: Iterable[str]) -> ToolActivationResult:
        activated: list[str] = []
        denied: list[str] = []
        missing: list[str] = []
        seen: set[str] = set()
        # A name the operator's policy excluded is denied; a name no registry
        # knows at all is missing. Reporting both as denied tells a skill
        # author to fix permissions when the real problem is a typo.
        known = self.allowed.known_names or frozenset(self.allowed.by_name)
        for requested in names:
            tool = self.allowed.resolve(requested)
            if tool is None:
                bucket = denied if str(requested).strip() in known else missing
                if requested not in bucket:
                    bucket.append(requested)
                continue
            if tool.name not in seen:
                activated.append(tool.name)
                seen.add(tool.name)
                if tool.name in self.allowed.lazy:
                    self._loaded.add(tool.name)
                    self._loaded_ids.add(f"native:{tool.name}")
        self._state_changed()
        return ToolActivationResult(activated=tuple(activated), denied=tuple(denied), missing=tuple(missing))

    def offer_path_skills(self, path: Path, cwd: Path) -> str:
        """A js-reminder offering each unoffered skill whose ``paths`` match ``path``.

        Each skill is offered at most once per session; a skill already loaded
        is marked offered without a reminder. Returns "" when nothing is new.
        """
        relative = os.path.relpath(os.path.abspath(path), os.path.abspath(cwd))
        offers = []
        with self._activation_lock:
            matched = [
                (item_id, skill) for item_id, skill in self._skills.items()
                if skill.paths and skill.name not in self._offered_skills
                and skill.matches_path(relative)
            ]
            if not matched:
                return ""
            for item_id, skill in matched:
                self._offered_skills.add(skill.name)
                if item_id not in self._loaded_ids:
                    offers.append((item_id, skill))
            self._state_changed()
        lines = [
            snippets.render('skill-offer', SKILL=skill.name, PATH=relative, DESCRIPTION=' '.join(skill.description.split()), CATALOG_ID=item_id)
            for item_id, skill in offers
        ]
        return '<js-reminder>{join_lines}</js-reminder>'.format(join_lines=' '.join(lines)) if lines else ""

    def note_skill_loaded(self, name: str) -> None:
        """Record that ``name``'s instructions are in the conversation, so no
        path-scoped offer names it later this session."""
        with self._activation_lock:
            if name in self._offered_skills:
                return
            self._offered_skills.add(name)
            self._state_changed()

    def catalog(self) -> tuple[CatalogEntry, ...]:
        present = set(self.allowed.by_name)
        native = (
            CatalogEntry(
                item_id,
                self.public_name(tool.name),
                _catalog_summary(tool.description, present, tool.name),
                "native",
                tool.source,
                search_text=_search_text(tool, present),
            )
            for item_id, tool in self._lazy.items()
        )
        skills = (
            CatalogEntry(item_id, skill.name, skill.description, "skill", skill.source)
            for item_id, skill in self._skills.items()
        )
        mcp = self._alias_mcp_catalog(self.mcp_host.initial_catalog()) if self.mcp_host is not None else ()
        return tuple(sorted((*native, *skills, *mcp), key=lambda item: item.id))

    def _alias_mcp_catalog(self, entries: Iterable[CatalogEntry]) -> tuple[CatalogEntry, ...]:
        return tuple(
            replace(item, name=self.public_name(item.name)) if item.loadable else item
            for item in entries
        )

    async def discover_async(self, *, query: str = "", kind: str = "", source: str = "", load: str = "", offset: int = 0) -> str:
        folded_kind = str(kind).strip().lower()
        folded_source = str(source).strip().casefold()
        if folded_kind and folded_kind not in {"native", "skill", "mcp"}:
            return 'ERROR: kind must be native, skill, or mcp'
        mcp_source = (
            self.mcp_host is not None
            and bool(folded_source)
            and self.mcp_host.is_server_source(source)
        )
        if self.mcp_host is not None and not load and not folded_kind and not folded_source:
            remote = await self.mcp_host.discover(query=query, rank=False, aliases=self.public_aliases)
            entries = {item.id: item for item in (*self.catalog(), *self._alias_mcp_catalog(remote))}
            return discovery.catalog_result(entries.values(), query, self._loaded_ids, offset)
        if self.mcp_host is not None and not load and (folded_kind == "mcp" or (not folded_kind and mcp_source)):
            entries = await self.mcp_host.discover(
                query=query, rank=False, aliases=self.public_aliases,
                source="" if folded_source == "mcp" else source,
            )
            # The host has already applied source aliases and MCP query scoping.
            return discovery.catalog_result(self._alias_mcp_catalog(entries), query, self._loaded_ids, offset)
        return self.discover(query=query, kind=kind, source=source, load=load, offset=offset)

    def discover(self, *, query: str = "", kind: str = "", source: str = "", load: str = "", offset: int = 0) -> str:
        folded_kind = str(kind).strip().lower()
        folded_source = str(source).strip().casefold()
        if folded_kind and folded_kind not in {"native", "skill", "mcp"}:
            return 'ERROR: kind must be native, skill, or mcp'
        load_id = str(load).strip()
        if load_id:
            return self._load(load_id)
        entries = (
            item for item in self.catalog()
            if (not folded_kind or item.kind == folded_kind)
            and (not folded_source or item.source.casefold() == folded_source)
        )
        return discovery.catalog_result(entries, query, self._loaded_ids, offset)

    def _load(self, item_id: str) -> str:
        if self.mcp_host is not None:
            loaded = self.mcp_host.load(item_id)
            if loaded is not None:
                self._mcp_loaded.update(loaded)
                self._loaded_ids.add(item_id)
                self._state_changed()
                result: dict[str, object] = {"loaded": [self.public_name(name) for name in loaded], "id": item_id}
                instructions = self.mcp_host.server_instructions(loaded)
                if instructions:
                    result["server_instructions"] = instructions
                return discovery.compact_result(result)
        tool = self._lazy.get(item_id)
        if tool is not None:
            self._loaded.add(tool.name)
            self._loaded_ids.add(item_id)
            self._state_changed()
            return discovery.compact_result({
                "loaded": [self.public_name(tool.name)], "id": item_id,
            })
        skill = self._skills.get(item_id)
        if skill is None:
            return f'ERROR: no allowed catalog entry with id {item_id!r}'
        try:
            loaded = load_skill(self._skill_catalog, skill.name, tool_registry=self)
        except (OSError, ValueError):
            return f'ERROR: skill {skill.name!r} instructions could not be read'
        if loaded is None:
            return f'ERROR: skill {skill.name!r} instructions could not be read'
        self._loaded_ids.add(item_id)
        self._state_changed()
        return loaded.render(self.public_name)


def _registry_from_tools(
    tools: tuple[Tool, ...], *, known_names: frozenset[str] | None = None
) -> ToolRegistry:
    aliases: dict[str, str] = {}
    for tool in tools:
        aliases[tool.name.lower()] = tool.name
        for alias in tool.aliases:
            aliases[alias.lower()] = tool.name
    return ToolRegistry(tools=tools, aliases=aliases, known_names=known_names)


def _default_prompts_root() -> Path:
    return paths.defaults_dir() / "agents"


def _agent_directories(prompts_root: Path | Sequence[Path]) -> dict[str, Path]:
    """Each agent id of the roots, ordered least- to most-specific, and the
    directory that defines it: a later root shadows an earlier one.

    ``from_env`` passes stock ``defaults/agents/``, then ``~/.js/etc/agents/``,
    then project ``.js/etc/agents/``."""
    def unreadable(exc: OSError) -> None:
        output.notice(msgs.AGENT_DIR_UNREADABLE, path=exc.filename, error=exc.strerror)

    roots = (prompts_root,) if isinstance(prompts_root, Path) else prompts_root
    return {agent_id: directory for root in roots
            for agent_id, directory in paths.walk_agent_dirs(root, on_error=unreadable)}


# The kinds of agent the task tool does not offer for delegated work: their
# prompts are written for the operator, for --bench or for a pipeline.
NOT_DELEGATED = frozenset({"chat", "benchmark", "stage"})


def described_agents(by_id: dict[str, Path], agents_dir: str = "") -> tuple[tuple[str, str], ...]:
    """(agent id, description) of the agents the task tool offers for
    delegated work, sorted by id (`agent_catalog.about`). With
    ``agents_dir`` (SUBAGENT_AGENTS_DIR, `subagents.bucket`) naming a
    directory that holds agents, every agent under it, by its id within it,
    and "" for one its agent.yaml does not describe. Otherwise every agent
    whose agent.yaml describes it and whose kind is not one of
    `NOT_DELEGATED`."""
    from .. import agent_catalog  # agent_catalog reads this registry

    prefix = f"{agents_dir}:"
    if agents_dir and (bucket := sorted((agent_id.removeprefix(prefix), directory)
                                        for agent_id, directory in by_id.items() if agent_id.startswith(prefix))):
        return tuple((name, agent_catalog.about(directory)[0]) for name, directory in bucket)
    about = ((agent_id, *agent_catalog.about(directory)) for agent_id, directory in by_id.items())
    return tuple(sorted((agent_id, text) for agent_id, text, kind in about if text and kind not in NOT_DELEGATED))


def _agent_tools(prompts_root: Path | Sequence[Path], reserved: set[str],
                 flags: tuple[str, ...] = ("model_override",)) -> tuple[Tool, ...]:
    """Direct agent tools for the agents of ``prompts_root`` (`_agent_directories`)."""
    return _agent_tools_of(_agent_directories(prompts_root), reserved, flags)


def _agent_tools_of(by_id: dict[str, Path], reserved: set[str], flags: tuple[str, ...]) -> tuple[Tool, ...]:
    """Build direct agent tools for ``by_id`` (`_agent_directories`). A nested
    id has a direct tool when replacing its separators with double
    underscores gives a unique provider-safe name. ``flags`` are the task
    tool's: without `model_override` they offer no model or reasoning.
    """
    from .. import agent_catalog  # agent_catalog reads this registry

    names = {agent_id: agent_id.replace(":", "__") for agent_id in by_id}
    uses = Counter(name.lower() for name in names.values())
    reserved = {name.lower() for name in reserved}
    tools = []
    for agent_id, name in sorted(names.items()):
        key = name.lower()
        if ":" in agent_id:
            if key in reserved or uses[key] > 1:
                output.notice(msgs.AGENT_TOOL_COLLISION, agent=agent_id, tool=name)
                continue
            if len(name) > 64:
                output.notice(msgs.AGENT_TOOL_NAME_TOO_LONG, agent=agent_id, tool=name)
                continue
        elif key in reserved:
            output.notice(msgs.AGENT_NAME_IS_TOOL, agent=agent_id, root=by_id[agent_id].parent)
            continue
        about, kind = agent_catalog.about(by_id[agent_id])
        tools.append(replace(subagents.named_agent_tool(agent_id, flags=flags, about=about, kind=kind),
                             name=name, source="agent"))
    return tuple(tools)


@lru_cache(maxsize=1024)
def _rendered_description(description: str, present: frozenset[str], tool: str) -> str:
    """A tool's description as `render_tool_name_sections` resolves it among
    ``present``: the same for every model call on the same surface."""
    return render_tool_name_sections(description, present, tool=tool)


@cache
def _cached_registry(prompt_roots: tuple[Path, ...], flags: tuple[str, ...], agents_dir: str) -> ToolRegistry:
    return build_default_registry(prompt_roots or None, flags=flags, agents_dir=agents_dir)


def registry_for_roots(
    prompt_roots: Sequence[Path] | None,
    flags: tuple[str, ...] = ("model_override",),
    agents_dir: Any = "",
) -> ToolRegistry:
    """Registry for one config's prompt roots, built once per distinct root set.

    Every caller must go through here rather than through a module-level singleton.
    A registry built with no roots falls back to the stock defaults/agents/ dir, which
    holds two agents; the operator's agents live in ~/.js/etc/agents and .js/etc/agents,
    which only reach the registry via cfg.prompt_roots. The singleton in cli.py meant
    every one of those agents was invisible as a tool, and selecting one printed
    "tool selector 'reviewer' matched no tool; ignoring".

    Building is not free — it walks every root and reads every description file — so
    results are cached on the exact inputs that determine them, SUBAGENT_AGENTS_DIR
    (``agents_dir``) among them.
    """
    return _cached_registry(tuple(prompt_roots or ()), tuple(flags), subagents.bucket(agents_dir))


def _swarm_tools() -> tuple[Tool, ...]:
    # The bus tools: on every swarm agent's surface (js.swarm_run), selectable by
    # agent.yaml like any tool otherwise.
    return bus_tools.tools()


def build_default_registry(
    prompts_root: Path | Sequence[Path] | None = None,
    flags: tuple[str, ...] = ("model_override",),
    *,
    suites: Sequence[tuple[str, Sequence[Tool]]] | None = None,
    agents_dir: Any = "",
) -> ToolRegistry:
    """Assemble the supplied suites and agent roots, using the stock surface by
    default. ``agents_dir`` is SUBAGENT_AGENTS_DIR (`described_agents`)."""
    roots = _default_prompts_root() if prompts_root is None else prompts_root
    by_id = _agent_directories(roots)
    if suites is None:
        suites = (
            *((suite.name, suite.tools()) for suite in tool_suites.COMPATIBILITY_SUITES),
            ("fs", fs_tools.tools()),
            ("shell", shell.tools() + fetch.tools()),
            ("search", web_search.tools()),
            ("jev", jev.tools()),
            ("terminal", terminal.tools()),
            ("browser", browser.tools()),
            ("meta", plan.tools() + skill.tools() + subagents.tools(flags, agents=described_agents(by_id, subagents.bucket(agents_dir)))),
            ("wiki", wiki.tools()),
            ("kernel", python_kernel.tools()),
            ("toolbox", toolbox.tools()),
            ("lsp", lsp.tools()),
            ("notebook", notebook.tools()),
            ("swarm", _swarm_tools()),
        )
    base_tools = tuple(replace(tool, source=source) for source, tools in suites for tool in tools)
    reserved = {name for tool in base_tools for name in (tool.name, *tool.aliases)}
    reserved.add(discovery.DISCOVERY_TOOL_NAME)
    all_tools = base_tools + _agent_tools_of(by_id, reserved, flags)
    return _registry_from_tools(all_tools)


def select(entries: Iterable[str] | None, prompts_root: Path | Sequence[Path] | None = None) -> ToolRegistry:
    return build_default_registry(prompts_root=prompts_root).select(entries)


def stock_registry() -> ToolRegistry:
    """Resolve the fallback tool surface after the invocation selects its home."""
    registry = registry_for_roots(paths.agent_roots())
    tools = tuple(tool for tool in registry.tools if tool.name not in tool_suites.COMPATIBILITY_TOOL_NAMES)
    return _registry_from_tools(tools)
