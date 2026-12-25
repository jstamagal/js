"""Runtime configuration. Read env once into a `Config` (see its docstring for
what frozen does and does not cover)."""

from __future__ import annotations

import contextlib
import copy
import hashlib
import os
from collections.abc import Iterable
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
    model_roles,
    paths as _paths,
    routing as _routing,
    session_store as _session_store,
    setting_layers,
    setting_values as _setting_values,
    settings as _settings,
    turn_settings as _turn_settings,
)
from .cli_options import current
from .paths import validate_agent_id as validate_agent_id


def _norm_effort(raw: str | None) -> str | None:
    """An effort value as it is sent: the word as typed, without surrounding
    whitespace. Unset or empty is None."""
    return (raw or "").strip() or None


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
    return any(hint in name for hint in _VISION_NAME_HINTS) and not any(anti in name for anti in _VISION_NAME_ANTI)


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
        explicit = _setting_values.parse_bool(os.environ.get("JS_VISION", ""))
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


def apply_route(cfg, route: _routing.ModelRoute, *, settings=_CFG_SETTINGS, asks: tuple[_routing.Ask, ...] = ()):
    """``cfg`` on ``route``: its model, provider id, base URL, API key and
    headers, and ``vision_enabled`` for the route's model under ``settings``
    (``cfg.settings`` when not given). ``asks`` are the asks it came from;
    without them a later ask starts from the route itself. The effort of the
    role it runs on is the "role" layer where the settings or an agent.yaml
    named the role, and the "asked" layer where the run or the chat did
    (`login_defaults.LAYERS`)."""
    if settings is _CFG_SETTINGS:
        settings = getattr(cfg, "settings", None)
    effort = {"EFFORT": route.pick.effort} if route.pick is not None and route.pick.effort else {}
    source = route.sources.get("MODEL", "")
    standing = source == _routing.CONFIG or source.startswith(_routing.AGENT)
    if effort and cfg.layer_jsrc is None:
        cfg = cfg.changed(reasoning_effort=route.pick.effort)
    return cfg.changed(
        model=route.model,
        provider_id=route.provider_id,
        provider_base_url=route.base_url,
        provider_api_key=route.api_key,
        provider_headers=route.headers,
        vision_enabled=vision_enabled_for_model(
            route.model, settings, provider_id=route.provider_id, base_url=route.base_url),
        asks=asks,
        pick=route.pick,
        short=route.short,
        layer_role=effort if standing else {},
        layer_asked={} if standing else effort,
    )


def asked(cfg, *asks: _routing.Ask):
    """``cfg`` on the route its own asks and then ``asks`` lead to
    (`routing.resolve`). Raises `routing.ProviderNotLoggedInError`."""
    every = (*_routing.asks_of(cfg), *asks)
    return apply_route(cfg, _routing.require(_routing.resolve(every, fetch=True)), asks=every)


def looked_up(cfg):
    """``cfg`` as it is, or, on a short name that a model list not read yet
    could change, on what it means once that is read."""
    asks = _routing.asks_of(cfg)
    if not _routing.resolve(asks).unread:
        return cfg
    return apply_route(cfg, _routing.resolve(asks, fetch=True), asks=asks)


def on_live_entry(cfg):
    """``cfg`` on the entry its role runs on now: itself, unless a request to
    its entry has failed for good since it was made. Raises
    `routing.ProviderNotLoggedInError` for a role with no model to run on."""
    pick = getattr(cfg, "pick", None)
    if pick is None or (pick.entry and model_roles.why_failed(pick.role, pick.entry) is None):
        return cfg
    return _moved(cfg, _routing.require(_routing.resolve(_routing.asks_of(cfg))))


def after_failure(cfg, error: BaseException):
    """``cfg`` on the next entry of its role, after a request to the one it is
    on failed for good with ``error``; None when there is none."""
    pick = getattr(cfg, "pick", None)
    if pick is None or (route := _routing.after_failure(_routing.asks_of(cfg), pick, error)) is None:
        return None
    return _moved(cfg, route)


