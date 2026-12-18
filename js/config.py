"""Runtime configuration. Read env once into a `Config` (see its docstring for
what frozen does and does not cover)."""

from __future__ import annotations

import hashlib
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from . import (
    archive as _archive,
    fset as _fset,
    login_defaults as _login_defaults,
    mcp_config,
    messages as msgs,
    model_metadata,
    paths as _paths,
    providers as _providers,
    routing as _routing,
    session_store as _session_store,
    setting_layers,
    settings as _settings,
    turn_settings as _turn_settings,
)
from .cli_options import current
from .paths import validate_agent_id as validate_agent_id


def _norm_effort(raw: str | None) -> str | None:
    """An effort value as it is sent: the word as typed, without surrounding
    whitespace. Unset or empty is None."""
    if raw is None:
        return None
    return raw.strip() or None


def _env_bool(raw: str) -> bool | None:
    value = raw.strip().lower()
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    return None


# Vision-capable model-name fragments the SDK registry does not cover (proxy-
# and ollama-served ids it has never heard of). Matched case-insensitively as substrings.
_VISION_NAME_HINTS = (
    "-vl", ":vl", "vl-", "vl:", "vision", "llava", "pixtral", "internvl",
    "minicpm-v", "minicpm5", "gemma3", "gemma-3", "gemma4", "gemma-4",
    "qwen2-vl", "qwen2.5-vl", "qwen3-vl", "glm-4v", "glm-4.5v",
    "claude", "gemini", "gpt-", "grok-", "muse-",
)
# Text/audio/image-generation variants that share a vision-family substring but take
# no image *input* — never enable image bytes for these.
_VISION_NAME_ANTI = (
    "coder", "codex", "-code", "embed", "rerank", "guard", "tts", "whisper", "-image",
    "gpt-oss", "realtime", "transcribe", "composer", "imagine",
)


def _vision_by_name(model: str) -> bool:
    name = model.lower()
    if any(anti in name for anti in _VISION_NAME_ANTI):
        return False
    return any(hint in name for hint in _VISION_NAME_HINTS)


# Models whose endpoint refused a request for carrying an image, this process.
_TEXT_ONLY_MODELS: set[str] = set()


def mark_text_only(model: str) -> None:
    """``model``'s endpoint refused images: send it none for the rest of the run."""
    _TEXT_ONLY_MODELS.add(model)


def vision_enabled_for_model(
    model: str, settings: dict | None = None, *,
    provider_id: str | None = None, base_url: str | None = None,
) -> bool:
    """Whether image bytes should be sent to ``model``, routed to
    ``provider_id`` at ``base_url``. First answer wins:

    1. The VISION setting. Resolved ``settings`` already include environment,
       CLI and live overrides; without a settings store, JS_VISION.
    2. A refusal of an image seen this run (`mark_text_only`): False.
    3. The route's own server, when it is one of the user's (a local server,
       an endpoint he named): what it reports about the model
       (`model_metadata.served_model`).
    4. models.dev input modalities, for the model id, then for each other
       name that server gives the model (vLLM's and Radiance's `root`, a
       model path). The catalog follows the model rather than its provider.
    5. Curated name hints, for ids nothing else knows.
    """
    if settings is None:
        explicit = _env_bool(os.environ.get("JS_VISION", ""))
    else:
        explicit = _settings.get_dotted(settings, ("VISION",))
    if isinstance(explicit, bool):
        return explicit
    if model in _TEXT_ONLY_MODELS:
        return False

    try:
        served = model_metadata.served_model(model, provider_id, base_url=base_url)
    except Exception:  # noqa: BLE001 - capability lookup is strictly best-effort
        served = model_metadata.ServedModel()
    if served.image_input is not None:
        return served.image_input
    names = (model, *served.names)
    for name in names:
        try:
            catalog = model_metadata.accepts_image_input(name)
        except Exception:  # noqa: BLE001 - capability lookup is strictly best-effort
            catalog = None
        if catalog is not None:
            return catalog
    return any(_vision_by_name(name) for name in names)


_CFG_SETTINGS = object()


