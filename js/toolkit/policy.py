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
`[serper_search:ban, tag:read_only]` the ban fires, in the reverse order the
tag claims serper_search first. A tool no entry matches is not on the
agent's surface.

`~/.js/tools.yaml` holds the shared parts:

    tags:                 # named entry lists, usable as tag:NAME
      code_editor: ["*:ban", read:eager]
    ban:                  # argument patterns refused before dispatch
      shell: ["rm -rf"]

Intrinsic tags are computed from tool properties: `tag:read_only` matches
every tool whose `read_only` is true. An intrinsic tag takes an optional
modifier (`tag:read_only:lazy`); without one it means eager.

The MCP tools work the other way round (`McpReach`): every tool of every
configured server, and the `mcp_*` resource and prompt controls, is
loadable through tool_discovery for any agent with a tool list, whether or
not the list names MCP; an entry turns them off with `ban`.
`github__create_issue` names one tool of server `github`, `github__*` is a glob over
its tools, `github` names the whole server and `mcp` every server and the
controls. The most specific name decides, the tool's own, then its
server's, then `mcp`; only when none names it does the first matching glob,
so `*:ban` bans them too. Whether a tool the chain lets through is eager
(on the surface from the first model call) or lazy (loaded through
tool_discovery) is its server's `load` in MCP_SERVERS, unless the tool's own
entry, its server's, or a glob over that server's tools alone says `eager`
or `lazy` (`McpReach.mode`); `mcp` and broader globs only ban or let
through. A server called like one of js's own tools (`fetch`) is named
`fetch__*`, as `fetch` is the tool; a glob before that over some of its
tools (`fetch__put_*:ban`) still decides on those. An empty chain is an
agent with no tools, and has none of them.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from itertools import chain
from pathlib import Path
from typing import Any

import yaml

from .. import mcp_config, messages as msgs, output, paths, settings as _settings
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


def load_yaml(text: str, *others: str) -> Any:
    """The YAML in ``text``, or in the first of ``others`` that is any. What
    the C parser refuses goes to the slow Python one, whose errors quote the
    line; the error is that of ``text``."""
    for one in (text, *others):
        with suppress(yaml.YAMLError):
            return yaml.load(one, Loader=yaml.CSafeLoader)
    try:
        return yaml.safe_load(text)
    except yaml.YAMLError:
        if others:
            with suppress(yaml.YAMLError):
                return load_yaml(*others)
        raise


def tools_config_path() -> Path:
    files = [layer / "tools.yaml" for layer in paths.layers()]
    return next((path for path in reversed(files) if path.is_file()), files[-1])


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
        data = load_yaml(path.read_text(encoding="utf-8"))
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

    def matches(self, tool: Tool, also: Iterable[str] = ()) -> bool:
        """Whether this entry names ``tool``: by its tag, or by its name or
        one of its aliases, or one of the names in ``also`` (the name the
        model sees it by, for `/tools session`)."""
        if self.entry.noun == "tag":
            return INTRINSIC_TAGS[self.entry.tag](tool)
        return self.matches_name(tool.name, *tool.aliases, *also)

    def matches_name(self, *names: str) -> bool:
        """Whether this entry's NAME or glob names any of ``names``, ignoring
        case; a tag names none. The one name matcher of the tool grammar."""
        if self.entry.noun == "tag":
            return False
        lowered = [name.lower() for name in names]
        if self.entry.is_glob:
            return any(fnmatchcase(name, self.entry.noun) for name in lowered)
        return self.entry.noun in lowered


def expand(entries: Iterable[Any], config: ToolsConfig, where: str) -> tuple[Rule, ...]:
    """Expand tags in place, keeping each leaf's position in the chain."""
    rules: list[Rule] = []

    def walk(items: Iterable[Any], where: str, via: tuple[str, ...], stack: tuple[str, ...]) -> None:
        for raw in items:
            entry = parse_entry(raw, where)
            if entry.noun != "tag" or entry.tag in INTRINSIC_TAGS:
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
    """The rules whose exact noun names no tool at all, native or MCP (`names_mcp`)."""
    servers = mcp_server_names()
    return tuple(rule for rule in rules if rule.entry.noun != "tag" and not rule.entry.is_glob
                 and not names_mcp(rule.entry.noun, servers)
                 and not any(rule.matches(tool) for tool in tools))


# The noun for every MCP server's tools and the MCP controls.
MCP = "mcp"
# What sets a server's name off from its tool's in an MCP tool's name.
MCP_SEP = "__"
# The longest head of a server's name an MCP tool's name keeps (`js.mcp.host`
# cuts a long one to fit the providers' 64 characters).
_MCP_SERVER_HEAD = 21