def _moved(cfg, route: _routing.ModelRoute):
    """``cfg`` on another entry of its role, at the effort it had."""
    return _login_defaults.for_turn(replace(
        apply_route(cfg, route, asks=cfg.asks),
        reasoning_effort=cfg.reasoning_effort, layer_role=cfg.layer_role, layer_asked=cfg.layer_asked))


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
    history_file: Path = field(default_factory=lambda: _paths.prompt_history_file())
    # Where this run's chats are filed and its session names looked up first:
    # the project's directory, a swarm run's, or a parent chat's agents/.
    sessions_dir: Path = field(default_factory=lambda: _session_store.project_folder(Path.cwd()))
    session_file: Path = field(default_factory=lambda: Path(os.devnull))
    prompts_dir: Path | tuple[Path, ...] = None  # type: ignore[assignment]  # None: found in prompt_roots
    provider_headers: dict[str, str] = field(default_factory=dict)
    # What the route fields above were resolved from (`routing.resolve`), in order.
    asks: tuple[_routing.Ask, ...] = ()
    # The role entry the route is on; None for a model named itself.
    pick: model_roles.Pick | None = None
    # The short name `model` was asked for by, like `opus`.
    short: str | None = None
    vision_enabled: bool = False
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
    layer_role: dict = field(default_factory=dict, compare=False)
    layer_agent: dict = field(default_factory=dict, compare=False)
    # None in a run that no open chat started.
    layer_chat: dict | None = field(default=None, compare=False)
    layer_asked: dict = field(default_factory=dict, compare=False)
    layer_env: dict = field(default_factory=dict, compare=False)
    layer_flag: dict = field(default_factory=dict, compare=False)
    layer_set: dict = field(default_factory=dict, compare=False)
    layer_resume: dict = field(default_factory=dict, compare=False)

    def __post_init__(self) -> None:
        if self.agent_dir is None:
            object.__setattr__(self, "agent_dir", _paths.agent_cache_dir(self.agent_id))
        if self.prompts_dir is None:
            object.__setattr__(self, "prompts_dir", _paths.agent_dirs(self.agent_id, self.prompt_roots)
                               if self.prompt_roots else _paths.stock_agents_dir() / _paths.agent_path(self.agent_id))
        # A key that is not a setting (an old name such as retry_attempts)
        # would be read by nothing; refuse it as `set` does.
        if unknown := self.settings.keys() - _settings.SPEC_BY_KEY.keys():
            raise ValueError(msgs.UNKNOWN_SETTING.said(key=", ".join(sorted(map(str, unknown)))))

    def changed(self, **changes: Any) -> Config:
        """`dataclasses.replace`, with the hundred fields that stay taken over in one step."""
        if unknown := changes.keys() - vars(self).keys():
            raise TypeError(f"Config has no field {', '.join(sorted(unknown))}")
        new = object.__new__(type(self))
        vars(new).update(vars(self), **changes)
        new.__post_init__()
        return new


# The chat kind of each start mode a run records (`session_catalog.session_leases`).
_MODE_KINDS = {"-p": "prompt", "pipe": "pipe", "repl": "repl", "commit": "prompt", "bench": "bench"}


def chat_kind_for(mode: str | None) -> str:
    """The kind a new chat started in ``mode`` is named for; `prompt` when
    the mode is not known."""
    return _MODE_KINDS.get(mode or "", "prompt")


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
    candidates = (root.joinpath(*parts[start:], _session_store.SESSION_FILE) for start in range(first, len(parts)))
    return next((path for path in candidates if _archive.exists(path) and _resolved(path).is_relative_to(resolved_root)),
                None)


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

    sessions_dir.mkdir(parents=True, exist_ok=True)
    try:
        chat.mkdir()
    except FileExistsError:
        if not chat.is_dir():
            raise ValueError(msgs.CONFIG_SESSION_PARENT_MUST_BE_A_DIRECTORY.format(session=session)) from None
    if not chat.resolve(strict=True).is_relative_to(resolved_sessions_dir):
        raise ValueError(msgs.CONFIG_SESSION_PATH_MUST_BE_INSIDE.format(root=sessions_dir, session=session))
    try:
        concrete_path.touch(exist_ok=False)
    except FileExistsError:
        if not concrete_path.is_file() or not concrete_path.resolve(strict=True).is_relative_to(resolved_sessions_dir):
            raise ValueError(msgs.CONFIG_SESSION_PATH_MUST_BE_A_JSONL_FILE_307.format(sessions_dir=sessions_dir, session=session)) from None
    return concrete_path


@dataclass(frozen=True)
class OpenChat:
    """The chat a command was typed in, as the run that command starts has it
    (`js.repl_child`): ``asks`` lead to its model and endpoint, ``settings``
    are its live ones, and ``layer`` holds its login-default settings
    (`login_defaults.chat_layer`). ``presets``, ``ignore_local_config``,
    ``ignore_global_config`` and ``isolate`` are the options its js was started
    with, and ``jail`` is the DIR of its jail with what `/jail add` gave it."""

    asks: tuple[_routing.Ask, ...]
    settings: dict
    layer: dict
    presets: tuple[str, ...] = ()
    ignore_local_config: bool = False
    ignore_global_config: bool = False
    isolate: bool | None = None
    jail: tuple[str, tuple[str, ...]] | None = None


