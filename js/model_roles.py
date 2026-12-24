"""Model roles: a model per kind of job, picked by name.

A role is a name (`default`, `tiny`, `look`, ...) that stands for a main
model, the models that take over from it, in order, and an effort. The
MODEL_ROLES setting holds them; js ships it empty:

    "MODEL_ROLES": {
      "default": "cpa/claude-opus-5-6",
      "tiny": {"model": "cpa/gpt-6-luna", "fallback": ["claude-haiku >= 5.5"], "effort": "low"}
    }

An entry, main or fallback, is a model as `-m` takes it (`provider/model`), a
family with its lowest version (`gpt-luna >= 6`): the newest one that
`js models` prints from its cached lists (`model_of`), or a short name.

A short name (`opus`, `glm flash`) is the newest model of the families
SHORT_NAMES gives it, wherever a model is written. It is no role: it borrows
from none, nothing takes over from its model, and with no such model at any
login the run is refused. A role of the same name in MODEL_ROLES wins.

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

import asyncio
import contextlib
import re
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import messages as msgs, model_matching, settings as _settings

if TYPE_CHECKING:
    from .logins import Login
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

# What each short name means: families as `model_matching.family_version`
# names them, the first ahead of the next at the same version. A maker's name
# is its flagship line, whose name can change from one generation to the next;
# a smaller line has a name of its own here. DeepSeek numbers Pro and Flash
# together and brings them out in turn, so its name is the newest of both.
SHORT_NAMES: dict[str, tuple[str, ...]] = {
    "opus": ("claude-opus",),
    "sonnet": ("claude-sonnet",),
    "haiku": ("claude-haiku",),
    "fable": ("claude-fable",),
    "astra": ("gpt-astra",),
    "sol": ("gpt-sol",),
    "terra": ("gpt-terra",),
    "luna": ("gpt-luna",),
    "gemini": ("gemini-carbon", "gemini-argon", "gemini-pro", "gemini-pro-preview"),
    "gemini-flash": ("gemini-flash", "gemini-flash-preview"),
    "argon": ("gemini-argon",),
    "hydrogen": ("gemini-hydrogen",),
    "carbon": ("gemini-carbon",),
    "grok": ("grok",),
    "deepseek": ("deepseek-pro", "deepseek", "deepseek-flash"),
    "glm": ("glm",),
    "glm-flash": ("glm-flash",),
    "kimi": ("kimi-k-pro", "kimi-k"),
    "minimax": ("minimax-m",),
    "qwen": ("qwen-max",),
}


def short_names_line() -> str:
    """Every short name, for a line that lists them."""
    return ", ".join(SHORT_NAMES)


def short_name(text: str | None) -> str | None:
    """The short name ``text`` is, in any case and with spaces for its dashes."""
    name = "-".join((text or "").lower().split())
    return name if name in SHORT_NAMES else None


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
    the role's effort, and each entry before it with why it was passed over.
    With ``short``, a short name no login has a model for: ``role`` is the
    name, and ``passed`` the logins whose list could not be read."""

    role: str
    entry: str = ""
    effort: str | None = None
    passed: tuple[tuple[str, str], ...] = ()
    short: bool = False

    def refusal(self) -> msgs.Said:
        """Why a pick with no entry runs nothing."""
        if self.short:
            said = msgs.SHORT_NAME_UNREAD if self.passed else msgs.SHORT_NAME_NOWHERE
            return said.said(name=self.role, families=" or ".join(SHORT_NAMES[self.role]), unread=self.passed_over())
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


def role_name(name: str | None, roles: Mapping[str, Any] | None) -> str | None:
    """The role ``name`` names, None for no role. A short name is one only
    where MODEL_ROLES sets it."""
    roles = roles or {}
    if (short := short_name(name)) is not None:
        return next((key for key in (name, short) if _entry(roles.get(key)) is not None), None)
    return name if name and (name in BY_NAME or name in roles) else None


