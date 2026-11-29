"""The agent catalog: every agent across the layers, what it is for, and
whether it works.

An entry is one agent name with the directory a run of it loads (the nearest
layer's, as `paths.agent_dirs` picks it), what its agent.yaml declares about it
(`description:`, one line on what it is for, and `kind:`, one of
`agent_files.AGENT_KINDS`), and its problems: each one a reason the agent does
not run as written, with the code that names the check.

    empty       the directory holds nothing
    no-prompt   no *prompt.md file holds text
    link        the agent, or a file in it, is a symlink to nothing
    unreadable  the directory cannot be listed
    load        the prompt files or agent.yaml do not load
    kind        `kind: benchmark` with no benchmark to run
    model       the pinned `model:` is not one `js --list-models` lists
    tool        a `tools:` entry selects no tool, or names an unknown tag
    tool-kind   a `tools:` entry runs an agent declared as another kind than subagent

An agent with no `kind:` and benchmark files is a benchmark by its files
(`kind_declared` false). The model check reads the cached model lists and the
saved logins, never the network; a pinned model of a provider with no cached
list is a note, not a problem. A top-level symlink into a network mount is not
read through: its entry carries a note and no checks.

`entries()` builds the catalog, `about()` reads one directory's description and
kind cheaply (the tool registry's named-agent tools use it), and `matches()`
is the `--list-agents FILTER` grammar: `matches(entry, parse_filter(
"subagent,healthy"))` keeps the agents written to be delegated to that work.
"""

from __future__ import annotations

import os
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from pathlib import Path

from . import agent_files, logins, messages as msgs, paths, persona
from .routing import resolve_model_route
from .toolkit import policy
from .toolkit.registry import registry_for_roots

STOCK, HOME, PROJECT = "stock", "home", "project"
# `--list-agents` filter words besides the kinds: the health words, and the
# word for an agent whose kind is neither declared nor shown by its files.
HEALTHY, UNHEALTHY, NO_KIND = "healthy", "unhealthy", "none"


@dataclass(frozen=True)
class Problem:
    code: str
    detail: str


@dataclass(frozen=True)
class Entry:
    name: str
    directory: Path
    layer: str                       # stock, home or project
    shadows: tuple[Path, ...] = ()   # the lower layers' directories of the same name
    description: str = ""
    kind: str = ""                   # declared, else "benchmark" when it has benchmarks, else ""
    kind_declared: bool = False
    model: str = ""
    tools: tuple[str, ...] = ()
    benchmarks: int = 0
    problems: tuple[Problem, ...] = ()
    notes: tuple[str, ...] = ()

    @property
    def namespace(self) -> str:
        """The name's namespace: `benchmarks` for `benchmarks:web-art`, "" at the top."""
        return self.name.rpartition(":")[0]

    @property
    def healthy(self) -> bool:
        return not self.problems

    def as_json(self) -> dict:
        return {
            "name": self.name, "namespace": self.namespace, "layer": self.layer,
            "path": str(self.directory), "shadows": [str(path) for path in self.shadows],
            "description": self.description, "kind": self.kind, "kind_declared": self.kind_declared,
            "model": self.model, "tools": list(self.tools), "benchmarks": self.benchmarks,
            "healthy": self.healthy,
            "problems": [{"code": problem.code, "detail": problem.detail} for problem in self.problems],
            "notes": list(self.notes),
        }


# about(directory) by (agent.yaml path, its mtime): the task tool's list and
# each agent tool read it once per change.
_ABOUT: dict[tuple[Path, int], tuple[str, str]] = {}


def about(directory: Path) -> tuple[str, str]:
    """The description and kind ``directory``'s agent.yaml declares, ("", "")
    when it declares none or does not load. A top-level symlink into a
    network mount is not read. The one reader of the two keys outside an
    agent's load."""
    manifest = directory / agent_files.AGENT_MANIFEST
    try:
        if directory.is_symlink() and paths.links_into_network_mount(directory):
            return "", ""
        key = (manifest, manifest.stat().st_mtime_ns)
    except OSError:
        return "", ""
    if key not in _ABOUT:
        try:
            data = persona._load_yaml_manifest(manifest)
            _ABOUT[key] = (persona.coerce_description(manifest, data.get("description")),
                           persona.coerce_kind(manifest, data.get("kind")))
        except (OSError, ValueError):
            _ABOUT[key] = ("", "")
    return _ABOUT[key]


def layer_of(root: Path) -> str:
    if root == paths.defaults_dir() / "agents":
        return STOCK
    if root == paths.global_agents_dir():
        return HOME
    return PROJECT


def _found(roots: Sequence[Path]) -> dict[str, list[tuple[Path, Path]]]:
    """Each agent name with the (root, directory) of every layer that has it,
    lowest first."""
    found: dict[str, list[tuple[Path, Path]]] = {}
    for root in roots:
        for name, directory in paths.walk_agent_dirs(root):
            found.setdefault(name, []).append((root, directory))
    return found