def apply_route(cfg, route: _routing.ModelRoute, *, settings=_CFG_SETTINGS):
    """``cfg`` on ``route``: its model, provider id, base URL, API key and
    headers, and ``vision_enabled`` for the route's model under ``settings``
    (``cfg.settings`` when not given)."""
    if settings is _CFG_SETTINGS:
        settings = getattr(cfg, "settings", None)
    return replace(
        cfg,
        model=route.model,
        provider_id=route.provider_id,
        provider_base_url=route.base_url,
        provider_api_key=route.api_key,
        provider_headers=route.headers,
        vision_enabled=vision_enabled_for_model(
            route.model, settings, provider_id=route.provider_id, base_url=route.base_url),
    )


def _require_model() -> str:
    raise TypeError("Config requires a model")


@dataclass(frozen=True)
class Config(_turn_settings.ConfigSettings):
    """One run's configuration. The per-turn settings are fields of the
    ``ConfigSettings`` base, one per row of ``js.turn_settings.TURN_SETTINGS``.

    ``frozen=True`` only stops field reassignment: ``settings``,
    ``provider_headers`` and ``mcp`` are plain dicts that callers can and do
    change in place, so a Config is not hashable and not a snapshot.

    ``from_env`` builds the Config a js run uses from the config files, env and ~/.js.
    A program can build one in code instead: ``model`` is the one required
    argument, and every other field has a default. Built that way, the
    session file is os.devnull, so no session is written; ``agent_dir`` is
    the agent's cache directory (`paths.agent_cache_dir`), not created. ``prompts_dir`` is what the
    agent's prompt is assembled from: the agent's directories in
    ``prompt_roots`` (`paths.agent_dirs`), or with no roots its stock agent
    directory. The per-turn settings are the `defaults/settings.json` values unless
    ``settings`` holds them."""

    agent_id: str = field(default_factory=lambda: _settings.default_value("DEFAULT_AGENT"))
    agent_dir: Path = None  # type: ignore[assignment]  # None: the agent's cache directory
    model: str = field(default_factory=_require_model)
    provider_id: str | None = None       # explicit js provider id (e.g. "deepseek")
    provider_base_url: str | None = None # explicit provider base URL
    provider_api_key: str | None = None   # explicit provider API key
    reasoning_effort: str | None = None   # deepseek/o1 thinking: low|medium|high|minimal (None = provider default)
    debug_log: Path | None = None
    history_file: Path = field(default_factory=lambda: _paths.prompt_history_file())
    # Where this run's chats are filed and its session names looked up first:
    # the project's directory, a swarm run's, or a parent chat's agents/.
    sessions_dir: Path = field(default_factory=lambda: _session_store.project_folder(Path.cwd()))
    session_file: Path = field(default_factory=lambda: Path(os.devnull))
    prompts_dir: Path | tuple[Path, ...] = None  # type: ignore[assignment]  # None: found in prompt_roots
    provider_headers: dict[str, str] = field(default_factory=dict)
    explicit_model: bool = False  # MODEL was set by JS_MODEL or config (not the built-in default); gates --agent agent.yaml model
    explicit_provider: bool = False  # PROVIDER was set by config/env/CLI extras, not inferred from a model prefix
    invocation_model: bool = False  # MODEL was set by a JS_* env var or --extra, not a config file
    has_unscoped_api_key: bool = False  # settings["API_KEY"] was supplied without PROVIDER or BASE_URL
    vision_enabled: bool = False
    literal_model: bool = False  # cfg.model is the downstream id of the settled route
    settings: dict = field(default_factory=dict, compare=False)  # raw merged view, for the runtime
    jsrc_warnings: tuple[str, ...] = field(default=(), compare=False)
    prompt_roots: tuple[Path, ...] = field(default_factory=tuple, compare=False)
    agents_files: tuple[Path, ...] = field(default_factory=tuple, compare=False)
    project_dir: Path = field(default_factory=Path.cwd, compare=False)
    mcp: object | None = field(default=None, compare=False)  # immutable server definitions + active-agent policy
    # The layers js.login_defaults resolves its KEYS from, each holding only
    # the keys it sets. The server and model layers come from the login.
    layer_agent_default: dict = field(default_factory=dict, compare=False)
    # None: a Config not built by from_env, which has no layers to resolve.
    layer_jsrc: dict | None = field(default=None, compare=False)
    layer_agent: dict = field(default_factory=dict, compare=False)
    layer_env: dict = field(default_factory=dict, compare=False)
    layer_flag: dict = field(default_factory=dict, compare=False)
    layer_set: dict = field(default_factory=dict, compare=False)
    layer_resume: dict = field(default_factory=dict, compare=False)

    def __post_init__(self) -> None:
        if self.agent_dir is None:
            object.__setattr__(self, "agent_dir", _paths.agent_cache_dir(self.agent_id))
        if self.prompts_dir is None:
            object.__setattr__(self, "prompts_dir", _paths.agent_dirs(self.agent_id, self.prompt_roots)
                               if self.prompt_roots else _paths.defaults_dir() / "agents" / _paths.agent_path(self.agent_id))
        # A key that is not a setting (an old name such as retry_attempts)
        # would be read by nothing; refuse it as `set` does.
        unknown = _unknown_setting_keys(self.settings)
        if unknown:
            raise ValueError(msgs.UNKNOWN_SETTING.said(key=", ".join(unknown)))


    @property
    def unscoped_api_key(self) -> str | None:
        """The generic API_KEY available to an explicit model choice."""
        return self.settings.get("API_KEY") if self.has_unscoped_api_key else None


