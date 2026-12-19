"""Tool registry assembly and per-agent selection."""

from __future__ import annotations

import copy
import difflib
import json
import os
import re
import threading
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from functools import cache, lru_cache
from pathlib import Path
from typing import Any

from .. import jail, messages as msgs, model_policy, output, paths, snippets
from ..skills import SkillCatalog, ToolActivationResult, discover_skills, load_skill
from . import (
    browser,
    bus_tools,
    discovery,
    fetch,
    fs_tools,
    generate,
    jev,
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

# `select` takes a `subagents` argument; this names the module beside it.
subagents_module = subagents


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
    # What the chain `select` applied says of the MCP tools (what it bans);
    # None when no chain was applied, which leaves every server's tools to its `load`.
    mcp: policy.McpReach | None = None
    # The tools the model's MODEL_POLICY bans, and that model (`runnable`).
    model_bans: frozenset[str] = frozenset()
    model: str = ""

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

    def runnable(self, context: Any, model: str = "") -> tuple[ToolRegistry, dict[str, str]]:
        """This registry without the tools that cannot run for ``context``,
        and the ERROR line a call to each of them gets: `kernel` without its
        packages, a keyed search tool without its API key, a tool the
        context's MODEL_POLICY bans for ``model``."""
        bans = model_policy.rules(model, getattr(context, "model_policy", None)).bans
        left_out: dict[str, str] = {}
        for tool in self.tools:
            if tool.name.lower() in bans:
                left_out[tool.name] = (f"ERROR: {tool.name} is banned for model {model} by MODEL_POLICY, "
                                       "so it is not on this agent's tools.")
                continue
            if tool.name == "kernel":
                problem = python_kernel.missing_dependencies()
                if problem:
                    left_out[tool.name] = problem
                continue
            setting = web_search.missing_api_key(tool.name, context)
            if setting is not None:
                left_out[tool.name] = f"ERROR: {tool.name} needs {setting}, which is not set, so it is not on this agent's tools."
        if not left_out and not bans:
            return self, left_out
        return replace(
            self,
            tools=tuple(tool for tool in self.tools if tool.name not in left_out),
            unavailable_errors={**self.unavailable_errors, **left_out},
            model_bans=bans,
            model=model,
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
        # `jail` is on when the run is jailed (`-C`); {{JAIL_DIR}} is its DIR.
        present = frozenset(self.by_name)
        jailed = jail.active()
        if jailed is not None:
            present |= {"jail"}
        specs = []
        for tool in self.tools:
            spec = tool.openai_spec()
            description = _rendered_description(tool.description, present, tool.name)
            if jailed is not None:
                description = description.replace("{{JAIL_DIR}}", str(jailed.root))
            spec["function"]["description"] = description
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
        subagents: tuple[str, ...] | None = None,
    ) -> ToolRegistry:
        """The agent's surface: the tools its `noun:modifier` chain makes
        eager or lazy, with tools.yaml's tags and argument bans applied.
        `subagents` (agent.yaml `subagents:`) limits the task tool to the
        agents it names.
        `warn` prints the one-line notice for entries that match no tool.
        A selected pi tool takes pi's own name (`pi_bash` is `bash`) when the
        native tool it stands in for is not selected, unless `tool_aliases`
        names it otherwise or another tool holds that name."""
        config = config if config is not None else policy.load_tools_config()
        chosen = policy.select(self.tools, entries or (), config, agent_id=agent_id, warn=warn)
        # An empty `subagents:` leaves the task tool nothing to start: it is left off.
        selected = tuple(subagents_module.narrowed(tool, subagents) if subagents_module.is_fan_out_handler(tool.handler)
                         else tool for tool in self.tools if tool.name in chosen.eager | chosen.lazy
                         and not (subagents == () and subagents_module.is_fan_out_handler(tool.handler)))
        known_names = self.known_names or frozenset(self.by_name)
        return replace(
            _registry_from_tools(selected, known_names=known_names),
            lazy=chosen.lazy,
            mcp=chosen.mcp,
            unavailable_errors=dict(self.unavailable_errors),
            arg_bans=dict(config.bans),
        ).with_public_aliases(tool_aliases or {}, strict=True).with_public_aliases(
            {m.name: m.public_name for m in tool_suites.PI.members if m.replaces not in chosen.eager | chosen.lazy})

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
        return (policy.argument_refusal(name, args, self.arg_bans)
                or model_policy.command_refusal(name, args, self.model_bans, self.model))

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
        *, skill_catalog: SkillCatalog | None = None, pool: Callable[[], ToolRegistry] | None = None,
    ) -> TurnToolSurface:
        """Create a fresh view; the runtime restores session visibility within selection.
        ``skill_catalog`` supplies the discovery policy; otherwise discover with
        ``disabled_skills`` (SKILLS_DISABLED) left out of the catalog. ``pool``
        gives every tool js has, the ones the operator's `/tools session` may add."""
        return TurnToolSurface(self, cwd, mcp_host=mcp_host, disabled_skills=disabled_skills,
                               skill_catalog=skill_catalog, pool=pool)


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


