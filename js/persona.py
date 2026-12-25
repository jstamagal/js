from __future__ import annotations

import contextlib
import os
import re
import shutil
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import yaml

from . import (
    agent_files,
    jail,
    jailed_git,
    messages as msgs,
    model_profiles,
    paranoid,
    paths,
    routing,
    secret_patterns,
    session_store,
    settings,
    snippets,
)
from .agent_files import AGENT_MANIFEST
from .cli_options import current
from .promptexpand import Confinement, Values, expand_prompt, has_directives, session_variables
from .toolkit import policy
from .toolkit.registry import registry_for_roots


@dataclass(frozen=True)
class PromptPart:
    """origin is the file path, or the option such as --system-prompt that gave the text."""
    origin: str
    text: str


@dataclass(frozen=True)
class PromptSpec:
    system: str
    tool_selectors: tuple[str, ...]
    sampling: dict[str, Any] = field(default_factory=dict)
    model: str = ""
    fallback: tuple[str, ...] = ()  # what takes over from the agent's model, in order
    reasoning_effort: str | None = None  # child thinking default; None inherits parent/provider default
    max_output_tokens: int | None = None  # agent-default per-call cap from agent.yaml; None = provider/metadata default
    # `system` is sent to the model; `source` is the same text before directives expand.
    source: str = ""
    exchanges: tuple[AgentExchange, ...] = ()
    models: tuple[model_profiles.ModelProfile, ...] = ()
    # The profile matched for this model and provider, applied or not; for_model compares against
    # it.
    model_profile: model_profiles.ModelProfile | None = None
    tool_aliases: dict[str, str] = field(default_factory=dict)
    description: str = ""
    kind: str = ""
    # agent.yaml `subagents:`, the agents its task tool may start, by name
    # within subagents/ or glob; None when unset, which allows every one.
    subagents: tuple[str, ...] | None = None
    # agent.yaml `snippets:`, the files of etc/snippets/ its prompt ends with, in order.
    snippets: tuple[str, ...] = ()
    # Drops MCP and tools with no read-only form; shell runs on read-only mounts.
    read_only: bool = False
    parts: tuple[PromptPart, ...] = ()

    def __post_init__(self) -> None:
        if not self.source:
            object.__setattr__(self, "source", self.system)


def _with_system(spec: PromptSpec, system: str, parts: tuple[PromptPart, ...] = ()) -> PromptSpec:
    return replace(spec, system=system, source=system, parts=tuple(parts))


def system_file_text(path: Path) -> str:
    return jail.named(path).read_text(encoding="utf-8-sig").rstrip()


def message_file_text(path: Path) -> str:
    with jail.named(path).open(encoding="utf-8-sig", newline="") as stream:
        return stream.read()


def benchmark_file_text(path: Path) -> tuple[dict[str, Any] | None, str]:
    frontmatter, body = split_frontmatter(path, jail.named(path).read_text(encoding="utf-8-sig"))
    return frontmatter, body.strip()


def agent_file_text(path: Path) -> str:
    if agent_files.is_benchmark_file(path):
        return benchmark_file_text(path)[1]
    if agent_files.is_message_file(path):
        return message_file_text(path)
    return system_file_text(path)


@dataclass(frozen=True)
class Benchmark:
    name: str
    prompt: str
    max_tokens: int | None  # None when unset or not positive; the provider default applies.
    max_tokens_set: bool         # whether the frontmatter set max_tokens (distinguishes absent from -1)
    file: Path | None = field(default=None, compare=False)


@dataclass(frozen=True)
class AgentExchange:
    """One numbered user/agent exchange, kept unexpanded until initialization."""
    number: int
    user: str | None = None
    agent: str | None = None
    user_file: Path | None = field(default=None, compare=False)
    agent_file: Path | None = field(default=None, compare=False)


def _load_exchanges(md_files: list[Path]) -> tuple[AgentExchange, ...]:
    numbered: dict[int, dict[str, Any]] = {}
    for path in md_files:
        match = agent_files.MESSAGE_FILE.fullmatch(path.stem)
        if match is None:
            continue
        number = int(match[1] or 0)
        role = match[2]
        exchange = numbered.setdefault(number, {})
        if role in exchange:
            raise ValueError(msgs.AGENT_MANIFEST_DUPLICATE_FILE_FOR_EXCHANGE.format(role=role, number=number, path=path))
        exchange[role] = message_file_text(path)
        exchange[f"{role}_file"] = path
    return tuple(AgentExchange(number, **numbered[number]) for number in sorted(numbered))