# A settings store holds each setting under its name. A flat name's value is
# what the setting takes (a map setting's contents are free); a dotted display
# setting sits in its section's dict, which holds nothing else.
_FLAT_SETTINGS = frozenset(spec.key for spec in _settings.REGISTRY if len(spec.path) == 1)
_SECTION_KEYS: dict[str, frozenset[str]] = {}
for _spec in _settings.REGISTRY:
    if len(_spec.path) == 2:
        _SECTION_KEYS[_spec.path[0]] = _SECTION_KEYS.get(_spec.path[0], frozenset()) | {_spec.path[1]}


def _unknown_setting_keys(store: dict) -> list[str]:
    """The keys of ``store`` that are not settings, as dotted names."""
    unknown: list[str] = []
    for key, value in store.items():
        if key in _FLAT_SETTINGS:
            continue
        if key in _SECTION_KEYS and isinstance(value, dict):
            unknown += [f"{key}.{child}" for child in value if child not in _SECTION_KEYS[key]]
        else:
            unknown.append(str(key))
    return sorted(unknown)


# The chat kind of each start mode a run records (`session_catalog.session_leases`).
_MODE_KINDS = {"-p": "prompt", "pipe": "pipe", "repl": "repl", "commit": "prompt", "bench": "bench"}


def chat_kind_for(mode: str | None) -> str:
    """The kind a new chat started in ``mode`` is named for; `prompt` when
    the mode is not known."""
    return _MODE_KINDS.get(mode or "", "prompt")


def events_log(session_file: Path, agent_id: str) -> Path:
    """Where DEBUG_LOG records every internal event: the chat's
    `events.jsonl`, or for a run that saves no chat
    `var/log/<agent>/events.jsonl`."""
    if Path(session_file) == Path(os.devnull):
        return _paths.logs_root() / _paths.agent_slug(agent_id) / _paths.EVENTS_LOG
    return _session_store.chat_of(Path(session_file)) / _paths.EVENTS_LOG


def _reserve_session(agent_dir: Path, sessions_dir: Path, kind: str) -> Path:
    path = _session_store.claim(sessions_dir, kind)
    _session_store.write_latest(agent_dir, path)
    return path


def derive_session_name(agent_id: str, cwd: Path, caller_key: str) -> str:
    """Derive a stable, opaque session name scoped to an agent and directory."""
    digest = hashlib.sha256()
    for value in (agent_id, str(Path(cwd).expanduser().resolve(strict=False)), caller_key):
        encoded = value.encode("utf-8")
        digest.update(len(encoded).to_bytes(8, "big"))
        digest.update(encoded)
    return f"derived-{digest.hexdigest()}"


def _relative_session_path(session: str) -> Path:
    """The chat path a session name names, exactly as given: a chat's name,
    or the path of an existing chat under its project's directory
    (`repl-…/agents/explore-01`). Each component must be a name a chat can
    have (`session_store.check_name`)."""
    if session.startswith("/"):
        raise ValueError(msgs.SESSION_NAME_ABSOLUTE.said(session=session))
    for component in session.split("/"):
        why = _session_store.name_problem(component)
        if why is not None:
            raise ValueError(msgs.SESSION_NAME_REFUSED.said(session=session, why=why))
    return Path(session)