class _SurfaceReach:
    """A surface's say on the MCP tools, in `policy.McpReach`'s shape: the
    agent's chain, and over it the operator's `/tools session` change (a
    name the operator made lazy is loadable, one he banned is not)."""

    def __init__(self, surface: TurnToolSurface) -> None:
        self._surface = surface

    def admits(self, name: str, server: str = "") -> bool:
        surface = self._surface
        if name in surface.operator_remove:
            return False
        chain = surface.allowed.mcp
        return name in surface.operator_lazy or chain is None or chain.admits(name, server)

    def reaches(self, server: str) -> bool:
        surface = self._surface
        chain = surface.allowed.mcp
        return (chain is None or chain.reaches(server)
                or any(name.startswith(policy.server_heads(server))
                       for name in (*surface.operator_lazy, *surface.operator_add)))

    def mode(self, name: str, server: str, default: str) -> str:
        """`policy.McpReach.mode`, with the operator's change over it."""
        surface = self._surface
        if name in surface.operator_remove:
            return "ban"
        if name in surface.operator_lazy:
            return "lazy"
        if name in surface.operator_add:
            return "eager"
        chain = surface.allowed.mcp
        return default if chain is None else chain.mode(name, server, default)

    def eager_server(self, server: str, default: str) -> bool:
        """`policy.McpReach.eager_server`, with the operator's change over it."""
        surface = self._surface
        chain = surface.allowed.mcp
        return (any(name.startswith(policy.server_heads(server)) for name in surface.operator_add)
                or (default == "eager" if chain is None else chain.eager_server(server, default)))