class _Models:
    """What `js --list-models` would list, from the saved logins and the
    cached model lists, for the provider the run is configured with."""

    def __init__(self, provider: str | None) -> None:
        self.provider = provider
        self.cache = logins.load_model_cache()

    def check(self, model: str) -> tuple[Problem | None, str | None]:
        try:
            route = resolve_model_route(model, configured_provider_id=self.provider, explicit_model=True,
                                        prefix_overrides_provider=True)
        except ValueError as exc:
            return Problem("model", msgs.CATALOG_MODEL_UNROUTED.format(model=model, error=exc)), None
        if not route.provider_id:
            return Problem("model", msgs.CATALOG_MODEL_NO_PROVIDER.format(model=model)), None
        listed = self.cache.get(route.provider_id)
        if listed is None:
            return None, msgs.CATALOG_MODEL_UNCHECKED.format(model=model, provider=route.provider_id)
        if route.model not in listed:
            return Problem("model", msgs.CATALOG_MODEL_UNLISTED.format(
                model=model, provider=route.provider_id, model_id=route.model)), None
        return None, None


@dataclass
class _Draft:
    """An entry while it is being checked."""
    name: str
    directory: Path
    layer: str
    shadows: tuple[Path, ...]
    # What a run of it loads: its directory, or for a name no layer has,
    # every directory searched.
    sources: tuple[Path, ...] = ()
    description: str = ""
    kind: str = ""
    kind_declared: bool = False
    model: str = ""
    tools: tuple[str, ...] = ()
    benchmarks: int = 0
    rules: tuple = ()
    problems: list[Problem] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def entry(self) -> Entry:
        return Entry(self.name, self.directory, self.layer, self.shadows, self.description, self.kind,
                     self.kind_declared, self.model, self.tools, self.benchmarks, tuple(self.problems),
                     tuple(self.notes))


def _link_target(path: Path) -> str:
    try:
        return os.readlink(path)
    except OSError:
        return "?"


def _has_text(path: Path) -> bool:
    """Whether a prompt file holds more than whitespace; one that cannot be
    read counts as text, and loading it reports why."""
    try:
        return bool(path.read_text(encoding="utf-8-sig").strip())
    except (OSError, ValueError):
        return True


def _check_files(draft: _Draft) -> bool:
    """The directory's own problems; False when it cannot be read further."""
    directory = draft.directory
    if directory.is_symlink() and not directory.exists():
        draft.problems.append(Problem("link", msgs.CATALOG_LINK_MISSING.format(
            name=directory.name, target=_link_target(directory))))
        return False
    try:
        files = sorted(directory.iterdir())
    except OSError as exc:
        draft.problems.append(Problem("unreadable", msgs.CATALOG_UNREADABLE.format(error=exc.strerror or exc)))
        return False
    if not files:
        draft.problems.append(Problem("empty", msgs.CATALOG_EMPTY))
        return False
    for path in files:
        if path.is_symlink() and not path.exists():
            draft.problems.append(Problem("link", msgs.CATALOG_LINK_MISSING.format(
                name=path.name, target=_link_target(path))))
    markdown = [path for path in files if path.suffix == ".md" and path.is_file()]
    prompts = [path for path in markdown if agent_files.system_kind(path) == agent_files.PROMPT_KIND]
    if prompts and not any(_has_text(path) for path in prompts):
        draft.problems.append(Problem("no-prompt", msgs.CATALOG_PROMPT_EMPTY.format(
            files=", ".join(path.name for path in prompts))))
    elif not prompts:
        unread = [path.name for path in markdown if agent_files.system_kind(path) is None
                  and not agent_files.is_message_file(path) and not agent_files.is_benchmark_file(path)]
        draft.problems.append(Problem("no-prompt", msgs.CATALOG_NO_PROMPT_UNREAD.format(files=", ".join(unread))
                                      if unread else msgs.CATALOG_NO_PROMPT))
    return True


def _check_load(draft: _Draft, models: _Models, tools, tools_config) -> None:
    """What loading the agent as a run does: its prompt files and agent.yaml,
    its benchmarks, its pinned model and its tool entries."""
    sources = draft.sources or (draft.directory,)
    try:
        spec = persona.load_prompt_spec(sources, agent_id=draft.name)
        draft.benchmarks = len(persona.load_benchmarks(sources))
    except (OSError, ValueError) as exc:
        draft.problems.append(Problem("load", str(exc)))
        draft.description, draft.kind = about(draft.directory)
        draft.kind_declared = bool(draft.kind)
        return
    draft.description, draft.model, draft.tools = spec.description, spec.model, spec.tool_selectors
    draft.kind, draft.kind_declared = spec.kind, bool(spec.kind)
    if not spec.kind and draft.benchmarks:
        draft.kind = "benchmark"
    if spec.kind == "benchmark" and not draft.benchmarks:
        draft.problems.append(Problem("kind", msgs.CATALOG_KIND_WITHOUT_BENCHMARKS))
    if spec.model:
        problem, note = models.check(spec.model)
        draft.problems.extend([problem] if problem else [])
        draft.notes.extend([note] if note else [])
    where = str(draft.directory / agent_files.AGENT_MANIFEST)
    try:
        draft.rules = policy.expand(spec.tool_selectors, tools_config, where)
        for profile in spec.models:
            policy.expand(profile.tools or (), tools_config, f"{where} models")
    except ValueError as exc:
        draft.problems.append(Problem("tool", str(exc)))
        return
    for rule in policy.unmatched(tools, draft.rules) if tools is not None else ():
        draft.problems.append(Problem("tool", msgs.CATALOG_TOOL_UNMATCHED.format(entry=rule.label)))