def _existing_tail_match(root: Path, relative_path: Path, resolved_root: Path, first: int = 1) -> Path | None:
    """Find an existing chat named by the trailing components of *relative_path*.

    `<chat>`, `<project>/<chat>` and a whole pasted
    `~/.js/var/sessions/<project>/<chat>/session.jsonl` all name one chat, because
    that is how the flag reads to anyone pasting a path back out of `--list`.
    Without this, the leading components are taken literally and mkdir'd, so the
    paste silently opens an empty session instead of the one it names.

    Only ever resolves to a file that already exists; never creates."""
    parts = relative_path.parts
    for start in range(first, len(parts)):
        candidate = root.joinpath(*parts[start:], _session_store.SESSION_FILE)
        if not _archive.exists(candidate):
            continue
        if not _resolved(candidate).is_relative_to(resolved_root):
            continue
        return candidate
    return None


def _resolved(session_file: Path) -> Path:
    """`session_file` with symlinks resolved; a rotated one by its live
    directory, which still exists or is made again on restore."""
    if session_file.is_file():
        return session_file.resolve(strict=True)
    return session_file.parent.resolve(strict=False) / session_file.name


def resolve_session_file(sessions_dir: Path, session: str, *, create: bool = False,
                         start: Path | None = None) -> Path:
    """Resolve a session name to its file, optionally creating it in `sessions_dir`.

    `sessions_dir` is the project's folder and ``start`` (default: here) the
    directory the run started in. An existing session is looked up in the
    project's folder first, then in ``start``'s own folder, then in every
    folder (`js.session_store.find`); a name that more than one other folder
    holds is refused. A new session is only ever created in `sessions_dir`.
    A rotated session (`js rotate`) is found like a live one and restored
    to its live path before it is returned."""
    session_file = locate_session_file(sessions_dir, session, create=create, start=start)
    _session_store.restore_rotated(session_file)
    return session_file


def locate_session_file(sessions_dir: Path, session: str, *, create: bool = False,
                        start: Path | None = None) -> Path:
    """`resolve_session_file` without the restore: a rotated session's live
    path, its bytes still in the archive."""
    raw_path = Path(session).expanduser()
    root = _paths.sessions_root()
    resolved_root = root.resolve(strict=False)
    resolved_sessions_dir = sessions_dir.resolve(strict=False)

    # A chat's compaction log is no chat: the error names the chat's record.
    if raw_path.parent.name == _paths.COMPACTIONS_DIR and raw_path.is_file():
        chat_file = raw_path.resolve().parent.parent / _session_store.SESSION_FILE
        raise ValueError(msgs.CONFIG_SESSION_IS_COMPACTION_LOG.format(session=session, chat=chat_file))
    # An existing absolute path to any chat, its directory or its record, is
    # accepted as it is. New sessions, however, can only be named with
    # relative paths.
    if raw_path.is_absolute():
        if raw_path.name != _session_store.SESSION_FILE:
            raw_path = raw_path / _session_store.SESSION_FILE
        if not _archive.exists(raw_path):
            raise ValueError(msgs.CONFIG_SESSION_PATH_MUST_BE_AN_EXISTING_JSONL.format(session=session))
        resolved_path = _resolved(raw_path)
        if not resolved_path.is_relative_to(resolved_root):
            raise ValueError(msgs.CONFIG_SESSION_PATH_MUST_BE_INSIDE.format(root=root, session=session))
        return raw_path

    relative_path = _relative_session_path(session)
    chat = sessions_dir / relative_path
    concrete_path = chat / _session_store.SESSION_FILE
    resolved_path = chat.resolve(strict=False)
    if not resolved_path.is_relative_to(resolved_sessions_dir):
        raise ValueError(msgs.CONFIG_SESSION_PATH_MUST_BE_INSIDE.format(root=sessions_dir, session=session))

    if concrete_path.exists() or _archive.exists(concrete_path):
        if not _archive.exists(concrete_path):
            raise ValueError(msgs.CONFIG_SESSION_PATH_MUST_BE_A_JSONL_FILE.format(session=session))
        return concrete_path

    found = (
        _existing_tail_match(sessions_dir, relative_path, resolved_sessions_dir)
        or _existing_tail_match(root, relative_path, resolved_root, first=0)
        or _session_store.find(session, relative_path, sessions_dir, Path.cwd() if start is None else start)
    )
    if found is not None:
        return found

    # A generated name is only ever js's own: one that matches nothing is a
    # lookup that missed, not a new name.
    if not create or _session_store.is_generated(relative_path.name):
        raise ValueError(msgs.CONFIG_SESSION_MUST_IDENTIFY_AN_EXISTING_JSONL_FILE.format(session=session))
    if len(relative_path.parts) != 1:
        raise ValueError(msgs.SESSION_NAME_NESTED.said(session=session))

    _session_store.hold_home_for(sessions_dir)
    sessions_dir.mkdir(parents=True, exist_ok=True)
    parent = sessions_dir
    for component in relative_path.parts:
        parent /= component
        try:
            parent.mkdir()
        except FileExistsError:
            if not parent.is_dir():
                raise ValueError(msgs.CONFIG_SESSION_PARENT_MUST_BE_A_DIRECTORY.format(session=session)) from None
        if not parent.resolve(strict=True).is_relative_to(resolved_sessions_dir):
            raise ValueError(msgs.CONFIG_SESSION_PATH_MUST_BE_INSIDE.format(root=sessions_dir, session=session))
    try:
        with concrete_path.open("x", encoding="utf-8"):
            pass
    except FileExistsError:
        if not concrete_path.is_file() or not concrete_path.resolve(strict=True).is_relative_to(resolved_sessions_dir):
            raise ValueError(msgs.CONFIG_SESSION_PATH_MUST_BE_A_JSONL_FILE_307.format(sessions_dir=sessions_dir, session=session)) from None
    return concrete_path