def is_role(name: str | None, roles: Mapping[str, Any] | None) -> bool:
    return role_name(name, roles) is not None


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
            if (not isinstance(entry, str) or not entry
                    or re.search(r"[\s<>]", entry) and not FAMILY.fullmatch(entry) and not short_name(entry)):
                raise ValueError(msgs.ROLE_CHOICE_BAD.said(role=role, choice=entry))


def own(role: str, settings: Mapping | None) -> Entry | None:
    """What a role has of its own."""
    return _entry(table(settings).get(role))


def main_model(settings: Mapping | None) -> str | None:
    """The main chat's model as written: MODEL's, or the main one of the role it names."""
    model, roles = str(_settings.knob(settings or {}, "MODEL") or "").strip(), table(settings)
    role = role_name(model or DEFAULT, roles)
    if role is None:
        return model
    entry = lookup(role, roles)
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
            pending.extend(BY_NAME[name].borrows if name in BY_NAME else () if short_name(name) else (DEFAULT,))
    return tuple(seen)


def lookup(role: str, roles: Mapping[str, Any] | None) -> Entry | None:
    """What ``role`` runs on by the MODEL_ROLES table ``roles``: its own, else
    the first along its `chain`."""
    for name in chain(role):
        if (found := _entry((roles or {}).get(name))) is not None:
            return replace(found, effort=None) if name == DEFAULT != role else found
    return None


def entries(role: str, roles: Mapping[str, Any] | None) -> tuple[str, ...]:
    """The models ``role`` runs on in order, a short name among them that is a
    role itself given as that role's own. `"opus": "opus"` is the stock one."""
    def models(name: str, inside: tuple[str, ...]) -> list[str]:
        found = lookup(name, roles)
        return [model for entry in (found.models if found is not None else ())
                for pinned in [role_name(entry, roles) if short_name(entry) else None]
                for model in ([entry] if pinned is None or pinned in inside else models(pinned, (*inside, pinned)))]

    return tuple(dict.fromkeys(models(role, (role,))))


# --- the models here ----------------------------------------------------------

def listed(provider_id: str | None = None) -> list[str]:
    """The `provider/model` lines `js models` prints for a run on
    ``provider_id``, from the cached lists alone."""
    from . import logins

    cache = logins.load_model_cache()
    return [f"{pid}/{model}" for pid in sorted({*logins.load_logins(), provider_id} & cache.keys()) for model in cache[pid]]


def _newest(families: Sequence[str], models: Iterable[str], least: tuple[int, ...] = ()) -> list[str]:
    """Those of ``models`` that are of ``families`` at version ``least`` or
    newer, the newest first. At one version: the earlier family, the plain name
    before a dated one and a `-latest`, the later of two such by its release,
    the fewest `/`, `free` routes last, then by name."""
    found = [(model, family, version) for model in models
             for family, version in [model_matching.family_version(model)] if family in families and version >= least]

    from . import model_metadata

    def released(model: str) -> int:
        date = "" if model_matching.plain_name(model) else model_metadata.release_date(model)
        return -int(re.sub(r"\D", "", date) or 0)

    found.sort(key=lambda one: (released(one[0]), one[0].count("/"), "free" in one[0].split("/"), one[0].split("/")))
    found.sort(key=lambda one: (families.index(one[1]), not model_matching.plain_name(one[0])))
    found.sort(key=lambda one: one[2], reverse=True)
    return [model for model, _family, _version in found]


def families(models: Sequence[str]) -> dict[str, tuple[str, str]]:
    """Every family among ``models`` by name, with its newest version and the
    model that comes first at it."""
    members: dict[str, list[str]] = {}
    for model in models:
        family, version = model_matching.family_version(model)
        if version:
            members.setdefault(family, []).append(model)
    best = {family: _newest((family,), members[family])[0] for family in sorted(members)}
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