@dataclass(frozen=True)
class InvocationSources:
    """What a command line adds to the settings a run loads: ``extras`` from
    --extra and the flags turned into it, ``presets`` from --preset (one name
    each, in order), and the --no-local-config / --no-global-config switches.
    ``chat`` is the open chat a run typed in the REPL starts from: its settings
    and its route stand under what the command line names, in place of the
    config files'."""

    extras: tuple[str, ...] = ()
    presets: tuple[str, ...] = ()
    ignore_local_config: bool = False
    ignore_global_config: bool = False
    explicit_endpoint: bool = False
    chat: OpenChat | None = None


def _preset_config_paths(sources: InvocationSources, project_dir: Path) -> list[Path]:
    """Resolve ``--preset foo,bar`` to each layer's ``settings.foo.json`` and
    ``jsrc.foo``, then ``settings.bar.json`` and ``jsrc.bar``, in order.

    Each preset name layers on top of the base config files like another
    layer; later presets win over earlier ones, and each project
    ``.js/settings.<name>.json`` and ``.js/jsrc.<name>`` from the root down
    wins over the home's and the ones above it. Missing files are simply
    skipped by the loader, so an unused preset is a no-op (the CLI warns when
    a name matches nothing)."""
    names = [name for raw in sources.presets if (name := raw.strip())]
    if not names:
        return []
    reads_home, _chain, dirs = _paths.setup_scopes(project_dir)
    directories = [*((_paths.home(),) if reads_home and not sources.ignore_global_config else ()),
                   *(() if sources.ignore_local_config else dirs)]
    return [directory / file for name in names for directory in directories
            for file in (f"settings.{name}.json", f"jsrc.{name}")]


# This process's command line. The CLI records it once (`set_invocation`);
# `run_settings` loads with it.
_invocation = InvocationSources()


def set_invocation(sources: InvocationSources) -> None:
    global _invocation
    _invocation = sources


def invocation() -> InvocationSources:
    return _invocation


def run_settings(cwd: Path | None = None, *, sources: InvocationSources | None = None,
                 held: bool = False) -> dict:
    """The settings a run started in ``cwd`` (default: here) loads: every
    config layer, the environment and the command line ``sources`` (default:
    this process's). ``held`` leaves the live /fset entries as they are."""
    return _loaded(cwd, _invocation if sources is None else sources, held)[0]


def run_asks(sources: InvocationSources = InvocationSources()) -> tuple[dict, tuple[_routing.Ask, ...]]:
    """`run_settings`, and what they ask of the route."""
    layers: list[setting_layers.RouteLayer] = []
    settings, asks = _loaded(None, sources, False, layers)
    return settings, asks or configured_asks(layers, settings, explicit_endpoint=sources.explicit_endpoint)


def _loaded(cwd: Path | None, sources: InvocationSources, held: bool,
            layers: list[setting_layers.RouteLayer] | None = None) -> tuple[dict, tuple[_routing.Ask, ...]]:
    project_dir = (cwd or Path.cwd()).resolve(strict=False)
    with _fset.held() if held else contextlib.nullcontext():
        found = setting_layers.collect_settings(
            config_paths=config_files(project_dir, sources), extras=sources.extras, layers=layers)
        return (found, ()) if sources.chat is None else over_chat(sources, project_dir)[:2]


def over_chat(sources: InvocationSources, project_dir: Path) -> tuple[dict, tuple[_routing.Ask, ...], dict]:
    """The settings, the asks and the login-default layer of a run started
    from ``sources.chat``: the chat's, under what the command line names in a
    --preset of its own, -u, --extra and the flags turned into it."""
    chat = sources.chat
    settings = copy.deepcopy(chat.settings)
    # Taken out, so that what stands there afterwards is the command line's.
    ours = {key: settings.pop(key, None) for key in (*_routing.FIELDS, *_login_defaults.KEYS)}
    own_presets = replace(sources, presets=sources.presets[len(chat.presets):])
    layers: list[setting_layers.RouteLayer] = []
    setting_layers.load_config_files(_preset_config_paths(own_presets, project_dir), settings, layers=layers)
    with setting_layers.recorded_layer(settings, layers, _routing.FLAG):
        setting_layers.apply_cli_extras(settings, sources.extras)
    typed = [replace(ask, source=_routing.TYPED) for ask in _asks(layers, sources.explicit_endpoint)]
    if typed:
        typed[0] = replace(typed[0], stand_in=_settings.knob(settings, "ENDPOINT_DEFAULT_KEY"))
    asks = (*chat.asks, *typed)
    named = {key: settings[key] for key in ours if settings.get(key) is not None}
    layer = chat.layer | {key: value for key, value in named.items() if key in _login_defaults.KEYS}
    return ours | settings, asks, layer