def mcp_server_names(settings: Mapping[str, Any] | None = None, *, on: bool = False) -> frozenset[str]:
    """Each MCP_SERVERS server's name as a tool entry writes it and as its
    tools' names start: lowercase, normalized. Read from ``settings``, else
    from the settings in force. ``on`` leaves out those whose `load` is off."""
    try:
        servers = _settings.live_value("MCP_SERVERS", dict(settings) if settings is not None else None)
    except ValueError:
        # A setting that does not load is reported where the run loads its settings.
        return frozenset()
    if not isinstance(servers, Mapping):
        return frozenset()
    return frozenset(name for key, entry in servers.items() if (name := mcp_config.normalize_server_name(str(key)))
                     and not (on and isinstance(entry, Mapping) and entry.get("load") == "off"))


def server_heads(server: str) -> tuple[str, ...]:
    """How the names of ``server``'s tools start."""
    return tuple(dict.fromkeys((server + MCP_SEP, server[:_MCP_SERVER_HEAD] + MCP_SEP)))


def names_mcp(noun: str, servers: Iterable[str]) -> bool:
    """Whether an exact ``noun`` names something of MCP: `mcp`, one of
    ``servers``, a tool of one of them, or an MCP control."""
    servers = tuple(servers)
    return (noun == MCP or noun in servers or noun in mcp_config.CONTROL_TOOLS
            or any(noun.startswith(server_heads(server)) for server in servers))


def names_nothing(rule: Rule, tools: Sequence[Tool], servers: Iterable[str]) -> bool:
    """Whether ``rule``, a name or a glob, names no tool at all: none of
    ``tools``, and nothing of MCP servers ``servers`` or the MCP controls."""
    if any(rule.matches(tool) for tool in tools):
        return False
    if not rule.entry.is_glob:
        return not names_mcp(rule.entry.noun, servers)
    return not (any(_may_match(rule.entry.noun, server_heads(server)) for server in servers)
                or any(fnmatchcase(name, rule.entry.noun) for name in mcp_config.CONTROL_TOOLS))


def _literal_head(pattern: str) -> str:
    """What glob ``pattern`` says before its first wildcard."""
    return re.split(r"[*?\[]", pattern, maxsplit=1)[0]


def _may_match(pattern: str, heads: Sequence[str]) -> bool:
    """Whether glob ``pattern`` can match a tool name starting with one of
    ``heads``: the pattern up to its first wildcard and the head have to
    agree as far as both go."""
    return _confined(pattern, heads) or any(start.startswith(_literal_head(pattern)) for start in heads)


def _confined(pattern: str, heads: Sequence[str]) -> bool:
    """Whether glob ``pattern`` can match only tool names starting with one
    of ``heads``: what comes before its first wildcard starts with one."""
    return _literal_head(pattern).startswith(tuple(heads))


def _covers(pattern: str, heads: Sequence[str]) -> bool:
    """Whether glob ``pattern`` matches every tool name starting with one of
    ``heads``: it ends in `*` and what comes before matches a start of one."""
    if not pattern.endswith("*"):
        return False
    stem = pattern[:-1]
    return any(fnmatchcase(head[:end], stem) for head in heads for end in range(len(head) + 1))