_MANIFEST_KEYS = ("description", "kind", "model", "fallback", "reasoning", "max_tokens", "sampling", "tools",
                  "models", "aliases", "subagents", "snippets", "read_only")
_MIGRATE_HINT = msgs.AGENT_MANIFEST_MIGRATION_HINT.format()


def _yaml_mapping(text: str, path: Path, invalid: str, not_a_mapping: str) -> dict[str, Any]:
    try:
        data = policy.load_yaml(text) if text.strip() else None
    except yaml.YAMLError as exc:
        raise ValueError(invalid.format(path=path, exc=exc)) from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ValueError(not_a_mapping.format(path=path))
    return data


def _load_yaml_manifest(path: Path) -> dict[str, Any]:
    return _yaml_mapping(jail.named(path).read_text(encoding="utf-8-sig"), path, msgs.AGENT_MANIFEST_INVALID_YAML_MANIFEST_IN,
                         msgs.AGENT_MANIFEST_YAML_MANIFEST_IN_MUST_BE_A_MAPPING)


def _refuse_legacy_manifest(md_files: list[Path]) -> None:
    for path in md_files:
        if (
            agent_files.is_zero_file(path)
            and not agent_files.is_message_file(path)
            and not agent_files.is_benchmark_file(path)  # load_benchmarks reads its frontmatter
            and path.read_text(encoding="utf-8-sig").startswith("---")
        ):
            raise ValueError(msgs.AGENT_MANIFEST_FRONTMATTER_IN_IS_NO_LONGER_READ.format(path=path, _MIGRATE_HINT=_MIGRATE_HINT))


def _frontmatter_source(path: Path, text: str) -> tuple[str, str]:
    first_line_end = text.find("\n")
    close = None if first_line_end == -1 else re.compile(r"(?m)^---(?:\r?\n|$)").search(text, first_line_end + 1)
    if close is None:
        raise ValueError(msgs.AGENT_MANIFEST_FRONTMATTER_IN_IS_MISSING_A_CLOSING.format(path=path))
    return text[first_line_end + 1:close.start()], text[close.end():]


def split_frontmatter(path: Path, text: str) -> tuple[dict[str, Any] | None, str]:
    if not text.startswith("---"):
        return None, text.rstrip()
    yaml_text, body = _frontmatter_source(path, text)
    return _yaml_mapping(yaml_text, path, msgs.AGENT_MANIFEST_INVALID_YAML_FRONTMATTER_IN,
                         msgs.AGENT_MANIFEST_FRONTMATTER_IN_MUST_BE_A_MAPPING), body.rstrip()


