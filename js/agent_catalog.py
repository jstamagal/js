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
    model       the pinned `model:` is no role and not one `js --list-models` lists
    tool        a `tools:` entry selects no tool, or names an unknown tag

An agent with no `kind:` and benchmark files is a benchmark by its files
(`kind_declared` false). The model check reads the cached model lists and the
saved logins, never the network; a pinned model of a provider with no cached
list is a note, not a problem. A top-level symlink into a network mount is not
read through: its entry carries a note and no checks.

`entries()` builds the catalog, `about()` reads one directory's description and
kind cheaply (the task tool's list of subagents uses it), and `matches()`
is the `--list-agents FILTER` grammar: `matches(entry, parse_filter(
"subagent,healthy"))` keeps the agents written to be delegated to that work.
"""

from __future__ import annotations

import os
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from pathlib import Path

from . import agent_files, logins, messages as msgs, model_roles, paths, persona, routing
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


@dataclass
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
    problems: list[Problem] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def namespace(self) -> str:
        """The name's namespace: `benchmarks` for `benchmarks/web-art`, "" at the top."""
        return self.name.rpartition(paths.AGENT_SEP)[0]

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


# about(directory) by (agent.yaml path, its mtime): the task tool's list reads
# it once per change.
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
    if root == paths.stock_agents_dir():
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

    def __init__(self, provider: str | None, settings: dict | None = None) -> None:
        # Without PROVIDER it is where the run's own model leads, not a server somebody named.
        self.here = routing.Ask(routing.CONFIG if (settings or {}).get("PROVIDER") else routing.RESUME, provider_id=provider)
        self.roles = model_roles.table(settings)
        self.cache = logins.load_model_cache()

    def check(self, model: str) -> tuple[Problem | None, str | None]:
        if model_roles.is_role(model, self.roles):
            # `js --verify` names the role's own entries that nothing runs.
            pick = routing.resolve([self.here, routing.Ask("agent", model=model, roles=self.roles)]).pick
            return None, None if pick is None or pick.entry else pick.refusal().words()
        try:
            route = routing.resolve([self.here, routing.Ask("agent", model=model, strict=True)])
            if route.unread and not route.model:
                return None, route.pick.refusal().words()
            routing.require(route)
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


def _check_files(entry: Entry) -> bool:
    """The directory's own problems; False when it cannot be read further."""
    directory = entry.directory
    if directory.is_symlink() and not directory.exists():
        entry.problems.append(Problem("link", msgs.CATALOG_LINK_MISSING.format(
            name=directory.name, target=_link_target(directory))))
        return False
    try:
        files = sorted(directory.iterdir())
    except OSError as exc:
        entry.problems.append(Problem("unreadable", msgs.CATALOG_UNREADABLE.format(error=exc.strerror or exc)))
        return False
    if not files:
        entry.problems.append(Problem("empty", msgs.CATALOG_EMPTY))
        return False
    for path in files:
        if path.is_symlink() and not path.exists():
            entry.problems.append(Problem("link", msgs.CATALOG_LINK_MISSING.format(
                name=path.name, target=_link_target(path))))
    markdown = [path for path in files if path.suffix == ".md" and path.is_file()]
    prompts = [path for path in markdown if agent_files.system_kind(path) == agent_files.PROMPT_KIND]
    if prompts and not any(_has_text(path) for path in prompts):
        entry.problems.append(Problem("no-prompt", msgs.CATALOG_PROMPT_EMPTY.format(
            files=", ".join(path.name for path in prompts))))
    elif not prompts:
        unread = [path.name for path in markdown if agent_files.system_kind(path) is None
                  and not agent_files.is_message_file(path) and not agent_files.is_benchmark_file(path)]
        entry.problems.append(Problem("no-prompt", msgs.CATALOG_NO_PROMPT_UNREAD.format(files=", ".join(unread))
                                      if unread else msgs.CATALOG_NO_PROMPT))
    return True


def _check_load(entry: Entry, sources: tuple[Path, ...], models: _Models, tools, tools_config) -> None:
    """What loading the agent as a run does: its prompt files and agent.yaml,
    its benchmarks, its pinned model and its tool entries. ``sources`` are
    the directories the run loads it from."""
    try:
        spec = persona.load_prompt_spec(sources, agent_id=entry.name)
        entry.benchmarks = len(persona.load_benchmarks(sources))
    except (OSError, ValueError) as exc:
        entry.problems.append(Problem("load", str(exc)))
        entry.description, entry.kind = about(entry.directory)
        entry.kind_declared = bool(entry.kind)
        return
    entry.description, entry.model, entry.tools = spec.description, spec.model, spec.tool_selectors
    entry.kind, entry.kind_declared = spec.kind, bool(spec.kind)
    if not spec.kind and entry.benchmarks:
        entry.kind = "benchmark"
    if spec.kind == "benchmark" and not entry.benchmarks:
        entry.problems.append(Problem("kind", msgs.CATALOG_KIND_WITHOUT_BENCHMARKS))
    if spec.model:
        problem, note = models.check(spec.model)
        entry.problems.extend([problem] if problem else [])
        entry.notes.extend([note] if note else [])
    where = str(entry.directory / agent_files.AGENT_MANIFEST)
    try:
        rules = policy.expand(spec.tool_selectors, tools_config, where)
        for profile in spec.models:
            policy.expand(profile.tools or (), tools_config, f"{where} models")
    except ValueError as exc:
        entry.problems.append(Problem("tool", str(exc)))
        return
    for rule in policy.unmatched(tools, rules) if tools is not None else ():
        entry.problems.append(Problem("tool", msgs.CATALOG_TOOL_UNMATCHED.format(entry=rule.label)))


def entries(roots: Sequence[Path] | None = None, *, names: Iterable[str] | None = None,
            provider: str | None = None, settings: dict | None = None) -> list[Entry]:
    """The catalog of ``roots`` (default `paths.agent_roots()`), sorted by name.
    ``names`` limits it to those agents; a name no layer has is an entry with
    the load problem a run of it meets. ``provider`` is the provider the run
    is configured with, for pinned models without a provider prefix, and
    ``settings`` its settings, for an agent whose model is a role."""
    roots = tuple(paths.agent_roots() if roots is None else roots)
    found = _found(roots)
    wanted = sorted(found) if names is None else list(dict.fromkeys(names))
    catalog: dict[str, Entry] = {}
    # What a run of a name no layer has loads: every directory searched.
    searched: dict[str, tuple[Path, ...]] = {}
    for name in wanted:
        layers = found.get(name)
        if layers:
            root, directory = layers[-1]
            catalog[name] = Entry(name, directory, layer_of(root), tuple(path for _, path in layers[:-1]))
            continue
        entry = catalog[name] = Entry(name, roots[-1] / paths.agent_path(name), layer_of(roots[-1]))
        try:
            searched[name] = paths.agent_dirs(name, roots)
        except ValueError as exc:
            entry.problems.append(Problem("load", str(exc)))
    models = _Models(provider, settings)
    try:
        tools = registry_for_roots(roots).tools
    except (OSError, ValueError):
        tools = None  # no tool surface to match entries against; a run fails on the same error
    try:
        tools_config = policy.load_tools_config()
    except ValueError:
        tools_config = policy.ToolsConfig()
    for entry in catalog.values():
        directory = entry.directory
        if entry.problems:
            continue
        if directory.is_symlink() and paths.links_into_network_mount(directory):
            entry.notes.append(msgs.CATALOG_NETWORK_MOUNT)
            continue
        if entry.name in searched or _check_files(entry):
            _check_load(entry, searched.get(entry.name, (directory,)), models, tools, tools_config)
    return [catalog[name] for name in sorted(catalog)]


def matches(entry: Entry, terms: Sequence[str]) -> bool:
    """Whether ``entry`` passes a `--list-agents` filter: comma-separated
    terms, each a kind (or `none`), `healthy` or `unhealthy`, a namespace
    written `NS/` (it and every namespace below it), or a glob over the
    name. Terms of one sort are alternatives; an entry passes each sort the
    filter names."""
    kinds = [term for term in terms if term in agent_files.AGENT_KINDS or term == NO_KIND]
    health = [term for term in terms if term in (HEALTHY, UNHEALTHY)]
    spaces = [term[:-1] for term in terms if term.endswith(paths.AGENT_SEP)]
    globs = [term for term in terms if term not in (*kinds, *health) and not term.endswith(paths.AGENT_SEP)]
    if kinds and (entry.kind or NO_KIND) not in kinds:
        return False
    if health and (HEALTHY if entry.healthy else UNHEALTHY) not in health:
        return False
    if spaces and not any(entry.namespace == space or entry.namespace.startswith(space + paths.AGENT_SEP) for space in spaces):
        return False
    return not globs or any(fnmatchcase(entry.name, glob) for glob in globs)


def parse_filter(text: str | None) -> tuple[str, ...]:
    return tuple(term.strip().lower() for term in (text or "").split(",") if term.strip())
