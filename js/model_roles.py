"""Model roles: a model per kind of job, picked by name.

A role is a name (`default`, `tiny`, `look`, ...) that stands for a main
model, the models that take over from it, in order, and an effort. The
MODEL_ROLES setting holds them; js ships it empty:

    "MODEL_ROLES": {
      "default": "cpa/claude-opus-5-6",
      "tiny": {"model": "cpa/gpt-6-luna", "fallback": ["claude-haiku >= 5.5"], "effort": "low"}
    }

An entry, main or fallback, is a model as `-m` takes it (`provider/model`), or
a family with its lowest version (`gpt-luna >= 6`): the newest one that
`js --list-models` prints from its cached lists (`model_of`).

A role's name works wherever a model's does, because `routing.resolve` reads
it: the route it gives says in `Pick` which entry of the role it is on and
which it passed over, since nothing here has them or since their request
failed in this run (`fail`). `default` is what MODEL names in stock. A role
with nothing of its own takes the entries of the roles in `Role.borrows`; one
that borrows from `default` leaves out its effort, which is the main chat's.
Any other name in MODEL_ROLES is a role too.

`ask` makes one plain text request (no tools) on a role and charges its cost
to the chat in ``cfg.session_file``: None when the role names no model.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import messages as msgs, model_matching, settings as _settings

if TYPE_CHECKING:
    from .routing import Ask, ModelRoute

SETTING = "MODEL_ROLES"
DEFAULT = "default"
FAMILY = re.compile(r"([a-z][a-z0-9-]*)\s*>=\s*(\d+(?:\.\d+)*)", re.IGNORECASE)


@dataclass(frozen=True)
class Role:
    """A role js knows: its name, what it is for, and the roles whose entries
    it takes, the first that has some, when it has none. ``wired`` says
    whether anything in js asks for it yet; ``subagent`` that the stock
    subagent of its name does, which with nothing set runs on the model of
    the agent that starts it (`subagents.choose_model`)."""

    name: str
    use: str
    borrows: tuple[str, ...] = (DEFAULT,)
    wired: bool = False
    subagent: bool = False


ROLES: tuple[Role, ...] = (
    Role(DEFAULT, "the main model", (), wired=True),
    Role("tiny", "the smallest jobs: chat titles", ("smol",), wired=True),
    Role("smol", "small cheap jobs: summaries", ()),
    Role("commit", "js --commit", ("smol", DEFAULT), wired=True),
    Role("vision", "sees images when the main model cannot"),
    Role("fast", "quick answers where speed beats depth"),
    Role("slow", "the hardest thinking, when time is no object"),
    Role("visual-design", "UI, layout, CSS and image-aware design work", ("vision", DEFAULT)),
    Role("look", "subagents that find something out and change nothing", (), wired=True, subagent=True),
    Role("do", "subagents that build, change or run something", (), wired=True, subagent=True),
    Role("check", "subagents that judge something that exists", (), wired=True, subagent=True),
    Role("custom", "subagents whose brief is their whole prompt", (), wired=True, subagent=True),
)
BY_NAME: dict[str, Role] = {role.name: role for role in ROLES}


@dataclass(frozen=True)
class Entry:
    """What MODEL_ROLES says of a role: its main model and its fallbacks, as
    written, and its effort (None: the model's own)."""

    model: str
    fallback: tuple[str, ...] = ()
    effort: str | None = None

    @property
    def models(self) -> tuple[str, ...]:
        return (self.model, *self.fallback)


@dataclass(frozen=True)
class Pick:
    """Where a role led: the ``entry`` a route runs on as written ("": none),
    the role's effort, and each entry before it with why it was passed over."""

    role: str
    entry: str = ""
    effort: str | None = None
    passed: tuple[tuple[str, str], ...] = ()

    def refusal(self) -> msgs.Said:
        """Why a pick with no entry runs nothing."""
        if self.passed:
            return msgs.ROLE_NOTHING_HERE.said(role=self.role, passed=self.passed_over())
        return msgs.MODEL_NOT_SET.said() if self.role == DEFAULT else msgs.ROLE_NOT_SET.said(role=self.role)

    def passed_over(self) -> str:
        return "; ".join(f"{entry} {why}" for entry, why in self.passed)


def table(settings: Mapping | None) -> dict[str, Any]:
    """MODEL_ROLES from ``settings`` (the live settings store). A plain model
    in MODEL is the main chat's, so it stands for a `default` nothing sets."""
    value = _settings.knob(settings or {}, SETTING)
    roles = dict(value) if isinstance(value, dict) else {}
    model = str(_settings.knob(settings or {}, "MODEL") or "").strip()
    if model and not roles.get(DEFAULT) and not is_role(model, roles):
        roles[DEFAULT] = model
    return roles


def with_main(entry: Entry | None, model: str) -> Entry:
    """``entry`` with ``model`` as its main model."""
    if entry is None:
        return Entry(model)
    return replace(entry, model=model, fallback=tuple(one for one in entry.fallback if one != model))


def is_role(name: str | None, roles: Mapping[str, Any] | None) -> bool:
    return bool(name) and (name in BY_NAME or name in (roles or {}))


def _entry(value: Any) -> Entry | None:
    """One MODEL_ROLES value; None when it sets nothing."""
    if isinstance(value, str):
        value = {"model": value}
    if not isinstance(value, dict) or not (model := str(value.get("model") or "").strip()):
        return None
    return Entry(model, tuple(value.get("fallback") or ()), str(value.get("effort") or "").strip() or None)


def check(value: dict[str, Any]) -> None:
    """MODEL_ROLES's value checked. Raises ValueError with one line."""
    for role, given in value.items():
        if not given:
            continue
        shape = {"model": given} if isinstance(given, str) else given
        if (not isinstance(shape, dict) or shape.keys() - {"model", "fallback", "effort"} or not shape.get("model")
                or not isinstance(shape.get("fallback") or [], list) or not isinstance(shape.get("effort") or "", str)):
            raise ValueError(msgs.ROLE_SHAPE_BAD.said(role=role))
        for entry in (shape["model"], *(shape.get("fallback") or ())):
            if not isinstance(entry, str) or not entry or re.search(r"[\s<>]", entry) and not FAMILY.fullmatch(entry):
                raise ValueError(msgs.ROLE_CHOICE_BAD.said(role=role, choice=entry))


def own(role: str, settings: Mapping | None) -> Entry | None:
    """What a role has of its own."""
    return _entry(table(settings).get(role))


def main_model(settings: Mapping | None) -> str | None:
    """The main chat's model as written: MODEL's, or the main one of the role it names."""
    model, roles = str(_settings.knob(settings or {}, "MODEL") or "").strip(), table(settings)
    if model and not is_role(model, roles):
        return model
    entry = lookup(model or DEFAULT, roles)
    return entry.model if entry is not None else None


def names(settings: Mapping | None) -> list[str]:
    """Every role: the ones js knows, in their order, then any other name
    MODEL_ROLES sets."""
    return [role.name for role in ROLES] + sorted(name for name in table(settings) if name not in BY_NAME)


def chain(role: str) -> tuple[str, ...]:
    """The roles ``role`` is looked up in, itself first."""
    seen: list[str] = []
    pending = [role]
    while pending:
        name = pending.pop(0)
        if name not in seen:
            seen.append(name)
            pending.extend(BY_NAME[name].borrows if name in BY_NAME else (DEFAULT,))
    return tuple(seen)


def lookup(role: str, roles: Mapping[str, Any] | None) -> Entry | None:
    """What ``role`` runs on by the MODEL_ROLES table ``roles``: its own, else
    the first along its `chain`."""
    for name in chain(role):
        if (found := _entry((roles or {}).get(name))) is not None:
            return replace(found, effort=None) if name == DEFAULT != role else found
    return None


# --- the models here ----------------------------------------------------------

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


def model_of(entry: str, login: str | None = None) -> str | None:
    """The model ``entry`` names here: an exact one as it is written, listed
    or not (a cached list can lack a model its login serves), or the newest of
    a family, None when no list has one. The family's model on ``login``, the
    one the chat runs on, comes before those of the other logins, and one from
    a maker's own API, which bills by the token, is taken only when the chat
    runs there, or on nothing yet and no other login has one."""
    family = FAMILY.fullmatch(entry)
    if family is None:
        return entry
    billed = _billed()

    def rank(model: str) -> int:
        at = model.partition("/")[0]
        return 0 if at == login else 1 if at not in billed else 2

    models = listed(login)
    for wanted in range(2 if login else 3):
        if found := _of_family(family[1], family[2], [model for model in models if rank(model) == wanted]):
            return found[0]
    return None


# --- what failed in this run --------------------------------------------------

# Why each (role, entry) is passed over for the rest of the run. Every chat of
# the process reads it, so the next subagent of a role starts where the last ended.
_failed: dict[tuple[str, str], str] = {}


def why_failed(role: str, entry: str) -> str | None:
    return _failed.get((role, entry))


def _why(error: BaseException) -> str:
    """``error`` as the few words a line about it has room for."""
    from . import network_display, provider_errors

    if isinstance(error, NothingSaidError):
        return str(error)
    status = provider_errors.error_status(error)
    text = provider_errors.error_message(error) if status else msgs.words_of(network_display.error_text(error))
    text = " ".join(text.split()).rstrip(".")
    return text if len(text) <= 160 else text[:159].rstrip() + "…"


def fail(pick: Pick, error: BaseException) -> None:
    """``pick``'s entry failed for good: its role goes on without it."""
    _failed[pick.role, pick.entry] = msgs.ROLE_ENTRY_FAILED.format(error=_why(error))


def forget(role: str) -> None:
    """``role`` starts at its main model again."""
    for key in [key for key in _failed if key[0] == role]:
        del _failed[key]


# --- writing ------------------------------------------------------------------

def set_role(settings_path: Path, role: str, entry: Entry | None) -> None:
    """Write ``role``'s ``entry`` (None clears it) into the MODEL_ROLES of the
    settings file at ``settings_path``, keeping every other role. Setting
    `default` takes a plain MODEL out of the file: the main chat runs on the
    role then."""
    from . import settings_file

    current = settings_file.read(Path(settings_path)).settings if Path(settings_path).exists() else {}
    roles = dict(current.get(SETTING) or {})
    roles.pop(role, None)
    if entry is not None:
        rest = {"fallback": list(entry.fallback)} if entry.fallback else {}
        rest |= {"effort": entry.effort} if entry.effort else {}
        roles[role] = {"model": entry.model, **rest} if rest else entry.model
    changes: dict[str, Any] = {SETTING: roles}
    if role == DEFAULT and current.get("MODEL"):
        changes["MODEL"] = settings_file.REMOVE
    settings_file.update(settings_path, changes)


# --- asking -------------------------------------------------------------------

class NothingSaidError(RuntimeError):
    """A model answered a request with no text."""


class NoAnswerError(RuntimeError):
    """No entry of a role answered: none is here, or how many failed and why
    the first did. ``brief`` says it in a few words, without the why."""

    def __init__(self, reason: str, brief: str) -> None:
        super().__init__(reason)
        self.brief = brief


async def run[T](asks: Iterable[Ask], request: Callable[[ModelRoute], Awaitable[T]]) -> T:
    """What ``request`` gives on the route ``asks`` lead to. When that is a
    role's, one that fails for good goes to the role's next entry, and the
    last one's error is raised."""
    from . import routing

    asks = tuple(asks)
    while True:
        route = routing.require(routing.resolve(asks))
        try:
            return await request(route)
        except Exception as exc:
            if routing.after_failure(asks, route.pick, exc) is None:
                raise


async def ask(role: str, prompt: str, cfg: Any, *, system: str | None = None,
              max_output_tokens: int | None = None, effort: str | None = None) -> str | None:
    """One plain text request on ``role``: ``prompt`` as the user message,
    ``system`` as the system prompt, at the role's effort, else ``effort``
    (None: the model's own). A model that fails for good, or answers nothing,
    gives way to the role's next entry; with none left, NoAnswerError.
    ``max_output_tokens`` None sends no cap of js's own, which on the
    Anthropic wire is the model's known output limit; a thinking model's
    thinking counts against any cap. Returns the answer's text, or None when
    the role names no model. Its usage is charged to ``cfg.session_file``."""
    from . import output, routing, stream_transport

    asks = (*routing.asks_of(cfg), routing.Ask(role, model=role, roles=table(getattr(cfg, "settings", None)),
                                               strict=True, beside=True))
    failed: list[tuple[str, str]] = []

    async def request(route: ModelRoute) -> str:
        try:
            if text := await _ask(route, prompt, cfg, system, max_output_tokens, route.pick.effort or effort):
                return text
            raise NothingSaidError(msgs.ROLE_EMPTY_ANSWER)
        except Exception as exc:
            failed.append((route.model, _why(exc)))
            raise

    pick = routing.resolve(asks).pick
    if not pick.entry:
        if not pick.passed:
            return None
        raise NoAnswerError(pick.refusal().words(), msgs.ROLE_NOTHING_HERE_BRIEF.format(role=role))
    # The hold and the sink keep a failure and its retries off the screen:
    # another model may still answer.
    token = stream_transport.set_role(role, retries=True)
    try:
        with output.using_sink(output.Unattended()):
            return await run(asks, request)
    except Exception as exc:
        model, error = failed[0]
        said = msgs.ROLE_FAILED if len(failed) == 1 else msgs.ROLE_MORE_FAILED
        raise NoAnswerError(f"{said.format(model=model, more=len(failed) - 1)}: {error}",
                            said.format(model=model.rpartition("/")[2].removeprefix("claude-"),
                                        more=len(failed) - 1)) from exc
    finally:
        stream_transport.reset_role(token)


async def _ask(route: ModelRoute, prompt: str, cfg: Any, system: str | None, max_output_tokens: int | None,
               effort: str | None) -> str:
    """`ask` of one model."""
    import ai

    from . import model_client, retry, usage as usage_mod

    settings = getattr(cfg, "settings", None)
    limits = retry.StreamLimits.from_settings(settings)
    messages = ([ai.system_message(system)] if system else []) + [ai.user_message(prompt)]
    result = await retry.call(lambda: model_client.stream_model_async(
        model_id=route.model,
        provider_id=route.provider_id,
        provider_base_url=route.base_url,
        provider_api_key=route.api_key,
        provider_headers=model_client.turn_headers(route.headers, cfg),
        messages=messages,
        tools=None,
        max_output_tokens=max_output_tokens,
        reasoning_effort=effort,
        on_text=lambda _text: None,
        # A model that never answers would keep the next one from its turn.
        stream_limits=replace(limits, first_byte=limits.first_byte or limits.idle),
        # Nothing reads this prompt again, and Anthropic charges a cache write 1.25 times the input.
        settings={**(settings or {}), "ANTHROPIC_PROMPT_CACHE": False},
    ), retry.Budget.from_settings(settings))
    usage_mod.record(getattr(result, "usage", None), model=route.model, provider_id=route.provider_id,
                     session_file=getattr(cfg, "session_file", None), seconds=getattr(result, "elapsed_s", None))
    return (result.text or "").strip()