@dataclass(frozen=True)
class InvocationSources:
    """What a command line adds to the settings a run loads: ``extras`` from
    --extra and the flags turned into it, ``presets`` from --preset (one name
    each, in order), and the --no-local-config / --no-global-config switches."""

    extras: tuple[str, ...] = ()
    presets: tuple[str, ...] = ()
    ignore_local_config: bool = False
    ignore_global_config: bool = False
    explicit_endpoint: bool = False


def _preset_config_paths(sources: InvocationSources, project_dir: Path) -> list[Path]:
    """Resolve ``--preset foo,bar`` to each layer's ``settings.foo.json`` and
    ``jsrc.foo``, then ``settings.bar.json`` and ``jsrc.bar``, in order.

    Each preset name layers on top of the base config files like another
    layer; later presets win over earlier ones, and each project
    ``.js/settings.<name>.json`` and ``.js/jsrc.<name>`` from the root down
    wins over the home's and the ones above it. Missing files are simply
    skipped by the loader, so an unused preset is a no-op (the CLI warns when
    a name matches nothing)."""
    paths: list[Path] = []
    for raw in sources.presets:
        name = raw.strip()
        if not name:
            continue
        directories = []
        if not sources.ignore_global_config and _paths.uses_home(project_dir):
            directories.append(_paths.home())
        if not sources.ignore_local_config:
            directories.extend(_paths.project_dirs(project_dir))
        for directory in directories:
            paths.extend((directory / f"settings.{name}.json", directory / f"jsrc.{name}"))
    return paths


# This process's command line. The CLI records it once (`set_invocation`);
# `run_settings` loads with it.
_invocation = InvocationSources()


def set_invocation(sources: InvocationSources) -> None:
    global _invocation
    _invocation = sources


def run_settings(cwd: Path | None = None, *, sources: InvocationSources | None = None,
                 held: bool = False) -> dict:
    """The settings a run started in ``cwd`` (default: here) loads: every
    config layer, the environment and the command line ``sources`` (default:
    this process's). ``held`` leaves the live /fset entries as they are."""
    sources = _invocation if sources is None else sources
    paths = config_files((cwd or Path.cwd()).resolve(strict=False), sources)
    if held:
        with _fset.held():
            return setting_layers.collect_settings(config_paths=paths, extras=sources.extras)
    return setting_layers.collect_settings(config_paths=paths, extras=sources.extras)