def config_files(project_dir: Path, sources: InvocationSources = InvocationSources()) -> list[Path]:
    """The config files a run loads, lowest layer first, each once: the
    home's settings.json and jsrc, then each project `.js/` from the root
    down to ``project_dir`` (`paths.project_dirs`), its settings.json, jsrc,
    settings.local.json and jsrc.local; then the presets. A layer's jsrc
    runs over its settings file."""
    paths: list[Path] = []
    reads_home, _chain, dirs = _paths.setup_scopes(project_dir)
    if not sources.ignore_global_config and reads_home:
        paths.extend(_paths.home_config_files())
    if not sources.ignore_local_config:
        for directory in dirs:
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
    the chain starts at the farthest `.js/` below `$HOME` (`paths.setup_scopes`),
    and with none only the home is. Under isolation to a project `.js/` the
    home reads nothing."""
    reads_home, chain, dirs = _paths.setup_scopes(project_dir)
    found = [_paths.home() / name for name in setup_names] if reads_home else []
    setup = {directory.parent: directory for directory in dirs}
    choices = [_instruction_choices(entry) for entry in project_names]
    for directory in chain:
        if directory in setup:
            found.extend(setup[directory] / name for name in setup_names)
        for names in choices:
            found.extend(next(((directory / name,) for name in names if (directory / name).is_file()), ()))
    return tuple(dict.fromkeys(path for path in found if path.is_file()))


def agent_from_settings(settings: dict, agent_id: str | None = None) -> str:
    """The agent a run uses: ``agent_id`` (from --agent or `js commit`) when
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


def _asks(layers: Iterable[setting_layers.RouteLayer], explicit_endpoint: bool) -> list[_routing.Ask]:
    """What each of ``layers`` asks. One that clears a setting takes what the
    layers below asked of it back out."""
    asks: list[_routing.Ask] = []
    for layer in layers:
        for key, value in layer.values.items():
            if value is None:
                asks = _routing.without(asks, _routing.FIELDS[key])
        fields = {_routing.FIELDS[key]: value for key, value in layer.values.items() if value}
        if fields:
            # A -u URL, on the command line or in JS_BASE_URL, names the endpoint's own id.
            asks.append(_routing.Ask(
                layer.source, whole=layer.whole or explicit_endpoint and layer.source == _routing.FLAG, **fields))
    return asks


def configured_asks(layers: Iterable[setting_layers.RouteLayer], settings: dict, *,
                    explicit_endpoint: bool = False) -> tuple[_routing.Ask, ...]:
    """What ``settings`` ask of the route, one ask for each of the ``layers``
    they were collected from that has a say. With no MODEL, or an empty
    JS_MODEL, the stock one is asked for last."""
    asks = _asks(layers, explicit_endpoint)
    if not any(ask.model for ask in asks):
        asks.append(_routing.Ask(_routing.CONFIG, model=_settings.default_value("MODEL")))
    asks[0] = replace(asks[0], stand_in=_settings.knob(settings, "ENDPOINT_DEFAULT_KEY"),
                      roles=model_roles.table(settings))
    return tuple(asks)


def asks_of_store(settings: dict) -> tuple[_routing.Ask, ...]:
    """What ``settings`` ask of the route when one layer set them all."""
    values = {key: settings[key] for key in _routing.FIELDS if settings.get(key)}
    return configured_asks([setting_layers.RouteLayer(_routing.CONFIG, values)], settings)