@dataclass(frozen=True)
class McpReach:
    """What a chain says of the MCP tools: each is loadable unless an entry
    bans it, and none is for an empty chain. A tool is asked about by its
    name and its server's normalized name, an MCP control by its name alone.
    ``taken`` holds the native tools' names: an entry that names one of them
    does not name a server called the same, whose name here is `NAME__*`."""

    rules: tuple[Rule, ...] = ()
    taken: frozenset[str] = frozenset()

    def _leaves(self) -> list[Rule]:
        return [rule for rule in self.rules if rule.entry.noun != "tag"]

    def _standing_for(self, server: str) -> list[Rule]:
        """The entry that names ``server``. For one called like a native tool
        that is `NAME__*`, and the globs before it over some of its tools."""
        leaves = self._leaves()
        noun = f"{server}{MCP_SEP}*" if server in self.taken else server
        at = next((i for i, rule in enumerate(leaves) if rule.entry.noun == noun), None)
        if at is None:
            return []
        heads = server_heads(server)
        return [*(rule for rule in leaves[:at] if server in self.taken and rule.entry.is_glob
                  and _may_match(rule.entry.noun, heads) and not _covers(rule.entry.noun, heads)), leaves[at]]

    def rule_for(self, name: str, server: str = "") -> Rule | None:
        """The entry that decides MCP tool ``name``: the first that names it,
        then its server, then `mcp`; else the first glob that matches it."""
        name, server = name.lower(), server.lower()
        leaves = self._leaves()
        return next(chain(
            (r for r in leaves if r.entry.noun == name),
            (r for r in self._standing_for(server) if not r.entry.is_glob or fnmatchcase(name, r.entry.noun)),
            (r for r in leaves if r.entry.noun == MCP),
            (r for r in leaves if r.entry.is_glob and fnmatchcase(name, r.entry.noun))), None)

    def admits(self, name: str, server: str = "") -> bool:
        """Whether MCP tool ``name`` is loadable: no entry bans it."""
        if not self.rules:
            return False
        rule = self.rule_for(name, server)
        return rule is None or rule.entry.modifier != "ban"

    def reaches(self, server: str) -> bool:
        """Whether any tool of ``server`` can be loadable, which is whether
        js connects to it for this agent. A tool of it named eager or lazy
        keeps it; else the server's own entry, failing that `mcp`'s,
        decides; else a glob that may match one of its tools keeps it; else
        a ban glob over all of its tools takes it."""
        if not self.rules:
            return False
        server = server.lower()
        heads = server_heads(server)
        allowing = [rule for rule in self._leaves() if rule.entry.modifier != "ban"]
        if any(not r.entry.is_glob and r.entry.noun.startswith(heads) for r in allowing):
            return True
        group = self._standing_for(server) or [r for r in self._leaves() if r.entry.noun == MCP][:1]
        if group:
            return any(rule.entry.modifier != "ban" for rule in group)
        if any(r.entry.is_glob and _may_match(r.entry.noun, heads) for r in allowing):
            return True
        return not any(r.entry.is_glob and r.entry.modifier == "ban" and _covers(r.entry.noun, heads)
                       for r in self._leaves())

    def _sets_mode(self, rule: Rule, server: str) -> bool:
        """Whether ``rule``, eager or lazy, says how ``server``'s tools load:
        it names the tool or the server, or is a glob over that server's
        tools alone. `mcp` and a broader glob only let a tool through."""
        if rule.entry.is_glob:
            return _confined(rule.entry.noun, server_heads(server))
        return rule.entry.noun != MCP

    def mode(self, name: str, server: str, default: str) -> str:
        """`eager`, `lazy` or `ban`: how MCP tool ``name`` of ``server``
        reaches the agent. ``default`` is the server's `load`, which holds
        unless the deciding entry bans the tool or `_sets_mode`."""
        if not self.rules:
            return "ban"
        rule = self.rule_for(name, server)
        if rule is None:
            return default
        if rule.entry.modifier == "ban":
            return "ban"
        return rule.entry.modifier if self._sets_mode(rule, server.lower()) else default

    def eager_server(self, server: str, default: str) -> bool:
        """Whether a tool of ``server``, whose `load` is ``default``, can be
        eager for the agent, which is whether js connects to it as the run
        starts: an entry makes one of its tools or the server eager, or
        the server's own entry leaves its `load` as it is."""
        if not self.reaches(server):
            return False
        server = server.lower()
        heads = server_heads(server)
        group = self._standing_for(server)
        if any(r.entry.modifier == "eager" and self._sets_mode(r, server)
               for r in self._leaves() if r in group or r.entry.noun.startswith(heads)):
            return True
        return default == "eager" and (not group or any(
            r.entry.modifier != "ban" and not self._sets_mode(r, server) for r in group))


def warn_of_servers(reach: McpReach) -> None:
    """One warning per entry that is a native tool's while an MCP server has
    the same name and is banned where the entry is not, or the other way
    round. An entry that names the server or a tool of it settles that."""
    from .. import cli_options

    rules = [rule for rule in reach.rules if rule.entry.noun in reach.taken]
    if not rules or cli_options.current().skips_mcp:
        return
    servers = mcp_server_names(on=True)
    for rule in rules:
        noun = rule.entry.noun
        if (noun in servers and reach.reaches(noun) == (rule.entry.modifier == "ban")
                and not any(r.entry.noun.startswith(server_heads(noun)) for r in reach.rules)):
            output.notice(msgs.TOOL_ENTRY_NOT_THE_SERVER, entry=rule.label, tool=noun, where=rule.where,
                          server=f"{noun}{MCP_SEP}*:{rule.entry.modifier}")


def warn_unmatched(tools: Sequence[Tool], rules: Sequence[Rule]) -> None:
    """One warning event per exact noun that names no tool at all."""
    for rule in unmatched(tools, rules):
        output.notice(msgs.TOOL_ENTRY_UNMATCHED, entry=rule.label, where=rule.where)


@dataclass(frozen=True)
class Selection:
    eager: frozenset[str]
    lazy: frozenset[str]
    decisions: tuple[Decision, ...]
    mcp: McpReach = McpReach()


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
        warn_unmatched(tools, rules)
    decisions = resolve(tools, rules)
    return Selection(
        eager=frozenset(d.tool.name for d in decisions if d.modifier == "eager"),
        lazy=frozenset(d.tool.name for d in decisions if d.modifier == "lazy"),
        decisions=decisions,
        mcp=McpReach(rules, frozenset(tool.name.lower() for tool in tools)),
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


def schema_flags(config: Any) -> tuple[str, ...]:
    """Schema features allowed by this configuration's tool policy."""
    return () if getattr(config, "lock_subagent_model", False) else ("model_override",)
