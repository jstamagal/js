"""Model roles: a model per kind of job, picked by name.

A role is a name (`tiny`, `vision`, `look`, ...) that stands for a
model. The MODEL_ROLES setting maps role names to a choice or a list of them,
the first one wanted most, or to an object with an effort too:

    "MODEL_ROLES": {
      "tiny": ["gpt-luna >= 6", "claude-haiku >= 5.5"],
      "slow": {"model": "cpa/claude-opus-5-6", "effort": "high"}
    }

A choice is a model as `-m` takes it (`provider/model`), or a family with its
lowest version (`gpt-luna >= 6`): every model of it that `js --list-models`
prints from its cached lists, in the order `_of_family` gives. `candidates`
lists what a role can run on here, and `ask` goes on to the next when one fails.

`js --login`'s Roles tab edits it. A role with no model of its own falls back
along `Role.fallback` (tiny -> smol): with neither set there is no title. `default` is js's main model
and effort, the MODEL and EFFORT settings; a role that falls back to it runs
its model at the model's own effort, since EFFORT is the main chat's. Any
other name in MODEL_ROLES is a role too, with no fallback but default.

Using one from code is one call:

    text = await model_roles.ask("tiny", prompt, cfg)    # None: role unset
    found = model_roles.resolve("vision", settings)      # Assignment or None

`ask` makes one plain text request (no tools) on the role's model and charges
its cost to the chat in ``cfg.session_file``.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Any

from . import messages as msgs, model_matching, settings as _settings

SETTING = "MODEL_ROLES"
DEFAULT = "default"
FAMILY = re.compile(r"([a-z][a-z0-9-]*)\s*>=\s*(\d+(?:\.\d+)*)", re.IGNORECASE)


@dataclass(frozen=True)
class Role:
    """A role js knows: its name, what it is for, and the roles it falls back
    to, in order, when MODEL_ROLES names no model for it. ``wired`` says
    whether anything in js asks for it yet."""

    name: str
    use: str
    fallback: tuple[str, ...] = (DEFAULT,)
    wired: bool = False
    subagent: bool = False


ROLES: tuple[Role, ...] = (
    Role(DEFAULT, "the main model; the same as MODEL", (), wired=True),
    Role("tiny", "the smallest jobs: chat titles", ("smol",), wired=True),
    Role("smol", "small cheap jobs: summaries, commit messages", ()),
    Role("vision", "sees images when the main model cannot", (DEFAULT,)),
    Role("fast", "quick answers where speed beats depth", (DEFAULT,)),
    Role("slow", "the hardest thinking, when time is no object", (DEFAULT,)),
    Role("visual-design", "UI, layout, CSS and image-aware design work", ("vision", DEFAULT)),
    # The subagents of these names; without a model, one runs on that of the
    # agent that starts it (`subagents.choose_model`).
    Role("look", "subagents that find something out and change nothing", (), wired=True, subagent=True),
    Role("do", "subagents that build, change or run something", (), wired=True, subagent=True),
    Role("check", "subagents that judge something that exists", (), wired=True, subagent=True),
    Role("custom", "subagents whose brief is their whole prompt", (), wired=True, subagent=True),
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


def entry(value: Any) -> tuple[str | list[str], str | None] | None:
    """One MODEL_ROLES value as (its choice, or list of them, as written,
    effort); None when it names no model."""
    effort = None
    if isinstance(value, dict):
        value, effort = value.get("model"), str(value.get("effort") or "").strip() or None
    model = value.strip() if isinstance(value, str) else value if isinstance(value, list) else None
    return (model, effort) if model else None


def choices(model: str | Sequence[str]) -> list[str]:
    return [model] if isinstance(model, str) else list(model)


def check(value: dict[str, Any]) -> None:
    """MODEL_ROLES's value checked. Raises ValueError with one line."""
    for role, given in value.items():
        for choice in choices((entry(given) or ((), None))[0]):
            if not isinstance(choice, str) or not choice or re.search(r"[\s<>]", choice) and not FAMILY.fullmatch(choice):
                raise ValueError(msgs.ROLE_CHOICE_BAD.said(role=role, choice=choice))


def listed(provider_id: str | None = None) -> list[str]:
    """The `provider/model` lines `js --list-models` prints for a run on
    ``provider_id``, from the cached lists alone."""
    from . import logins

    cache = logins.load_model_cache()
    return [f"{pid}/{model}" for pid in sorted({*logins.load_logins(), provider_id} & cache.keys()) for model in cache[pid]]