def _check_tool_kinds(drafts: dict[str, _Draft], tools) -> None:
    """A tool entry that selects an agent tool whose agent declares another
    kind than subagent: that agent was not written to be delegated to."""
    by_tool = {name.replace(":", "__").lower(): draft for name, draft in drafts.items()}
    agent_tools = [tool for tool in tools if tool.source == "agent"]
    for draft in drafts.values():
        for rule in draft.rules:
            if rule.entry.noun == "tag" or rule.entry.is_glob or rule.entry.modifier == "ban":
                continue
            for tool in agent_tools:
                target = by_tool.get(tool.name.lower())
                if (rule.matches(tool) and target is not None and target.kind_declared
                        and target.kind != "subagent"):
                    draft.problems.append(Problem("tool-kind", msgs.CATALOG_TOOL_KIND.format(
                        entry=rule.label, agent=target.name, kind=target.kind)))


def entries(roots: Sequence[Path] | None = None, *, names: Iterable[str] | None = None,
            provider: str | None = None) -> list[Entry]:
    """The catalog of ``roots`` (default `paths.agent_roots()`), sorted by name.
    ``names`` limits it to those agents; a name no layer has is an entry with
    the load problem a run of it meets. ``provider`` is the provider the run
    is configured with, for pinned models without a provider prefix."""
    roots = tuple(paths.agent_roots() if roots is None else roots)
    found = _found(roots)
    wanted = sorted(found) if names is None else list(dict.fromkeys(names))
    drafts: dict[str, _Draft] = {}
    for name in wanted:
        layers = found.get(name)
        if layers:
            root, directory = layers[-1]
            drafts[name] = _Draft(name, directory, layer_of(root), tuple(path for _, path in layers[:-1]))
            continue
        draft = drafts[name] = _Draft(name, roots[-1] / paths.agent_path(name), layer_of(roots[-1]), ())
        try:
            draft.sources = paths.agent_dirs(name, roots)
        except ValueError as exc:
            draft.problems.append(Problem("load", str(exc)))
    models = _Models(provider)
    try:
        tools = registry_for_roots(roots).tools
    except (OSError, ValueError):
        tools = None  # no tool surface to match entries against; a run fails on the same error
    try:
        tools_config = policy.load_tools_config()
    except ValueError:
        tools_config = policy.ToolsConfig()
    for draft in drafts.values():
        directory = draft.directory
        if draft.problems:
            continue
        if directory.is_symlink() and paths.links_into_network_mount(directory):
            draft.notes.append(msgs.CATALOG_NETWORK_MOUNT)
            continue
        if draft.sources:
            _check_load(draft, models, tools, tools_config)
            continue
        if _check_files(draft):
            _check_load(draft, models, tools, tools_config)
    if tools is not None:
        _check_tool_kinds(drafts, tools)
    return [drafts[name].entry() for name in sorted(drafts)]


def matches(entry: Entry, terms: Sequence[str]) -> bool:
    """Whether ``entry`` passes a `--list-agents` filter: comma-separated
    terms, each a kind (or `none`), `healthy` or `unhealthy`, a namespace
    written `NS:` (it and every namespace below it), or a glob over the
    name. Terms of one sort are alternatives; an entry passes each sort the
    filter names."""
    kinds = [term for term in terms if term in agent_files.AGENT_KINDS or term == NO_KIND]
    health = [term for term in terms if term in (HEALTHY, UNHEALTHY)]
    spaces = [term[:-1] for term in terms if term.endswith(":")]
    globs = [term for term in terms if term not in (*kinds, *health) and not term.endswith(":")]
    if kinds and (entry.kind or NO_KIND) not in kinds:
        return False
    if health and (HEALTHY if entry.healthy else UNHEALTHY) not in health:
        return False
    if spaces and not any(entry.namespace == space or entry.namespace.startswith(space + ":") for space in spaces):
        return False
    return not globs or any(fnmatchcase(entry.name, glob) for glob in globs)


def parse_filter(text: str | None) -> tuple[str, ...]:
    return tuple(term.strip().lower() for term in (text or "").split(",") if term.strip())
