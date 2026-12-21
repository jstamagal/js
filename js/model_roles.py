"""Model roles: a model per kind of job, picked by name.

A role is a name (`smol`, `vision`, `task-high`, ...) that stands for a
model. The MODEL_ROLES setting maps role names to models, each written as
`-m` takes it (`provider/model`), or as an object with an effort too:

    "MODEL_ROLES": {
      "smol": "anthropic/claude-haiku-5-5",
      "slow": {"model": "cpa/claude-opus-5-5", "effort": "high"}
    }

`js --login`'s Roles tab edits it. A role with no model of its own falls back
along `Role.fallback` (smol -> fast -> default). `default` is js's main model
and effort, the MODEL and EFFORT settings; a role that falls back to it runs
its model at the model's own effort, since EFFORT is the main chat's. Any
other name in MODEL_ROLES is a role too, with no fallback but default.

Using one from code is one call:

    text = await model_roles.ask("smol", prompt, cfg)    # None: role unset
    found = model_roles.resolve("vision", settings)      # Assignment or None

`ask` makes one plain text request (no tools) on the role's model and charges
its cost to the chat in ``cfg.session_file``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from . import settings as _settings

SETTING = "MODEL_ROLES"
DEFAULT = "default"


@dataclass(frozen=True)
class Role:
    """A role js knows: its name, what it is for, and the roles it falls back
    to, in order, when MODEL_ROLES names no model for it. ``wired`` says
    whether anything in js asks for it yet."""

    name: str
    use: str
    fallback: tuple[str, ...] = (DEFAULT,)
    wired: bool = False


ROLES: tuple[Role, ...] = (
    Role(DEFAULT, "the main model; the same as MODEL", (), wired=True),
    Role("smol", "small cheap jobs: chat titles, summaries, commit messages", ("fast", DEFAULT), wired=True),
    Role("vision", "sees images when the main model cannot", (DEFAULT,)),
    Role("fast", "quick answers where speed beats depth", (DEFAULT,)),
    Role("slow", "the hardest thinking, when time is no object", (DEFAULT,)),
    Role("task-fast", "subagent work that wants speed", ("fast", DEFAULT)),
    Role("task-medium", "everyday subagent work", (DEFAULT,)),
    Role("task-high", "subagent work that needs the best model", ("slow", DEFAULT)),
    Role("visual-design", "UI, layout, CSS and image-aware design work", ("vision", DEFAULT)),
)
BY_NAME: dict[str, Role] = {role.name: role for role in ROLES}


@dataclass(frozen=True)
class Assignment:
    """What a role resolved to: the model as `-m` takes it, the effort set
    for it (None: the model's own), and the role whose entry supplied it
    (the asked role, or one it fell back to)."""

    model: str
    effort: str | None
    source: str


def table(settings: dict | None) -> dict[str, Any]:
    """MODEL_ROLES from ``settings`` (the live settings store), as a dict."""
    value = _settings.knob(settings or {}, SETTING)
    return dict(value) if isinstance(value, dict) else {}


def entry(value: Any) -> tuple[str, str | None] | None:
    """One MODEL_ROLES value as (model, effort); None when it names no model."""
    if isinstance(value, str):
        model, effort = value.strip(), None
    elif isinstance(value, dict):
        model = str(value.get("model") or "").strip()
        effort = str(value.get("effort") or "").strip() or None
    else:
        return None
    return (model, effort) if model else None


def own(role: str, settings: dict | None) -> tuple[str, str | None] | None:
    """The model and effort a role has of its own, without fallback;
    default's are MODEL and EFFORT."""
    if role == DEFAULT:
        model = str(_settings.knob(settings or {}, "MODEL") or "").strip()
        effort = str(_settings.knob(settings or {}, "EFFORT") or "").strip() or None
        return (model, effort) if model else None
    return entry(table(settings).get(role))


def names(settings: dict | None) -> list[str]:
    """Every role: the ones js knows, in their order, then any other name
    MODEL_ROLES sets."""
    known = [role.name for role in ROLES]
    return known + sorted(name for name in table(settings) if name not in BY_NAME)


def chain(role: str) -> tuple[str, ...]:
    """The roles ``role`` is looked up in, itself first."""
    seen: list[str] = []
    pending = [role]
    while pending:
        name = pending.pop(0)
        if name in seen:
            continue
        seen.append(name)
        known = BY_NAME.get(name)
        pending.extend(known.fallback if known is not None else (DEFAULT,))
    return tuple(seen)


def resolve(role: str, settings: dict | None, *, fallback: bool = True) -> Assignment | None:
    """The model ``role`` runs on: its own MODEL_ROLES entry, else (with
    ``fallback``) the first role along its fallback chain that has one.
    None when nothing on the chain names a model."""
    for name in chain(role) if fallback else (role,):
        found = own(name, settings)
        if found is not None:
            # EFFORT is how hard the main chat thinks, not a role that
            # borrows its model.
            effort = None if name == DEFAULT and role != DEFAULT else found[1]
            return Assignment(found[0], effort, name)
    return None


def set_role(settings_path, role: str, model: str | None, effort: str | None = None) -> None:
    """Write ``role``'s model (None clears it) and effort (None: none of its
    own) into the MODEL_ROLES of the settings file at ``settings_path``,
    keeping every other role. `default` writes MODEL and EFFORT instead:
    clearing it, or giving it no effort, takes them out of the file, so the
    stock ones apply again. A
    file's MODEL_ROLES replaces the stock one whole, so a file without one
    starts from the stock roles: setting one role keeps the stock others, and
    clearing a stock role takes it away."""
    from . import settings_file

    if role == DEFAULT:
        # Cleared, MODEL leaves the file and the stock one applies again; a
        # null would leave js with no model at all.
        if not model:
            settings_file.update(settings_path, {"MODEL": settings_file.REMOVE, "EFFORT": settings_file.REMOVE})
            return
        settings_file.update(settings_path, {"MODEL": model, "EFFORT": effort or settings_file.REMOVE})
        return
    from pathlib import Path

    spec = _settings.spec_for(SETTING)
    current = None
    if Path(settings_path).exists():
        layer = settings_file.read(Path(settings_path))
        current = _settings.get_dotted(layer.settings, spec.path, None)
    if not isinstance(current, dict):
        current = spec.default
    roles = dict(current) if isinstance(current, dict) else {}
    if model:
        roles[role] = {"model": model, "effort": effort} if effort else model
    else:
        roles.pop(role, None)
    settings_file.update(settings_path, {SETTING: roles})


def route(role: str, cfg: Any):
    """``role``'s model as a `routing.ModelRoute` with its effort, or None
    when the role is unset. Raises what `routing.resolve_model_route` raises
    when the model cannot route."""
    from . import routing

    found = resolve(role, getattr(cfg, "settings", None))
    if found is None:
        return None
    route = routing.resolve_model_route(
        found.model,
        configured_provider_id=getattr(cfg, "provider_id", None),
        configured_base_url=getattr(cfg, "provider_base_url", None),
        configured_api_key=getattr(cfg, "provider_api_key", None),
        configured_headers=getattr(cfg, "provider_headers", None),
        explicit_model=True,
        prefix_overrides_provider=True,
    )
    return route, found


async def ask(role: str, prompt: str, cfg: Any, *, system: str | None = None,
              max_output_tokens: int | None = None, effort: str | None = None) -> str | None:
    """One plain text request on ``role``'s model: ``prompt`` as the user
    message, ``system`` as the system prompt, at the role's effort, else
    ``effort`` (None: the model's own). ``max_output_tokens`` None sends no
    cap of js's own, which on the Anthropic wire is the model's known output
    limit; a thinking model's thinking counts against any cap. Returns the answer's text, or
    None when the role names no model. Its usage is charged to
    ``cfg.session_file``. Provider errors raise."""
    import ai

    from . import model_client, retry, usage as usage_mod

    routed = route(role, cfg)
    if routed is None:
        return None
    target, found = routed
    settings = getattr(cfg, "settings", None)
    messages = ([ai.system_message(system)] if system else []) + [ai.user_message(prompt)]
    result = await retry.call(lambda: model_client.stream_model_async(
        model_id=target.model,
        provider_id=target.provider_id,
        provider_base_url=target.base_url,
        provider_api_key=target.api_key,
        provider_headers=model_client.turn_headers(target.headers, cfg),
        messages=messages,
        tools=None,
        max_output_tokens=max_output_tokens,
        reasoning_effort=found.effort or effort,
        on_text=lambda _text: None,
        stream_limits=retry.StreamLimits.from_settings(settings),
        settings=settings,
    ), retry.Budget.from_settings(settings))
    usage_mod.record(getattr(result, "usage", None), model=target.model, provider_id=target.provider_id,
                     session_file=getattr(cfg, "session_file", None), seconds=getattr(result, "elapsed_s", None))
    return (result.text or "").strip()