def config_files(project_dir: Path, sources: InvocationSources = InvocationSources()) -> list[Path]:
    """The config files a run loads, lowest layer first, each once: the
    home's settings.json and jsrc, then each project `.js/` from the root
    down to ``project_dir`` (`paths.project_dirs`), its settings.json, jsrc,
    settings.local.json and jsrc.local; then the presets. A layer's jsrc
    runs over its settings file."""
    paths: list[Path] = []
    if not sources.ignore_global_config and _paths.uses_home(project_dir):
        paths.extend(_paths.home_config_files())
    if not sources.ignore_local_config:
        for directory in _paths.project_dirs(project_dir):
            paths.extend((directory / "settings.json", directory / "jsrc",
                          directory / "settings.local.json", directory / "jsrc.local"))
    # Presets layer on top of the base config files (still below env / --extra).
    paths.extend(_preset_config_paths(sources, project_dir))
    return list(dict.fromkeys(paths))


def _instruction_choices(entry: Any) -> tuple[str, ...]:
    """One PROJECT_INSTRUCTION_FILES entry as the names it tries, first
    present wins: a name, or a list of names."""
    if isinstance(entry, str):
        return (entry,)
    if isinstance(entry, list) and entry and all(isinstance(name, str) for name in entry):
        return tuple(entry)
    raise ValueError(f"PROJECT_INSTRUCTION_FILES entry must be a name or a list of names: {entry!r}")


def instruction_files_for(project_dir: Path, setup_names: list[str], project_names: list) -> tuple[Path, ...]:
    """The instruction files a run started in ``project_dir`` reads, lowest
    layer first. The home reads ``setup_names`` (GLOBAL_INSTRUCTION_FILES).
    Then, for each directory from the project root down to ``project_dir``:
    its `.js/` reads ``setup_names`` too, and the directory itself reads each
    ``project_names`` entry (PROJECT_INSTRUCTION_FILES), the first present
    name of the entry. Nothing above the root is read; outside a repository
    the chain starts at the farthest `.js/` below `$HOME` (`paths.project_chain`),
    and with none only the home is. Under isolation to a project `.js/` the
    home reads nothing."""
    found = [_paths.home() / name for name in setup_names] if _paths.uses_home(project_dir) else []
    setup = {directory.parent: directory for directory in _paths.project_dirs(project_dir)}
    choices = [_instruction_choices(entry) for entry in project_names]
    for directory in _paths.project_chain(project_dir):
        if directory in setup:
            found.extend(setup[directory] / name for name in setup_names)
        for names in choices:
            found.extend(next(((directory / name,) for name in names if (directory / name).is_file()), ()))
    return tuple(dict.fromkeys(path for path in found if path.is_file()))


def agent_from_settings(settings: dict, agent_id: str | None = None) -> str:
    """The agent a run uses: ``agent_id`` (from --agent or --commit) when
    given, else the ``DEFAULT_AGENT`` setting from ``settings``."""
    return validate_agent_id(agent_id or _settings.knob(settings, "DEFAULT_AGENT"))


def resolve_agent_id(
    agent_id: str | None = None,
    *,
    sources: InvocationSources = InvocationSources(),
) -> str:
    """The agent `from_env` picks for the same arguments, without building a
    Config: ``agent_id`` beats env JS_DEFAULT_AGENT, which beats the config layers."""
    return agent_from_settings(run_settings(sources=sources), agent_id)


def _set_by_invocation(key: str, env: Mapping[str, str], extras: tuple[str, ...]) -> bool:
    """True when a JS_* env var or a --extra argument sets ``key`` for this run."""
    spec = _settings.SPEC_BY_KEY[key]
    if any(name in env for name in _settings.env_names_for(spec)):
        return True
    return any(tuple(setting_layers.parse_extra_arg(arg)[0]) == tuple(spec.path) for arg in extras)