def _of_family(family: str, lowest: str, models: Sequence[str]) -> list[str]:
    """Those of ``models`` that are ``family`` at version ``lowest`` or newer:
    the newest first; one version by the fewest `/`, `free` routes last, then
    by name."""
    least = tuple(map(int, re.sub(r"(\.0+)+$", "", lowest).split(".")))
    family = model_matching.family_version(family)[0]
    versions = {model: version for model in models
                for name, version in [model_matching.family_version(model)] if name == family and version >= least}
    ranked = sorted(versions, key=lambda model: (model.count("/"), "free" in model.split("/"), model))
    return sorted(ranked, key=versions.__getitem__, reverse=True)


def families(models: Sequence[str]) -> dict[str, tuple[str, str]]:
    """Every family among ``models`` by name, with its newest version and the
    model that comes first at it."""
    members: dict[str, list[str]] = {}
    for model in models:
        family, version = model_matching.family_version(model)
        if version:
            members.setdefault(family, []).append(model)
    best = {family: _of_family(family, "0", members[family])[0] for family in sorted(members)}
    return {family: (".".join(map(str, model_matching.family_version(model)[1])), model) for family, model in best.items()}


def models_of(choice: str, models: Sequence[str]) -> list[str]:
    """What ``choice`` names here, best first: those of ``models`` that are of
    its family, or an exact model whose provider has a login, listed or not
    (a cached list can lack a model its login serves)."""
    from . import routing

    if family := FAMILY.fullmatch(choice):
        return _of_family(family[1], family[2], models)
    return [] if routing.resolve([routing.Ask(SETTING, model=choice, strict=True)]).unlogged else [choice]


def own(role: str, settings: dict | None) -> tuple[str | list[str], str | None] | None:
    """The choices (`entry`) and effort a role has of its own, without
    fallback; default's are MODEL and EFFORT."""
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


def of_subagent(role: str) -> bool:
    """Whether ``role`` is a stock subagent's: with nothing here to run on, it
    runs on the model and effort of the agent that starts it."""
    return role in BY_NAME and BY_NAME[role].subagent


# Where Anthropic and OpenAI bill by the token.
_BILLED_HOSTS = {"anthropic": "api.anthropic.com", "openai": "api.openai.com"}


def _billed() -> set[str]:
    """The logins that go straight to a maker's own API."""
    from urllib.parse import urlsplit

    from . import logins

    saved = logins.load_logins()
    return {name for name in {*saved, *_BILLED_HOSTS}
            if (urlsplit(saved[name].provider_base_url or "").hostname if name in saved and saved[name].provider_base_url
                else _BILLED_HOSTS.get(name)) in _BILLED_HOSTS.values()}


def candidates(role: str, settings: dict | None, known: Sequence[str], *, fallback: bool = True,
               login: str | None = None) -> list[Assignment]:
    """What ``role`` can run on here, best first, out of the models ``known``
    (`listed`): its own choices', or with none written (and ``fallback``)
    those of the first role along its chain that has some. [] when what is
    written names nothing here. A family's models on ``login``, the one the
    chat runs on (None: MODEL's), come before those of the other logins, and
    never from a maker's own API, which bills by the token, unless the chat
    runs on it (`_billed`)."""
    login = login or (own(DEFAULT, settings) or ("", None))[0].partition("/")[0]
    near = [model for model in known if model.startswith(f"{login}/")]
    billed = _billed()
    far = [model for model in known if (at := model.partition("/")[0]) != login and at not in billed]
    for name in chain(role) if fallback else (role,):
        if (written := own(name, settings)) is None:
            continue
        wanted = choices(written[0])
        # EFFORT is how hard the main chat thinks, not a role that
        # borrows its model.
        effort = None if name == DEFAULT and role != DEFAULT else written[1]
        # An exact model with no login stays, so its request says what is missing.
        found = ([one for models in (near, far) for choice in wanted for one in models_of(choice, models)]
                 or [choice for choice in wanted if not FAMILY.fullmatch(choice)])
        return [Assignment(one, effort, name) for one in dict.fromkeys(found)]
    return []


def resolve(role: str, settings: dict | None, *, fallback: bool = True,
            known: Sequence[str] | None = None, login: str | None = None) -> Assignment | None:
    """The first of ``role``'s `candidates`, or None. ``known`` None is `listed`."""
    return next(iter(candidates(role, settings, listed() if known is None else known, fallback=fallback, login=login)), None)