def _by_login(models: Sequence[str], login: str | None) -> list[list[str]]:
    """``models`` of ``login``, the one the chat runs on, then of the other
    logins, then of a maker's own API, which bills by the token."""
    billed = _billed() - {login}
    groups: list[list[str]] = [[], [], []]
    for model in models:
        at = model.partition("/")[0]
        groups[0 if at == login else 2 if at in billed else 1].append(model)
    return groups


def model_of(entry: str, login: str | None = None) -> str | None:
    """The model ``entry`` names here: an exact one as it is written, listed
    or not (a cached list can lack a model its login serves), or the newest of
    a family or a short name, None when no list has one. ``login``'s own comes
    before those of the other logins (`_by_login`), and a family's from a
    maker's own API is taken only when the chat runs there, or on nothing yet
    and no other login has one."""
    if (name := short_name(entry)) is not None:
        from . import logins

        return next(iter(short_models(name, logins.load_model_cache(), login)), None)
    family = FAMILY.fullmatch(entry)
    if family is None:
        return entry
    named, least = model_matching.family_version(family[1])[0], tuple(map(int, re.sub(r"(\.0+)+$", "", family[2]).split(".")))
    for models in _by_login(listed(login), login)[:2 if login else 3]:
        if found := _newest((named,), models, least):
            return found[0]
    return None


def logins_here(env: Mapping[str, str] | None = None) -> list[str]:
    """The logins a short name is looked up at: the saved ones, or with none
    the services whose API key is in the environment."""
    from . import logins, providers

    return sorted(logins.load_logins()) or providers.keyed_services(env)


def newest(name: str, models: Iterable[str]) -> list[str]:
    """Those of ``models`` the short name ``name`` can mean, the one it means first."""
    return _newest(SHORT_NAMES[name], models)


def short_models(name: str, lists: Mapping[str, Sequence[str]], login: str | None = None,
                 env: Mapping[str, str] | None = None) -> list[str]:
    """Every `provider/model` the short name ``name`` can mean in the model
    ``lists`` of the logins here, the one it means on ``login`` first. A maker's
    own API comes last, but unlike for a family it is there: the model was asked for."""
    at = {*logins_here(env), *filter(None, [login])} & lists.keys()
    models = [f"{provider_id}/{model}" for provider_id in sorted(at) for model in lists[provider_id]]
    return [model for group in _by_login(models, login) for model in newest(name, group)]


# Seconds a server has to list its models for a short name, and how long one
# that did not is left alone.
_FETCH_S = 20.0
_UNREAD_S = 60.0
# What each (login, URL) gave in this run: its models, or why there are none
# and until when that stands.
_lists: dict[tuple[str, str | None], list[str]] = {}
_unread: dict[tuple[str, str | None], tuple[str, float]] = {}


def fetch_list(login: Login, *, keep: bool) -> list[str]:
    """The models ``login``'s server lists, asked once in a run. ``keep`` puts
    them in the cached lists. Raises ValueError with why it gave none."""
    from . import logins

    key = login.provider_id, login.provider_base_url
    if key in _lists:
        return _lists[key]
    if key in _unread and time.monotonic() < _unread[key][1]:
        raise ValueError(_unread[key][0])

    def fetch() -> tuple[list[str], dict[str, Any]]:
        return asyncio.run(asyncio.wait_for(logins.fetch_models_with_metadata(login), _FETCH_S))

    try:
        # A thread of its own: the caller can be inside a running event loop.
        with ThreadPoolExecutor(1) as pool:
            _lists[key], metadata = pool.submit(fetch).result()
    except Exception as exc:
        _unread[key] = _why(exc), time.monotonic() + _UNREAD_S
        raise ValueError(_unread[key][0]) from exc
    if keep:
        with contextlib.suppress(OSError, RuntimeError):
            logins.cache_models(login.provider_id, _lists[key], metadata)
    return _lists[key]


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