def from_env(
    *,
    save_session: bool = True,
    sources: InvocationSources = InvocationSources(),
    agent_id: str | None = None,
    session: str | None = None,
    inherit_session: bool = True,
    cwd: Path | None = None,
    prompt_roots: tuple[Path, ...] | None = None,
    prompts_dir: tuple[Path, ...] | None = None,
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
      `DEEPSEEK_API_KEY` works without `js auth login`.
    """
    env = os.environ
    project_dir = (cwd or Path.cwd()).resolve(strict=False)
    config_paths = config_files(project_dir, sources)

    jsrc_warnings: list[str] = []
    layers: list[setting_layers.RouteLayer] = []
    js_root_settings = setting_layers.collect_files(config_paths, jsrc_warnings, layers)
    # The layers js.login_defaults resolves the login-default settings from.
    layer_jsrc = _login_defaults.session_values(js_root_settings)
    setting_layers.overlay(js_root_settings, config_paths, extras=sources.extras, layers=layers)
    layer_chat = None
    if sources.chat is not None:
        js_root_settings, asks, layer_chat = over_chat(sources, project_dir)
    agent_id = agent_from_settings(js_root_settings, agent_id)
    msgs.set_banner(str(_settings.knob(js_root_settings, "BANNER")))

    _fset.bind_settings(js_root_settings)
    if sources.chat is None:
        asks = configured_asks(layers, js_root_settings, explicit_endpoint=sources.explicit_endpoint)
    route = _routing.resolve(asks, env)
    if sources.chat is None and _routing.settings_model(asks).source == _routing.ENV and not route.unread:
        # Only a model named in the environment is refused here, but for a short
        # name `looked_up` may still find. A default one whose provider has no
        # login may still give way to -m, an agent's `model:` or a /model; a
        # run left on it is refused at its first request (model_client), one
        # with no model at all as it opens (`run_opening`), or in the REPL at
        # its first prompt.
        _routing.require(route)

    # What the environment gave the open chat is in the chat's layer.
    layer_env = _login_defaults.env_layer(env) if sources.chat is None else {}
    layer_flag = _login_defaults.flag_layer(sources.extras)

    reasoning_effort = js_root_settings.get("EFFORT")

    options = current()
    mcp = None if options.skips_mcp else mcp_config.resolve(js_root_settings)

    # Sessions are filed by the project js started in; what belongs to the
    # agent across directories (its latest session) is in its cache directory,
    # made when something is written there. The REPL's prompt history is one
    # file for every agent.
    own_chat = sessions_dir is None
    sessions_dir = _session_store.project_folder(project_dir) if sessions_dir is None else Path(sessions_dir)
    state_dir = _paths.agent_cache_dir(agent_id)
    history_setting = _settings.knob(js_root_settings, "HISTORY_FILE")
    history_file = Path(history_setting).expanduser() if history_setting else _paths.prompt_history_file()

    session_name = session
    if session_name is None and inherit_session:
        session_name = env.get("JS_SESSION")
    if session_name is not None:
        session_file = resolve_session_file(sessions_dir, session_name, create=save_session, start=project_dir)
        # A swarm agent's chat is filed with its swarm, and --last does not open it.
        if save_session and own_chat:
            _session_store.write_latest(state_dir, session_file)
    elif save_session:
        if chat_kind is None:
            from .session_catalog import session_leases

            chat_kind = chat_kind_for((getattr(session_leases, "start", None) or {}).get("mode"))
        session_file = _session_store.claim(sessions_dir, chat_kind)
        _session_store.write_latest(state_dir, session_file)
    else:
        session_file = Path(os.devnull)

    instruction_files = (() if options.skips_agents_md else instruction_files_for(
        project_dir,
        _settings.knob(js_root_settings, "GLOBAL_INSTRUCTION_FILES"),
        _settings.knob(js_root_settings, "PROJECT_INSTRUCTION_FILES")))

    if prompt_roots is None:
        prompt_roots = _paths.agent_roots(project_dir)

    cfg = apply_route(Config(
        agent_id=agent_id,
        agent_dir=state_dir,
        model=route.model,
        reasoning_effort=_norm_effort(reasoning_effort),
        jsrc_warnings=tuple(jsrc_warnings),
        sessions_dir=sessions_dir,
        session_file=session_file,
        history_file=history_file,
        settings=js_root_settings,
        prompt_roots=prompt_roots,
        prompts_dir=prompts_dir,
        agents_files=instruction_files,
        project_dir=project_dir,
        mcp=mcp,
        layer_jsrc=layer_jsrc,
        layer_env=layer_env,
        layer_flag=layer_flag,
        layer_chat=layer_chat,
        **_turn_settings.project(js_root_settings),
    ), route, asks=asks)
    if sources.chat is not None and len(asks) == len(sources.chat.asks):
        # The effort of the chat's own role stands under the chat's effort.
        cfg = replace(cfg, layer_role=cfg.layer_role | cfg.layer_asked, layer_asked={})
    return _login_defaults.for_turn(cfg)