def _coerce_tool_aliases(path: Path, raw: Any) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(f"{path}: aliases must be a mapping of tool names to public names")
    for canonical, public in raw.items():
        if not isinstance(canonical, str) or not canonical.strip() or canonical.strip() != canonical:
            raise ValueError(f"{path}: invalid canonical tool name in aliases: {canonical!r}")
        if not isinstance(public, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", public):
            raise ValueError(f"{path}: invalid public name for tool {canonical!r}: {public!r}")
    return raw


def coerce_description(path: Path, raw: Any) -> str:
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise ValueError(msgs.AGENT_MANIFEST_DESCRIPTION_MUST_BE_TEXT.format(path=path))
    return " ".join(raw.split())


def coerce_kind(path: Path, raw: Any) -> str:
    if raw is None or raw == "":
        return ""
    kind = raw.strip().lower() if isinstance(raw, str) else raw
    if kind not in agent_files.AGENT_KINDS:
        raise ValueError(msgs.AGENT_MANIFEST_UNKNOWN_KIND.format(
            kind=raw, path=path, kinds=", ".join(agent_files.AGENT_KINDS)))
    return kind


def coerce_subagents(path: Path, raw: Any) -> tuple[str, ...] | None:
    if raw is None:
        return None
    items = re.split(r"[,\s]+", raw) if isinstance(raw, str) else raw
    if not isinstance(items, list) or not all(isinstance(item, str) for item in items):
        raise ValueError(f"{path}: subagents must be a list of agent names, e.g. [look, check]")
    return tuple(item.strip().removeprefix("subagents/") for item in items if item.strip())


def _coerce_snippets(path: Path, raw: Any) -> tuple[str, ...]:
    if raw is not None and (not isinstance(raw, list) or not all(isinstance(name, str) for name in raw)):
        raise ValueError(msgs.AGENT_MANIFEST_SNIPPETS_MUST_BE_A_LIST.format(path=path))
    return tuple(raw or ())


def _coerce_read_only(path: Path, raw: Any) -> bool:
    if raw is not None and not isinstance(raw, bool):
        raise ValueError(msgs.AGENT_MANIFEST_READ_ONLY_MUST_BE_A_BOOLEAN.format(path=path))
    return bool(raw)


def _coerce_model(raw: Any) -> str:
    model = str(raw or "").strip()
    return "" if model.lower() == model_profiles.INHERIT else model


def _coerce_fallback(path: Path, raw: Any) -> tuple[str, ...]:
    models = [raw] if isinstance(raw, str) and raw else raw or []
    if not isinstance(models, list) or any(not isinstance(model, str) or not model.strip() for model in models):
        raise ValueError(msgs.AGENT_MANIFEST_FALLBACK_MUST_BE_MODELS.format(path=path))
    return tuple(model.strip() for model in models)


def _coerce_max_tokens(path: Path, raw: Any) -> int | None:
    """Per-call output cap from a manifest/frontmatter. <= 0 (e.g. -1) means
    uncapped — fall back to the provider/metadata default (None)."""
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ValueError(msgs.AGENT_MANIFEST_MAX_TOKENS_IN_MUST_BE_AN_INTEGER.format(path=path))
    return raw if raw > 0 else None


def _existing_text_parts(paths: list[Path]) -> list[PromptPart]:
    return [PromptPart(str(path), text) for path in paths
            if path.is_file() and jail.follows(path) and (text := system_file_text(path))]


def _prompt_files(sources: Path | tuple[Path, ...] | list[Path]) -> list[Path]:
    """A later source replaces an earlier one with the same filename."""
    entries = (sources,) if isinstance(sources, Path) else sources
    selected: dict[str, Path] = {}
    for source in entries:
        try:
            candidates = source.iterdir() if source.is_dir() else (source,)
            for path in candidates:
                if path.is_file():
                    selected[path.name] = path
        except OSError as exc:
            raise ValueError(f"agent source {source} is unreadable: {exc}") from exc
    return [selected[name] for name in sorted(selected)]


def load_agent_prompt_spec(
    agent_id: str,
    roots: tuple[Path, ...],
    *,
    agents_files: list[Path] | tuple[Path, ...] = (),
    env: bool = True,
    prompt: str | None = None,
) -> PromptSpec:
    """Load the nearest definition of this agent, with ``agents_files`` ahead of its prompt."""
    spec = load_prompt_spec(paths.agent_dirs(agent_id, roots), env=env, prompt=prompt, agent_id=agent_id)
    return _with_agents_files(spec, agents_files)


def _with_agents_files(spec: PromptSpec, agents_files) -> PromptSpec:
    agents_parts = _existing_text_parts(list(agents_files))
    if not agents_parts:
        return spec
    system = "\n\n".join([*(part.text for part in agents_parts), spec.system.rstrip()]).rstrip() + "\n"
    return _with_system(spec, system, (*agents_parts, *spec.parts))


def config_roots(cfg) -> tuple[Path, ...]:
    roots = tuple(getattr(cfg, "prompt_roots", ()) or ())
    if roots:
        return roots
    first = cfg.prompts_dir if isinstance(cfg.prompts_dir, Path) else cfg.prompts_dir[0]
    if paths.AGENT_SEP in getattr(cfg, "agent_id", ""):
        parts = paths.agent_path(cfg.agent_id).parts
        if first.parts[-len(parts):] == parts:
            return (first.parents[len(parts) - 1],)
    return (first.parent,)


def load_agent_manifest(manifest_path: Path) -> PromptSpec:
    return manifest_spec(_load_yaml_manifest(manifest_path), manifest_path)


def manifest_spec(manifest: dict[str, Any], manifest_path: Path) -> PromptSpec:
    unknown = sorted(str(key) for key in manifest if key not in _MANIFEST_KEYS)
    if unknown:
        raise ValueError(
            msgs.AGENT_MANIFEST_UNKNOWN_KEY_S_IN_ALLOWED.format(value=', '.join(unknown), manifest_path=manifest_path, value2=', '.join(_MANIFEST_KEYS))
        )
    return PromptSpec(
        system="",
        description=coerce_description(manifest_path, manifest.get("description")),
        kind=coerce_kind(manifest_path, manifest.get("kind")),
        subagents=coerce_subagents(manifest_path, manifest.get("subagents")),
        snippets=_coerce_snippets(manifest_path, manifest.get("snippets")),
        read_only=_coerce_read_only(manifest_path, manifest.get("read_only")),
        tool_selectors=policy.parse_entries(manifest.get("tools"), str(manifest_path)),
        tool_aliases=_coerce_tool_aliases(manifest_path, manifest.get("aliases")),
        sampling=model_profiles.coerce_sampling(manifest_path, manifest.get("sampling")),
        model=_coerce_model(manifest.get("model")),
        fallback=_coerce_fallback(manifest_path, manifest.get("fallback")),
        reasoning_effort=model_profiles.coerce_reasoning_effort(manifest_path, manifest.get("reasoning")),
        max_output_tokens=_coerce_max_tokens(manifest_path, manifest.get("max_tokens")),
        models=model_profiles.parse_profiles(manifest.get("models"), f"{manifest_path} models"),
    )


def load_prompt_spec(
    prompts_dir: Path | tuple[Path, ...] | list[Path], *,
    env: bool = True, prompt: str | None = None, agent_id: str | None = None,
) -> PromptSpec:
    """`env=False` skips env files; `prompt` takes the place of the prompt files."""
    sources = (prompts_dir,) if isinstance(prompts_dir, Path) else tuple(prompts_dir)
    if not any(source.is_dir() or source.is_file() for source in sources):
        name = agent_id or sources[0].name
        raise FileNotFoundError(f"unknown agent {name!r}; searched " + paths.searched(roots=sources))
    files = _prompt_files(sources)
    md_files = [path for path in files if path.suffix == ".md"]
    legacy = next((path for path in files if path.suffix == ".yaml" and agent_files.is_zero_file(path)), None)
    if legacy is not None:
        raise ValueError(msgs.AGENT_MANIFEST_IS_NO_LONGER_READ.format(legacy=legacy, _MIGRATE_HINT=_MIGRATE_HINT))
    _refuse_legacy_manifest(md_files)
    manifest_path = next((path for path in files if path.name == AGENT_MANIFEST), None)
    spec = load_agent_manifest(manifest_path) if manifest_path is not None else PromptSpec(system="", tool_selectors=())
    parts: list[PromptPart] = []
    prompt_placed = False
    pieces = [(path, agent_files.system_kind(path) or agent_files.PROMPT_KIND) for path in map(snippets.file, spec.snippets)]
    for path, kind in [*((path, agent_files.system_kind(path)) for path in md_files), *pieces]:
        if kind == agent_files.ENV_KIND and not env:
            continue
        if kind == agent_files.PROMPT_KIND and prompt is not None:
            if not prompt_placed and prompt.rstrip():
                parts.append(PromptPart("--system-prompt", prompt.rstrip()))
            prompt_placed = True
            continue
        if kind is None:
            continue
        body = system_file_text(path)
        if body:
            parts.append(PromptPart(str(path), body))
    if prompt is not None and not prompt_placed and prompt.rstrip():
        parts.insert(0, PromptPart("--system-prompt", prompt.rstrip()))
    system = "\n\n".join(part.text for part in parts) + "\n"
    return replace(_with_system(spec, system, tuple(parts)), exchanges=_load_exchanges(md_files))


def agent_ask(cfg, prompt_spec, model: str | None, *, config_pins: bool = True) -> routing.Ask | None:
    """What the agent's agent.yaml `model:` asks of ``cfg``'s route: nothing
    when this run names ``model`` or the operator pinned one. A JS_* env var,
    --extra and the open chat the run was typed in always pin; a `MODEL` in the
    settings files other than the stock one pins only when ``config_pins``."""
    named = routing.settings_model(routing.asks_of(cfg))
    pinned = (named.source in (routing.ENV, routing.FLAG) or cfg.layer_chat is not None
              or config_pins and named.source == routing.CONFIG
              and named.model != settings.default_value("MODEL"))
    if model is not None or not prompt_spec.model or pinned:
        return None
    return routing.Ask(f"{routing.AGENT} {cfg.agent_id}", model=prompt_spec.model)


def fallback_ask(prompt_spec, agent: str) -> routing.Ask | None:
    """agent.yaml's `fallback:`, behind whatever model was asked for before it."""
    return routing.Ask(f"{routing.AGENT} {agent}", fallback=prompt_spec.fallback) if prompt_spec.fallback else None


def load_configured_prompt_spec(cfg, *, expand: bool = True) -> PromptSpec:
    options = current()
    if options.you_are is not None:
        # _expand_spec writes the whole system prompt.
        spec = PromptSpec(system="", tool_selectors=())
        return _finish_configured_spec(replace(spec, model_profile=_profile_for(spec, cfg)), cfg, expand)
    if options.chat:
        if options.system_prompt_file is not None or options.system_prompt is not None:
            system = options.prompt_text()
            parts = (PromptPart(_prompt_option(options), system),)
        elif options.agent is not None:
            persona = load_prompt_spec(cfg.prompts_dir, env=False, agent_id=options.agent)
            system, parts = persona.system, persona.parts
        else:
            system, parts = "", ()
        spec = PromptSpec(system=system, tool_selectors=(), parts=parts)
        return _finish_configured_spec(replace(spec, model_profile=_profile_for(spec, cfg)), cfg, expand)
    if options.system_prompt_file is not None:
        base = load_agent_prompt_spec(cfg.agent_id, getattr(cfg, "prompt_roots", ()) or paths.agent_roots(), env=False)
        system = options.prompt_text()
        spec = PromptSpec(system=system, tool_selectors=base.tool_selectors, models=base.models,
                          tool_aliases=base.tool_aliases, subagents=base.subagents, read_only=base.read_only,
                          parts=(PromptPart(_prompt_option(options), system),))
        return _finish_configured_spec(_with_model_profile(spec, cfg, None), cfg, expand)
    env = not options.skips_env
    agents_files = () if options.skips_agents_md else tuple(getattr(cfg, "agents_files", ()))

    spec = load_prompt_spec(cfg.prompts_dir, env=env, prompt=options.system_prompt, agent_id=getattr(cfg, "agent_id", None))
    spec = _with_agents_files(spec, agents_files)
    spec = _with_model_profile(spec, cfg, lambda agent_id: load_agent_prompt_spec(
        agent_id, config_roots(cfg), agents_files=agents_files, env=env, prompt=options.system_prompt))
    return _finish_configured_spec(spec, cfg, expand)


def _prompt_option(options) -> str:
    if options.system_prompt_file is not None:
        return str(Path(options.system_prompt_file).expanduser())
    return "--system-prompt"


def _profile_for(spec: PromptSpec, cfg) -> model_profiles.ModelProfile | None:
    return model_profiles.choose(
        spec.models, getattr(cfg, "settings", None), getattr(cfg, "model", "") or "", getattr(cfg, "provider_id", None))


def _with_model_profile(spec: PromptSpec, cfg, persona_of) -> PromptSpec:
    """``spec`` with the profile matched for ``cfg``'s model and provider
    applied: its tool chain unless --tools or a zero-tool run sets the tools,
    its `prompt:` agent's prompt from the spec ``persona_of`` loads when given, its
    sampling over the agent's and its reasoning in place of the agent's. A
    profile whose chain selects no tool is not applied."""
    options = current()
    profile = _profile_for(spec, cfg)
    spec = replace(spec, model_profile=profile)
    if profile is None:
        return spec
    chain = spec.tool_selectors
    if options.tools is None and not options.zero_tools:
        config = policy.load_tools_config()
        chain = profile.chain(spec.tool_selectors, config)
        registry = registry_for_roots(getattr(cfg, "prompt_roots", ()) or (), flags=policy.schema_flags(cfg))
        chosen = policy.select(registry.tools, options.selectors(chain), config, warn=False)
        if not (chosen.eager or chosen.lazy):
            model_profiles.warn_empty(profile.label)
            return spec
    if profile.prompt and persona_of is not None:
        persona = persona_of(profile.prompt)
        spec = _with_system(spec, persona.system, persona.parts)
    return replace(
        spec,
        tool_selectors=chain,
        sampling={**spec.sampling, **profile.sampling},
        reasoning_effort=profile.reasoning if profile.reasoning is not None else spec.reasoning_effort,
    )


def for_model(spec: PromptSpec, cfg) -> PromptSpec:
    """Spec loads before the model settles, so reload it when the model's profile differs."""
    if _profile_for(spec, cfg) == spec.model_profile:
        return spec
    return load_configured_prompt_spec(cfg, expand=False)


def check_tools_option(cfg) -> None:
    """A --tools entry may name an MCP server or tool; tool_discovery loads it."""
    registry = registry_for_roots(getattr(cfg, "prompt_roots", ()) or (), flags=policy.schema_flags(cfg))
    unmatched = current().unmatched_tools(registry.tools, getattr(cfg, "settings", None))
    if unmatched:
        raise ValueError(msgs.TOOLS_ENTRY_MATCHES_NOTHING.text(entry=unmatched[0]))


def _finish_configured_spec(spec: PromptSpec, cfg, expand: bool) -> PromptSpec:
    options = current()
    if options.append_system_prompt:
        spec = _with_system(spec, '\n\n'.join((spec.system.rstrip(), *options.append_system_prompt)),
                            (*spec.parts, *(PromptPart("--append-system-prompt", text)
                                            for text in options.append_system_prompt)))
    spec = replace(spec, tool_selectors=options.selectors(spec.tool_selectors))
    # Tag references resolve against tools.yaml here, so a bad tag or a tag
    # cycle fails the prompt load with one line instead of a later traceback.
    policy.expand(spec.tool_selectors, policy.load_tools_config(), f"agent {getattr(cfg, 'agent_id', '')!r}")
    if options.tools is not None:
        check_tools_option(cfg)
    if expand:
        spec = _expand_spec(spec, cfg)
    return spec


def load_benchmarks(prompts_dir: Path | tuple[Path, ...]) -> list[Benchmark]:
    out: list[Benchmark] = []
    for path in _prompt_files(prompts_dir):
        if path.suffix != ".md" or not agent_files.is_benchmark_file(path):
            continue
        frontmatter, body = benchmark_file_text(path)
        if not body:
            continue
        given = frontmatter or {}
        out.append(Benchmark(name=path.stem, prompt=body, max_tokens=_coerce_max_tokens(path, given.get("max_tokens")),
                             max_tokens_set="max_tokens" in given, file=path))
    return out


def has_benchmarks(prompts_dir: Path | tuple[Path, ...]) -> bool:
    """Whether this agent selects benchmark mode, including empty benchmark files."""
    return any(path.suffix == ".md" and agent_files.is_benchmark_file(path) for path in _prompt_files(prompts_dir))


def _confinement(text: str, parts, cfg, environ: Values) -> Confinement | None:
    """How the directives of ``text`` that the run's own tools could have
    written are resolved under `js -C`: inside the jail. Those are the
    directives in each of ``parts`` whose origin is a file the jail lets
    tools write (the project's AGENTS.md, an agent directory in DIR). None
    without a jail, or when no part is such a file: every directive is then
    the operator's and runs as ever. A part that cannot be placed in
    ``text`` confines the whole of it. ``environ`` holds the variables js
    itself gives a prompt's directives."""
    active = jail.active()
    if active is None or not parts:
        return None
    bind, hide = getattr(cfg, "jail_bind", ()), getattr(cfg, "jail_hide", None)

    def writable(origin: str) -> bool:
        path = Path(origin)
        if not path.is_absolute():
            if not path.exists():
                return False    # an option of the command line, a snippet, stdin
            path = Path.cwd() / path
        try:
            active.confine(path, write=True, setting=bind, hide=hide)
        except jail.JailError:
            return False
        return True

    def placed(piece: str, start: int) -> tuple[int, int] | None:
        for candidate in (piece, piece.strip()):
            at = text.find(candidate, start) if candidate else -1
            if at >= 0:
                return at, at + len(candidate)
        return None

    spans: list[tuple[int, int]] = []
    cursor = 0
    for part in parts:
        found = placed(part.text, cursor)
        if found is not None:
            cursor = found[1]
        if not part.text.strip() or not writable(part.origin):
            continue
        if found is None:
            spans = [(0, len(text))]
            break
        spans.append(found)
    if not spans:
        return None
    env = paranoid.tool_environment(cfg, tuple(getattr(cfg, "shell_env_allow", ()) or ()))
    env.update(environ)

    def wrap(argv: list[str]) -> list[str]:
        return jail.wrap(argv, cfg, cwd=os.getcwd(), env=env)

    def readable(path: Path) -> Path:
        return active.confine(path if path.is_absolute() else Path.cwd() / path, setting=bind, hide=hide)

    return Confinement(spans=tuple(spans), wrap=wrap, readable=readable, environ=env,
                       scratch=active.js_tmp)


def expand_agent_text(text: str, cfg, variables: dict[str, str] | None = None, *,
                      trace: list | None = None, parts=()) -> str:
    """Expand agent text with this session's built-ins and code policy.
    ``variables`` adds built-ins only this text sees, such as PROMPT.
    ``trace`` gets each directive's `promptexpand.Directive`. ``parts`` are
    the `PromptPart`s ``text`` was joined from: under `js -C` the directives
    of a part the jail's tools can write are resolved inside the jail
    (`_confinement`)."""
    # The chat's workspace is claimed here, whether or not the text names it.
    work = str(session_store.work_dir(getattr(cfg, "agent_id", ""), getattr(cfg, "session_file", None)))
    if not has_directives(text):
        return text
    allow_code = bool(getattr(cfg, "allow_inline_code", False))
    timeout_s = int(settings.knob_attr(cfg, "inline_code_timeout_s", "INLINE_CODE_TIMEOUT"))
    max_output_bytes = int(settings.knob_attr(cfg, "max_bash_output_bytes", "SHELL_OUTPUT_MAX"))
    # The prompt's commands (envctx) report the shell the shell tool runs
    # commands in, which is SHELL_PROGRAM, not the operator's $SHELL.
    program = str(settings.knob(getattr(cfg, "settings", None), "SHELL_PROGRAM"))
    given = {
        "JS_SHELL": lambda: shutil.which(program) or program,
        "JS_HOME": str(paths.home()),
        "JS_WORK": work,
        # JS_ROOT is where js itself is: the directory holding the js package,
        # defaults/ and tools/, so a prompt reaches `$JS_ROOT/tools/envctx.c`
        # wherever js is installed.
        "JS_ROOT": str(paths.defaults_dir().parent),
        secret_patterns.ENV_VAR: lambda: str(secret_patterns.patterns_file()),
    }
    # envctx runs git in the working directory, if that or one above it has a `.git`.
    here = Path.cwd()
    git = allow_code and "envctx" in text and any(os.path.lexists(top / ".git") for top in (here, *here.parents))
    with jailed_git.shell_prefix(here) if git else contextlib.nullcontext() as prefix:
        if prefix:
            given["JS_GIT_JAIL"] = prefix
        return expand_prompt(
            text,
            allow_code=allow_code,
            env=Values(given, paranoid.operator_environment()),
            variables=session_variables(cfg, variables),
            timeout_s=timeout_s,
            max_output_bytes=max_output_bytes,
            trace=trace,
            confinement=_confinement(text, parts, cfg, Values(given)),
        )


def expansion_input(spec: PromptSpec, cfg) -> tuple[str, tuple[PromptPart, ...]]:
    """Text and parts _expand_spec expands: source, or under --you-are the identity snippet plus
    option text."""
    options = current()
    if options.you_are is None:
        return spec.source, spec.parts
    text = snippets.render("model-identity", MODEL=cfg.model.rsplit("/", 1)[-1])
    parts = [PromptPart("snippet model-identity", text)]
    if options.you_are:
        text += '\n' + options.you_are
        parts.append(PromptPart("--you-are", options.you_are))
    if options.append_system_prompt:
        text += '\n\n' + '\n\n'.join(options.append_system_prompt)
        parts += [PromptPart("--append-system-prompt", item) for item in options.append_system_prompt]
    return text, tuple(parts)


def _expand_spec(spec: PromptSpec, cfg, *, trace: list | None = None) -> PromptSpec:
    text, parts = expansion_input(spec, cfg)
    return replace(spec, system=expand_agent_text(text, cfg, trace=trace, parts=parts))


def format_prompt_load_error(cfg, exc: Exception) -> str:
    """A missing prompt directory means no search path root holds the agent."""
    if isinstance(exc, FileNotFoundError) and isinstance(cfg.prompts_dir, Path) and not cfg.prompts_dir.is_dir():
        agents_dir = paths.global_agents_dir()
        agent_id = getattr(cfg, "agent_id", None)
        if agent_id:
            return msgs.NO_SUCH_AGENT.said(agent=agent_id, agents_dir=agents_dir, new_dir=agents_dir / paths.agent_path(agent_id))
    return msgs.of_error(exc)