class TurnToolSurface:
    """A selected registry split into deterministic eager and loaded subsets."""

    def __init__(
        self, allowed: ToolRegistry, cwd: Path, mcp_host: object | None = None,
        disabled_skills: Iterable[str] = (),
        *, skill_catalog: SkillCatalog | None = None, pool: Callable[[], ToolRegistry] | None = None,
    ) -> None:
        self.allowed = allowed
        # The operator's `/tools session` change: names added from anywhere js
        # has a tool (`pool`), names made lazy (off the surface, in the
        # catalog), and names taken off this surface and its catalog.
        self._pool = pool
        self._pool_tools: dict[str, Tool] | None = None
        self.operator_add: tuple[str, ...] = ()
        self.operator_lazy: frozenset[str] = frozenset()
        self.operator_remove: frozenset[str] = frozenset()
        self.on_change: Callable[[dict], None] | None = None
        # The session's MCP host, whatever the agent's list says of it: the
        # operator's `/tools session` reaches every tool it knows. The model
        # reaches it through `mcp_host`, as `_reach` admits.
        self.host = mcp_host
        self._reach = _SurfaceReach(self)
        self.aliases = {
            alias: canonical
            for alias, canonical in allowed.aliases.items()
            if alias != discovery.DISCOVERY_TOOL_NAME
        }
        self.public_aliases = allowed.public_aliases
        if self.host is not None:
            reserved = {tool.name for tool in allowed.tools}
            reserved.update(self.aliases)
            reserved.update(public for canonical, public in self.public_aliases.items()
                            if canonical.lower() != public.lower())
            reserved.add(discovery.DISCOVERY_TOOL_NAME)
            self.host.reserve_public_names(reserved)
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
        # tool_discovery as the catalog stands, and the listing its
        # description was built with (`_discovery_tool`).
        self._discovery: Tool | None = None
        self._discovery_listing: discovery.CatalogListing | None = None
        self._discovery_shape: tuple | None = None
        # The tool list the chat's first model call sent, by name, and the
        # specs it sent: every later call sends the same bytes, so the
        # provider's cached prefix holds (`request_specs`). `on_publish`
        # hears each list as it is first sent, to keep it with the chat.
        self._published: tuple[str, ...] | None = None
        self._published_specs: list[dict] | None = None
        self.on_publish: Callable[[list[dict]], None] | None = None

    @property
    def mcp_host(self) -> Any:
        """The MCP host as the model has it: None when the agent's list bans
        every server (or is empty) and the operator's change makes no tool of
        one loadable. The `mcp_*` controls work only on a server it has, so
        they alone do not keep it."""
        host = self.host
        if host is None or self.allowed.mcp is None:
            return host
        servers = getattr(getattr(host, "config", None), "servers", ())
        if any(self._reach.reaches(server.normalized_name) for server in servers):
            return host
        return None

    @property
    def tools(self) -> tuple[Tool, ...]:
        eager = tuple(tool for tool in self._eager if tool.name not in self.operator_lazy)
        eager_names = {tool.name for tool in eager}
        lazy = self._lazy_tools()
        loaded = tuple(
            tool for tool in lazy.values()
            if tool.name in self._loaded and tool.name not in eager_names
        )
        host = self.mcp_host
        mcp_tools = (host.tools(self._mcp_loaded | host.eager_names(self._reach), self._reach)
                     if host is not None else ())
        include_discovery = bool(lazy or self._skills or host is not None)
        natural = eager + loaded + tuple(mcp_tools) + ((self._discovery_tool(),) if include_discovery else ())
        if not self.operator_add and not self.operator_remove:
            return natural
        kept = [tool for tool in natural if tool.name not in self.operator_remove]
        have = {tool.name for tool in kept}
        for name in self.operator_add:
            tool = None if name in have else self.tool_for(name)
            if tool is not None:
                kept.append(tool)
                have.add(name)
        return tuple(kept)

    def tool_for(self, name: str) -> Tool | None:
        """The tool ``name`` names whether or not it is on this surface: one
        of this agent's, a loadable MCP tool, or any tool in the pool."""
        for tool in self._eager:
            if tool.name == name:
                return tool
        if (tool := self._lazy.get(f"native:{name}")) is not None:
            return tool
        if name == discovery.DISCOVERY_TOOL_NAME:
            return self._discovery_tool()
        if self.host is not None and self.host.load(f"mcp:{name}") is not None:
            found = self.host.tools({name})
            if found:
                return found[0]
        if self._pool is not None and self._pool_tools is None:
            self._pool_tools = self._pool().by_name
        return (self._pool_tools or {}).get(name)

    def set_operator(self, add: Iterable[str] = (), remove: Iterable[str] = (), lazy: Iterable[str] = ()) -> None:
        """Set the operator's change over this agent's surface: ``add`` joins
        it, ``lazy`` leaves it for the catalog, loadable through
        tool_discovery, and ``remove`` leaves it and its catalog. Journaled
        with `snapshot`."""
        self.operator_add = tuple(dict.fromkeys(add))
        self.operator_lazy = frozenset(lazy) - set(self.operator_add)
        self.operator_remove = frozenset(remove) - set(self.operator_add) - self.operator_lazy

    def _lazy_tools(self) -> dict[str, Tool]:
        """The native tools the catalog offers, by id: the chain's lazy set
        and the operator's lazy names, an MCP tool aside (the host offers it)."""
        if not self.operator_lazy:
            return self._lazy
        lazy = dict(self._lazy)
        remote = self.host.remote_tools if self.host is not None else {}
        for name in sorted(self.operator_lazy):
            if f"native:{name}" in lazy or name in remote or name == discovery.DISCOVERY_TOOL_NAME:
                continue
            if (tool := self.tool_for(name)) is not None:
                lazy[f"native:{name}"] = tool
        return lazy

    def unload(self, name: str) -> bool:
        """Take ``name`` off the loaded set, so it is in the catalog again
        rather than on the surface; whether it was loaded."""
        loaded = name in self._loaded or name in self._mcp_loaded
        self._loaded.discard(name)
        self._mcp_loaded.discard(name)
        self._loaded_ids -= {f"native:{name}", f"mcp:{name}"}
        return loaded

    def _operator_removed(self, item_id: str) -> bool:
        kind, _, name = item_id.partition(":")
        return kind in {"native", "mcp"} and name in self.operator_remove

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
            model_bans=self.allowed.model_bans,
            model=self.allowed.model,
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
        """The tool specs the model is sent: the chat's published list once
        its first model call sent one, else the surface as it stands."""
        if self._published_specs is not None:
            return copy.deepcopy(self._published_specs)
        return _registry_from_tools(self.tools).openai_specs()

    def request_specs(self) -> list[dict]:
        """The tool specs one model call sends, the same bytes on every call
        of the chat. The first call publishes the surface as it stands; a
        tool loaded, added or changed after it is callable without joining
        the list, and `definitions_note` tells the model of it. A surface
        without tool_discovery has no other way to reach a tool, so there a
        change of tools publishes the list again."""
        names = tuple(tool.name for tool in self.tools)
        if self._published is None or (
                discovery.DISCOVERY_TOOL_NAME not in self._published and names != self._published):
            self._published = names
            self._published_specs = _registry_from_tools(self.tools).openai_specs()
            if self.on_publish is not None:
                self.on_publish(copy.deepcopy(self._published_specs))
        return copy.deepcopy(self._published_specs)

    @property
    def published(self) -> tuple[str, ...] | None:
        """The names of the chat's published tool list; None before its
        first model call."""
        return self._published

    def adopt_published(self, specs: list[dict]) -> None:
        """Send ``specs``, the tool list an earlier turn or launch of this
        chat sent, from now on: a description, skill or MCP server that
        changed since reaches the model as a definition (`definitions_note`),
        not as a new list."""
        self._published = tuple(spec["function"]["name"] for spec in specs)
        self._published_specs = copy.deepcopy(specs)

    def _published_tools(self) -> tuple[Tool, ...]:
        """The published names' tools as js has them now; a name js no
        longer has a tool for is left out."""
        by_name = self.by_name
        return tuple(tool for name in self._published or ()
                     if (tool := by_name.get(name) or self.tool_for(name)) is not None)

    def _definitions(self) -> dict[str, dict]:
        """Each tool's definition as the model should have it now, by the
        name it calls it: a published tool's rendered among the published
        list, every other callable tool's among all of them."""
        from .. import tool_calls  # tool_calls reads this registry

        published = set(self._published or ())
        callable_now = self.tools
        listed = self._published_tools()
        specs = _registry_from_tools(listed).openai_specs()
        extra = tuple(tool for tool in callable_now if tool.name not in published)
        if extra:
            have = {tool.name for tool in listed}
            together = _registry_from_tools((*listed, *(tool for tool in extra if tool.name not in have)))
            specs += [spec for spec in together.openai_specs() if spec["function"]["name"] not in published]
        specs = tool_calls.aliased_tool_specs(specs, self.public_aliases)
        return {spec["function"]["name"]: {"name": spec["function"]["name"],
                                           "description": spec["function"].get("description", ""),
                                           "parameters": spec["function"].get("parameters", {})}
                for spec in specs}

    def definitions_note(self, messages: Iterable[dict]) -> str:
        """A js-reminder carrying the definition of each tool the model can
        call whose definition it does not have as it is now: one callable
        but not in the published list (loaded, added by the operator, an MCP
        tool that arrived), or one whose definition changed since it was
        sent. "" when the model has every one, and before the chat's first
        model call. What the model has is read from ``messages``, so a
        compaction that summarized a definition away gets it sent again."""
        if self._published is None:
            return ""
        from .. import tool_calls  # tool_calls reads this registry

        told = discovery.told_definitions(messages)
        sent = {spec["function"]["name"]: {"name": spec["function"]["name"],
                                           "description": spec["function"].get("description", ""),
                                           "parameters": spec["function"].get("parameters", {})}
                for spec in tool_calls.aliased_tool_specs(copy.deepcopy(self._published_specs or []),
                                                          self.public_aliases)}
        callable_names = {self.public_name(tool.name) for tool in self.tools}
        new = [definition for name, definition in self._definitions().items()
               if name in callable_names and told.get(name, sent.get(name)) != definition]
        if not new:
            return ""
        unlisted = [definition["name"] for definition in new if definition["name"] not in sent]
        call = (snippets.render("tools-defined-call", DISCOVERY=self.public_name(discovery.DISCOVERY_TOOL_NAME),
                                TOOL=unlisted[0])
                if unlisted and discovery.DISCOVERY_TOOL_NAME in (self._published or ()) else "")
        return snippets.render("tools-defined", CALL=call,
                               DEFINITIONS="\n".join(discovery.definition_block(item) for item in new))

    def names(self) -> str:
        return "/".join(tool.name for tool in self.tools)

    def _unavailable_errors(self) -> dict[str, str]:
        errors = dict(self.allowed.unavailable_errors)
        callable_names = {tool.name for tool in self.tools}
        for name in self._published or ():
            if name not in callable_names and name not in errors:
                errors[name] = f"ERROR: {self.public_name(name)} was taken off this chat's tools; it cannot be called now."
        discover = self.public_name(discovery.DISCOVERY_TOOL_NAME)
        lazy = self._lazy_tools()
        for item in self.catalog():
            if item.kind == "skill":
                continue
            canonical = (
                lazy[item.id].name if item.id in lazy
                else item.id.removeprefix("mcp:") if item.loadable
                else item.name
            )
            if item.loadable:
                errors[canonical] = (
                    f'ERROR: {item.name} is not in the published tool set for this call. Fix: {discover} {{"load":"{item.id}"}} then re-issue on the next model call. Retrying unchanged will fail again.'
                )
            else:
                errors[canonical] = f'ERROR: {item.name} is a catalog status entry, not a loadable tool.'
        host = self.mcp_host
        if host is not None:
            for name in host.remote_tools:
                if name not in self.operator_remove and host.load(f"mcp:{name}", self._reach) is not None:
                    errors[name] = (
                        f'ERROR: {self.public_name(name)} is not in the published tool set for this call. Fix: {discover} {{"load":"mcp:{name}"}} then re-issue on the next model call. Retrying unchanged will fail again.'
                    )
        return errors

    def unavailable_error(self, name: str) -> str:
        return self.dispatch_registry().unavailable_error(name)

    def snapshot(self) -> dict:
        sources = set()
        if self.mcp_host is not None:
            # The servers of the MCP tools loaded and of those the operator
            # added: a resume connects them before it restores either.
            for name in (*self._mcp_loaded, *self.operator_add):
                remote = self.mcp_host.remote_tools.get(name)
                if remote is not None:
                    sources.add(remote[0])
        state: dict = {"ids": sorted(self._loaded_ids), "mcp_sources": sorted(sources)}
        if self._offered_skills:
            state["offered_skills"] = sorted(self._offered_skills)
        if self.operator_add or self.operator_lazy or self.operator_remove:
            state["operator"] = {"add": list(self.operator_add), "lazy": sorted(self.operator_lazy),
                                 "remove": sorted(self.operator_remove)}
        return state

    def _state_changed(self) -> None:
        if self.on_change is not None:
            self.on_change(self.snapshot())

    async def restore(self, state: dict) -> None:
        """Restore visibility through current policy; never replay skill instructions."""
        sources = state.get("mcp_sources", [])
        if self.mcp_host is not None and isinstance(sources, list) and isinstance(state.get("ids", []), list):
            for source in sources:
                if isinstance(source, str) and self.mcp_host.is_server_source(source, self._reach):
                    await self.mcp_host.discover(source=source, reach=self._reach)
        self.restore_known(state)

    def restore_known(self, state: dict) -> None:
        """`restore` without discovering MCP servers again: an MCP tool the
        host does not know yet stays unloaded."""
        operator = state.get("operator")
        if isinstance(operator, dict):
            self.set_operator(*(
                [name for name in operator.get(key, ()) if isinstance(name, str)]
                if isinstance(operator.get(key), list) else [] for key in ("add", "remove", "lazy")))
        offered = state.get("offered_skills", [])
        if isinstance(offered, list):
            self._offered_skills.update(name for name in offered if isinstance(name, str))
        ids = state.get("ids", [])
        if not isinstance(ids, list):
            return
        lazy = self._lazy_tools()
        for item_id in ids:
            if not isinstance(item_id, str):
                continue
            if item_id in lazy:
                self._loaded.add(lazy[item_id].name)
                self._loaded_ids.add(item_id)
            elif item_id in self._skills:
                self._loaded_ids.add(item_id)
            elif item_id.startswith("mcp:") and self.mcp_host is not None:
                loaded = self.mcp_host.load(item_id, self._reach)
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
            for item_id, entry in matched:
                self._offered_skills.add(entry.name)
                if item_id not in self._loaded_ids:
                    offers.append((item_id, entry))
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
            for item_id, tool in self._lazy_tools().items()
        )
        skills = (
            CatalogEntry(item_id, skill.name, skill.description, "skill", skill.source)
            for item_id, skill in self._skills.items()
        )
        host = self.mcp_host
        mcp = self._alias_mcp_catalog(host.initial_catalog(self._reach)) if host is not None else ()
        return tuple(sorted((item for item in (*native, *skills, *mcp) if not self._operator_removed(item.id)),
                            key=lambda item: item.id))

    def catalog_listing(self) -> discovery.CatalogListing | None:
        """The catalog as tool_discovery's description lists it, or None
        when it is too long to list (`discovery.catalog_listing`): its
        entries, and the MCP servers whose tools a search lists."""
        host = self.mcp_host
        servers = (tuple(server.name for server in getattr(getattr(host, "config", None), "servers", ())
                         if self._reach.reaches(server.normalized_name))
                   if host is not None else ())
        return discovery.catalog_listing(self.catalog(), servers)

    def _discovery_tool(self) -> Tool:
        """tool_discovery for the catalog as it stands: built again only
        when its listing changes, so its description is the same on every
        model call while the catalog is (a change reaches the model as a
        new definition, `definitions_note`). The catalog is read again only
        when what shapes it changed: the operator's change and whether an
        MCP host is reached."""
        shape = (self.operator_add, self.operator_lazy, self.operator_remove, self.mcp_host is not None)
        if self._discovery is None or shape != self._discovery_shape:
            listing = self.catalog_listing()
            if self._discovery is None or listing != self._discovery_listing:
                self._discovery = discovery.discovery_tool(self, listing)
                self._discovery_listing = listing
            self._discovery_shape = shape
        return self._discovery

    def _alias_mcp_catalog(self, entries: Iterable[CatalogEntry]) -> tuple[CatalogEntry, ...]:
        return tuple(
            replace(item, name=self.public_name(item.name)) if item.loadable else item
            for item in entries if not self._operator_removed(item.id)
        )

    async def discover_async(self, *, query: str = "", kind: str = "", source: str = "", load: str = "", offset: int = 0) -> str:
        found = await self._discover_async(query=query, kind=kind, source=source, load=load, offset=offset)
        return self._listed_answer(found, query=query, kind=kind, source=source, load=load)

    def _listed_answer(self, found: str, *, query: str, kind: str, source: str, load: str) -> str:
        """``found`` as a listed catalog answers it: a search that found
        nothing, or the index a server-less listing already holds, is one
        line naming the description; a load or a search that found
        something is ``found`` as it is."""
        if str(load).strip() or found.startswith("ERROR"):
            return found
        index = not (str(query).strip() or str(kind).strip() or str(source).strip()) and self.mcp_host is None
        if not index:
            try:
                value = json.loads(found)
            except ValueError:
                return found
            if not (isinstance(value, dict) and value.get("results") == [] and not value.get("total")):
                return found
        self._discovery_tool()
        if self._discovery_listing is None:
            return found
        return discovery.listed_answer(*(("", "", "") if index else (query, kind, source)),
                                       self.public_name(discovery.DISCOVERY_TOOL_NAME))

    async def _discover_async(self, *, query: str = "", kind: str = "", source: str = "", load: str = "", offset: int = 0) -> str:
        folded_kind = str(kind).strip().lower()
        folded_source = str(source).strip().casefold()
        if folded_kind and folded_kind not in {"native", "skill", "mcp"}:
            return 'ERROR: kind must be native, skill, or mcp'
        mcp_source = (
            self.mcp_host is not None
            and bool(folded_source)
            and self.mcp_host.is_server_source(source, self._reach)
        )
        load_id = str(load).strip()
        if load_id.startswith("mcp:"):
            await self._connect_for_load(load_id)
        if self.mcp_host is not None and not load and not folded_kind and not folded_source:
            remote = await self.mcp_host.discover(query=query, rank=False, aliases=self.public_aliases,
                                                  reach=self._reach)
            entries = {item.id: item for item in (*self.catalog(), *self._alias_mcp_catalog(remote))}
            return discovery.catalog_result(entries.values(), query, self._loaded_ids, offset)
        if self.mcp_host is not None and not load and (folded_kind == "mcp" or (not folded_kind and mcp_source)):
            entries = await self.mcp_host.discover(
                query=query, rank=False, aliases=self.public_aliases,
                source="" if folded_source == "mcp" else source, reach=self._reach,
            )
            # The host has already applied source aliases and MCP query scoping.
            return discovery.catalog_result(self._alias_mcp_catalog(entries), query, self._loaded_ids, offset)
        return self.discover(query=query, kind=kind, source=source, load=load, offset=offset)

    async def connect_eager(self, *, say: bool = True) -> tuple[tuple[str, str], ...]:
        """Connect the MCP servers whose tools are eager for this surface,
        so they are on it from the first model call; the ones that are
        down, with their errors, as `MCPHost.connect_eager` says them."""
        host = self.mcp_host
        return await host.connect_eager(self._reach, say=say) if host is not None else ()

    def mcp_loadable(self) -> list[str]:
        """The MCP tools the host knows that the model can load through
        tool_discovery and that are not on the surface, by canonical name."""
        host = self.mcp_host
        if host is None:
            return []
        present = {tool.name for tool in self.tools}
        return [name for name in host.remote_tools
                if name not in present and name not in self.operator_remove
                and host.load(f"mcp:{name}", self._reach) is not None]

    def mcp_server_loads(self) -> tuple[tuple[str, str, str], ...]:
        """`MCPHost.server_loads` for this surface: each MCP server the
        model has, eager or lazy, and its last error."""
        host = self.mcp_host
        return host.server_loads(self._reach) if host is not None else ()

    async def _connect_for_load(self, item_id: str) -> None:
        """Connect the server an MCP tool's id names, when no discovery has
        yet: a server is connected only by one, so a model that loads
        `mcp:ptyd__term_start` first would find no such entry."""
        host = self.mcp_host
        if host is None or host.load(item_id, self._reach) is not None:
            return
        name = item_id.removeprefix("mcp:")
        for server in getattr(getattr(host, "config", None), "servers", ()):
            if name.startswith(policy.server_heads(server.normalized_name)) and self._reach.reaches(server.normalized_name):
                await host.discover(source=server.name, aliases=self.public_aliases, reach=self._reach)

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
        if self._operator_removed(item_id):
            return f'ERROR: no allowed catalog entry with id {item_id!r}'
        if self.mcp_host is not None:
            loaded = self.mcp_host.load(item_id, self._reach)
            if loaded is not None:
                self._mcp_loaded.update(loaded)
                self._loaded_ids.add(item_id)
                self._state_changed()
                result: dict[str, object] = {"loaded": [self.public_name(name) for name in loaded], "id": item_id}
                instructions = self.mcp_host.server_instructions(loaded)
                if instructions:
                    result["server_instructions"] = instructions
                return discovery.compact_result(result)
        tool = self._lazy_tools().get(item_id)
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