@dataclass(frozen=True)
class ConfigAssembly:
    """Dependencies used to assemble a Config from the invocation layers."""

    prompt_roots: tuple[Path, ...] | None = None
    collect: Callable | None = None
    set_banner: Callable | None = None
    bind_formats: Callable | None = None
    resolve_route: Callable | None = None
    missing_login: Callable | None = None
    prompts_dir: tuple[Path, ...] | None = None


def from_env(
    *,
    save_session: bool = True,
    sources: InvocationSources = InvocationSources(),
    agent_id: str | None = None,
    session: str | None = None,
    inherit_session: bool = True,
    cwd: Path | None = None,
    assembly: ConfigAssembly | None = None,
    chat_kind: str | None = None,
    sessions_dir: Path | None = None,
) -> Config:
    """Read the config files + env + CLI extras once, populate everything explicitly.

    A saved run with no session name claims a new chat of ``chat_kind``
    (default: the kind of the start mode, `chat_kind_for`) in
    ``sessions_dir`` (default: the project's directory), where a session name
    is also looked for first. ``inherit_session`` uses ``JS_SESSION`` when no
    session argument is supplied.

    Provider/model resolution is centralized here:

    - `JS_MODEL=known-provider/model` selects that provider and strips only the
      known provider prefix when no explicit provider is configured, or when the
      prefix names the same configured provider.
    - Unknown slashy model ids pass through unchanged.
    - `JS_PROVIDER`, `JS_BASE_URL`, and `JS_API_KEY` are the override knobs.
    - Provider-specific env vars are scanned so a fresh shell with
      `DEEPSEEK_API_KEY` works without `js --login`.
    """
    assembly = assembly or ConfigAssembly()
    collect = setting_layers.collect_settings if assembly.collect is None else assembly.collect
    set_banner = msgs.set_banner if assembly.set_banner is None else assembly.set_banner
    bind_formats = _fset.bind_settings if assembly.bind_formats is None else assembly.bind_formats
    resolve_route = _routing.resolve_model_route if assembly.resolve_route is None else assembly.resolve_route
    env = os.environ
    project_dir = (cwd or Path.cwd()).resolve(strict=False)
    config_paths = config_files(project_dir, sources)

    jsrc_settings = collect(
        config_paths=config_paths,
        env={},
        extras=None,
    )
    jsrc_warnings: list[str] = []
    js_root_settings = collect(
        config_paths=config_paths,
        extras=sources.extras,
        warnings=jsrc_warnings,
    )
    agent_id = agent_from_settings(js_root_settings, agent_id)
    set_banner(str(_settings.knob(js_root_settings, "BANNER")))
    default_model = _settings.default_value("MODEL")

    model_metadata.bind_settings(js_root_settings)
    raw_model = _settings.get_dotted(js_root_settings, ("MODEL",)) or default_model
    # Any env name that feeds MODEL makes the model invocation-explicit.
    invocation_explicit_model = any(
        env.get(name) for name in _settings.env_names_for(_settings.SPEC_BY_KEY["MODEL"]))
    explicit_model = _set_by_invocation("MODEL", env, sources.extras) or raw_model != default_model
    _cfg_provider_id = _settings.get_dotted(js_root_settings, ("PROVIDER",))
    explicit_provider = _cfg_provider_id is not None
    _cfg_base_url = _settings.get_dotted(js_root_settings, ("BASE_URL",))
    _cfg_api_key = _settings.get_dotted(js_root_settings, ("API_KEY",))
    has_unscoped_api_key = bool(_cfg_api_key) and not explicit_provider and not _cfg_base_url
    try:
        route = resolve_route(
            raw_model,
            configured_provider_id=_cfg_provider_id,
            configured_base_url=_cfg_base_url,
            configured_api_key=_cfg_api_key,
            unscoped_api_key=_cfg_api_key if has_unscoped_api_key else None,
            env=env,
            explicit_model=explicit_model,
            prefix_overrides_provider=invocation_explicit_model and not explicit_provider,
            parse_prefix=not sources.explicit_endpoint,
        )
    except _routing.ProviderNotLoggedInError as exc:
        if assembly.missing_login is not None:
            route = assembly.missing_login(exc, raw_model)
        elif invocation_explicit_model:
            raise
        # The base/default model names a provider the operator never logged into.
        # Don't fail config-build: a -m override, an agent `model:`, or a later
        # /model may replace it, and a plain run surfaces the friendly
        # not-logged-in error at the model boundary (model_client). Carry NO
        # provider so nothing farms the vendor's env keys in the meantime.
        else:
            route = _routing.ModelRoute(
                model=raw_model,
                provider_id=None,
                base_url=_cfg_base_url,
                api_key=_cfg_api_key,
            )
    model = route.model
    provider_id = route.provider_id
    provider_base_url = route.base_url
    provider_api_key = route.api_key
    provider_headers = route.headers
    provider_def = _providers.get_provider(provider_id)

    # The layers js.login_defaults resolves the login-default settings from.

    layer_jsrc = _login_defaults.session_values(jsrc_settings)
    layer_env = _login_defaults.env_layer(env)
    layer_flag = _login_defaults.flag_layer(sources.extras)

    reasoning_effort = _settings.get_dotted(js_root_settings, ("EFFORT",))
    if reasoning_effort is None and provider_def is not None and provider_def.reasoning_effort:
        reasoning_effort = provider_def.default_effort(js_root_settings)

    runtime_debug = bool(_settings.knob(js_root_settings, "DEBUG_LOG"))

    options = current()
    mcp = None if options.skips_mcp else mcp_config.resolve(js_root_settings)

    # Sessions are filed by the project js started in; what belongs to the
    # agent across directories (its latest session) is in its cache directory,
    # made when something is written there. The REPL's prompt history is one
    # file for every agent.
    sessions_dir = _session_store.project_folder(project_dir) if sessions_dir is None else Path(sessions_dir)
    state_dir = _paths.agent_cache_dir(agent_id)
    history_setting = _settings.knob(js_root_settings, "HISTORY_FILE")
    history_file = Path(history_setting).expanduser() if history_setting else _paths.prompt_history_file()

    session_name = session
    if session_name is None and inherit_session:
        session_name = env.get("JS_SESSION")
    if session_name is not None:
        session_file = resolve_session_file(sessions_dir, session_name, create=save_session, start=project_dir)
        if save_session:
            _session_store.write_latest(state_dir, session_file)
    elif save_session:
        if chat_kind is None:
            from .session_catalog import session_leases

            chat_kind = chat_kind_for((getattr(session_leases, "start", None) or {}).get("mode"))
        session_file = _reserve_session(state_dir, sessions_dir, chat_kind)
    else:
        session_file = Path(os.devnull)
    log_session = session_file if save_session else Path(os.devnull)
    debug = events_log(log_session, agent_id) if runtime_debug else None

    instruction_files = (() if options.skips_agents_md else instruction_files_for(
        project_dir,
        _settings.knob(js_root_settings, "GLOBAL_INSTRUCTION_FILES"),
        _settings.knob(js_root_settings, "PROJECT_INSTRUCTION_FILES")))
    bind_formats(js_root_settings)

    prompt_roots = assembly.prompt_roots if assembly.prompt_roots is not None else _paths.agent_roots(project_dir)

    return _login_defaults.for_turn(Config(
        agent_id=agent_id,
        agent_dir=state_dir,
        model=model,
        provider_id=provider_id,
        provider_base_url=provider_base_url,
        provider_api_key=provider_api_key,
        provider_headers=provider_headers,
        reasoning_effort=_norm_effort(reasoning_effort),
        debug_log=debug,
        jsrc_warnings=tuple(jsrc_warnings),
        sessions_dir=sessions_dir,
        session_file=session_file,
        history_file=history_file,
        vision_enabled=vision_enabled_for_model(
            model, js_root_settings, provider_id=provider_id, base_url=provider_base_url),
        literal_model=sources.explicit_endpoint,
        settings=js_root_settings,
        prompt_roots=prompt_roots,
        prompts_dir=assembly.prompts_dir,
        agents_files=instruction_files,
        project_dir=project_dir,
        mcp=mcp,
        explicit_model=explicit_model,
        explicit_provider=explicit_provider,
        invocation_model=_set_by_invocation("MODEL", env, sources.extras),
        has_unscoped_api_key=has_unscoped_api_key,
        layer_jsrc=layer_jsrc,
        layer_env=layer_env,
        layer_flag=layer_flag,
        **_turn_settings.project(js_root_settings),
    ))