def set_role(settings_path, role: str, model: str | list[str] | None, effort: str | None = None) -> None:
    """Write ``role``'s choice or choices (None clears it) and effort (None:
    none of its own) into the MODEL_ROLES of the settings file at ``settings_path``,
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
        current = layer.settings.get(spec.key)
    if not isinstance(current, dict):
        current = spec.default
    roles = dict(current) if isinstance(current, dict) else {}
    if model:
        roles[role] = {"model": model, "effort": effort} if effort else model
    else:
        roles.pop(role, None)
    settings_file.update(settings_path, {SETTING: roles})


def route(role: str, cfg: Any, found: Assignment | None = None):
    """``found``, else what ``role`` resolves to, as a `routing.ModelRoute`
    with its assignment, or None when the role is unset. Raises
    `routing.ProviderNotLoggedInError` when the model cannot route."""
    from . import routing

    found = found or resolve(role, getattr(cfg, "settings", None))
    if found is None:
        return None
    asks = (*routing.asks_of(cfg), routing.Ask(role, model=found.model, strict=True, beside=True))
    route = routing.require(routing.resolve(asks))
    return route, found


class NoAnswerError(RuntimeError):
    """No model of a role answered: none is here, or how many failed and why
    the first did. ``brief`` says it in a few words, without the why."""

    def __init__(self, reason: str, brief: str) -> None:
        super().__init__(reason)
        self.brief = brief


async def ask(role: str, prompt: str, cfg: Any, *, system: str | None = None,
              max_output_tokens: int | None = None, effort: str | None = None) -> str | None:
    """One plain text request on ``role``'s model: ``prompt`` as the user
    message, ``system`` as the system prompt, at the role's effort, else
    ``effort`` (None: the model's own). A model that fails, or answers
    nothing, is passed over for the next of the role's `candidates` at once,
    with no retry; with none left, NoAnswerError. ``max_output_tokens`` None
    sends no cap of js's own, which on the Anthropic wire is the model's known
    output limit; a thinking model's thinking counts against any cap. Returns
    the answer's text, or None when the role names no model. Its usage is
    charged to ``cfg.session_file``."""
    from . import network_display, stream_transport

    failed: list[tuple[str, str]] = []
    # The hold keeps a failure off the screen: another model may still answer.
    token = stream_transport.set_role(role, retries=True)
    try:
        login = getattr(cfg, "provider_id", None)
        for found in candidates(role, getattr(cfg, "settings", None), listed(login), login=login):
            try:
                if text := await _ask(found, prompt, cfg, system, max_output_tokens, found.effort or effort):
                    return text
                failed.append((found.model, msgs.ROLE_EMPTY_ANSWER))
            except Exception as exc:  # noqa: BLE001 - whatever stopped this model, the next one may run
                failed.append((found.model, msgs.words_of(network_display.error_text(exc)).rstrip(".")))
    finally:
        stream_transport.reset_role(token)
    if not failed:
        written = next(filter(None, (own(name, getattr(cfg, "settings", None)) for name in chain(role))), None)
        if written is None:
            return None
        raise NoAnswerError(msgs.ROLE_NOTHING_HERE.format(choices=", ".join(choices(written[0]))),
                            msgs.ROLE_NOTHING_HERE_BRIEF.format(role=role))
    model, error = failed[0]
    said = msgs.ROLE_FAILED if len(failed) == 1 else msgs.ROLE_MORE_FAILED
    raise NoAnswerError(f"{said.format(model=model, more=len(failed) - 1)}: {error}",
                        said.format(model=model.rpartition("/")[2].removeprefix("claude-"), more=len(failed) - 1))


async def _ask(found: Assignment, prompt: str, cfg: Any, system: str | None, max_output_tokens: int | None,
               effort: str | None) -> str:
    """`ask` of one model."""
    import ai

    from . import model_client, retry, usage as usage_mod

    target, _found = route(found.source, cfg, found)
    settings = getattr(cfg, "settings", None)
    limits = retry.StreamLimits.from_settings(settings)
    messages = ([ai.system_message(system)] if system else []) + [ai.user_message(prompt)]
    result = await model_client.stream_model_async(
        model_id=target.model,
        provider_id=target.provider_id,
        provider_base_url=target.base_url,
        provider_api_key=target.api_key,
        provider_headers=model_client.turn_headers(target.headers, cfg),
        messages=messages,
        tools=None,
        max_output_tokens=max_output_tokens,
        reasoning_effort=effort,
        on_text=lambda _text: None,
        # A model that never answers would keep the next one from its turn.
        stream_limits=replace(limits, first_byte=limits.first_byte or limits.idle),
        # Nothing reads this prompt again, and Anthropic charges a cache write 1.25 times the input.
        settings={**(settings or {}), "ANTHROPIC_PROMPT_CACHE": False},
    )
    usage_mod.record(getattr(result, "usage", None), model=target.model, provider_id=target.provider_id,
                     session_file=getattr(cfg, "session_file", None), seconds=getattr(result, "elapsed_s", None))
    return (result.text or "").strip()