def described_agents(by_id: dict[str, Path]) -> tuple[tuple[str, str], ...]:
    """(name, description) of each agent the task tool reaches, the agents
    under `subagents/` (`subagents.NAMESPACE`), by their name within it,
    sorted; "" for one its agent.yaml does not describe
    (`agent_catalog.about`)."""
    from .. import agent_catalog  # agent_catalog reads this registry

    prefix = subagents.NAMESPACE + paths.AGENT_SEP
    return tuple(sorted((agent_id.removeprefix(prefix), agent_catalog.about(directory)[0])
                        for agent_id, directory in by_id.items() if agent_id.startswith(prefix)))


@lru_cache(maxsize=1024)
def _rendered_description(description: str, present: frozenset[str], tool: str) -> str:
    """A tool's description as `render_tool_name_sections` resolves it among
    ``present``: the same for every model call on the same surface."""
    return render_tool_name_sections(description, present, tool=tool)


@cache
def _cached_registry(prompt_roots: tuple[Path, ...], flags: tuple[str, ...]) -> ToolRegistry:
    return build_default_registry(prompt_roots or None, flags=flags)


def reload_descriptions() -> None:
    """Read every tool description file again: the registries built from
    now on carry what the files say now (`/tools edit`)."""
    from .descriptions import reset_cache

    reset_cache()
    _cached_registry.cache_clear()


def registry_for_roots(
    prompt_roots: Sequence[Path] | None,
    flags: tuple[str, ...] = ("model_override",),
) -> ToolRegistry:
    """Registry for one config's prompt roots, built once per distinct root set.

    Every caller must go through here rather than through a module-level singleton:
    the task tool lists the `subagents/` agents of every root, and the home's and a
    project's agents reach the registry only through cfg.prompt_roots.

    Building is not free — it walks every root and reads every description file — so
    results are cached on the exact inputs that determine them.
    """
    return _cached_registry(tuple(prompt_roots or ()), tuple(flags))


def _swarm_tools() -> tuple[Tool, ...]:
    # The bus tools: on every swarm agent's surface (js.swarm_run), selectable by
    # agent.yaml like any tool otherwise.
    return bus_tools.tools()


def build_default_registry(
    prompts_root: Path | Sequence[Path] | None = None,
    flags: tuple[str, ...] = ("model_override",),
    *,
    suites: Sequence[tuple[str, Sequence[Tool]]] | None = None,
) -> ToolRegistry:
    """Assemble the supplied suites, using the stock surface by default; the
    agent roots give the task tool its list (`described_agents`)."""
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
            ("meta", skill.tools() + subagents.tools(flags, agents=described_agents(by_id))),
            ("media", generate.tools()),
            ("wiki", wiki.tools()),
            ("kernel", python_kernel.tools()),
            ("toolbox", toolbox.tools()),
            ("swarm", _swarm_tools()),
            # A subagent's post and ask, on every subagent's surface (`subagents`).
            ("board", bus_tools.board_tools()),
        )
    return _registry_from_tools(tuple(replace(tool, source=source) for source, tools in suites for tool in tools))


def select(entries: Iterable[str] | None, prompts_root: Path | Sequence[Path] | None = None) -> ToolRegistry:
    return build_default_registry(prompts_root=prompts_root).select(entries)


def stock_registry() -> ToolRegistry:
    """Resolve the fallback tool surface after the invocation selects its home."""
    registry = registry_for_roots(paths.agent_roots())
    tools = tuple(tool for tool in registry.tools if tool.name not in tool_suites.COMPATIBILITY_TOOL_NAMES)
    return _registry_from_tools(tools)
