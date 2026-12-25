"""Config + agent + model -> a settled run: the turn a run is ready to start.

A settled run holds the Config, system prompt, prompt spec and tool registry
one run's turns use, and what the run's session said when it was read. The
steps run in one order: the agent's prompt spec is loaded unexpanded
(`load_spec`), agent.yaml and the named model route the Config (`route`), the
spec is reloaded for the model it settled on (`for_model`), the registry is
narrowed to the spec's tools, the agent and login layers resolve, and the
system prompt is expanded last (`expand`). The run's tools and persona follow
the model it settled on. `settle` composes these steps for -p, the REPL,
`js --bench` and swarm agents; a subagent composes the same steps with its own
model choice, its own layers and the registry its parent hands it.

`resume` and `settle` read the agent files, the session's last stamp and its
recorded system prompt. Neither writes anything: a caller activates the
session, records the prompt it saw and appends the system prompt.
"""

from __future__ import annotations

import os
import shlex
import time
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from . import (
    command_line,
    config,
    endpoint_uri,
    jail,
    login_defaults,
    memory as M,
    messages as msgs,
    model_roles,
    paths,
    persona as P,
    providers,
    routing,
    session_catalog,
    session_store,
    session_text,
    setting_values,
    settings,
)
from .cli_options import current, restore_chat
from .config import Config, InvocationSources, resolve_session_file
from .session_catalog import first_metadata, last_stamp
from .toolkit import policy
from .toolkit.registry import registry_for_roots


class RunNotSettled(Exception):
    """This run cannot be settled. ``cause`` is what failed: its config, its
    agent's files or its model's route. ``shown`` is what the owner is told."""

    def __init__(self, cause: Exception, shown: str | None = None) -> None:
        super().__init__(str(cause))
        self.cause = cause
        self.shown = msgs.of_error(cause) if shown is None else shown


@dataclass(frozen=True)
class Resume:
    """What a session says for one run: its last stamp, and its agent."""

    stamp: dict | None = None        # the newest stamp, read before this run records its own
    model: str | None = None         # the model the run names, else the stamp's
    from_stamp: bool = False         # ``model`` is the stamp's
    ask: routing.Ask | None = None   # a reachable stamp's model, the endpoint's own id
    unreachable: str | None = None   # provider/model of a stamp whose provider cannot route
    layer: dict = field(default_factory=dict)  # the resume layer: the stamp's effort
    left: str | None = None          # the agent the session was with, when this run goes on as another
    stays: bool = False              # the owner chose the config's route in this run: nothing replaces it


@dataclass(frozen=True)
class SettledRun:
    config: Any
    system: str
    prompt_spec: P.PromptSpec
    registry: Any
    resume: Resume
    # The system prompt the session recorded, read when the run resumes its
    # session; None when it has none yet for this agent.
    recorded_system: str | None
    # The effort every turn is told to run with: the one the run names, else
    # the resumed session's.
    effort: str | None

    def turn_kwargs(self, **more: Any) -> dict[str, Any]:
        """The `runtime.run_turn_async` arguments for this run, with ``more`` on top."""
        effort = {} if self.effort is None else {"reasoning_effort_override": self.effort}
        return {"tool_registry": self.registry, "sampling": login_defaults.sampling(self.config), **effort, **more}


def registry_for(cfg: Any) -> Any:
    """Every tool ``cfg``'s agent roots and tool policy offer."""
    return registry_for_roots(getattr(cfg, "prompt_roots", ()) or (), flags=policy.schema_flags(cfg))


def check_effort(raw: str) -> tuple[str | None, str | None]:
    """``raw`` checked as `set EFFORT` checks it: (value, error)."""
    return setting_values.coerce_value(settings.SPEC_BY_KEY["EFFORT"], raw)


def stamped_effort(stamp: dict) -> str | None:
    """The effort word of a stamp, when it is a valid one."""
    raw = stamp.get("reasoning")
    if not isinstance(raw, str) or not raw:
        return None
    value, error = check_effort(raw)
    return value if error is None else None


def unreachable_stamp(stamp: dict, cfg: Any) -> str | None:
    """``provider/model`` of a stamp whose provider cannot route, else None."""
    model = stamp.get("model")
    provider = stamp.get("provider")
    if not isinstance(model, str) or not model or not isinstance(provider, str) or not provider:
        return None
    if (provider == cfg.provider_id or routing._saved_login(provider) is not None
            or routing.has_prefix_env_key(providers.get_provider(provider), os.environ)):
        return None
    return f"{provider}/{model}"


def stamp_model(stamp: dict, cfg: Any) -> str | None:
    """The --model value that puts a resumed session back on its stamped model,
    or None when the configuration already resolves to it.

    An unreachable stamp leaves the session on the configured model. A
    reachable provider rides as a prefix when it parses as a known provider.
    A stamp without a parseable prefix gives the model id alone."""

    model = stamp.get("model")
    if not isinstance(model, str) or not model:
        return None
    provider = stamp.get("provider") if isinstance(stamp.get("provider"), str) else None
    if model == cfg.model and (not provider or provider == cfg.provider_id):
        return None
    if unreachable_stamp(stamp, cfg) is not None:
        return None
    prefixed = f"{provider}/{model}"
    if provider and providers.parse_model_prefix(prefixed) == (provider, model):
        return prefixed
    return None if model == cfg.model else model


def _stamp_says_more(stamp: dict, model: str, cfg: Any) -> bool:
    """Whether ``model`` is the stamp's own, as a Continue line names it, and
    -m would lose the role whose other models take over from it, or a provider
    only an environment key reaches, which a set PROVIDER takes the id from."""
    provider = stamp.get("provider")
    return (model == f"{provider}/{stamp.get('model')}" and unreachable_stamp(stamp, cfg) is None
            and (stamp.get("role") is not None or routing._saved_login(provider) is None))


def resume(cfg: Any, model: str | None, reasoning: str | None, *, explicit_endpoint: bool = False) -> Resume:
    """What ``cfg``'s session resumes for a run that names ``model`` and
    ``reasoning``: the stamp's model when the run names none, and the stamp's
    effort as the resume layer when it names no effort, itself or by a role.
    The effort is the session's own choice, kept even when it equals what the
    model would pick."""
    if str(cfg.session_file) == os.devnull:
        return Resume(model=model)
    left = session_catalog.agent_left(cfg.session_file, session_catalog.agent_of(cfg))
    stamp = last_stamp(cfg.session_file)
    if stamp is None:
        return Resume(model=model, left=left)
    unreachable = None
    from_stamp = False
    ask = None
    if not explicit_endpoint and (model is None or left is None and _stamp_says_more(stamp, model, cfg)):
        unreachable = unreachable_stamp(stamp, cfg)
        model = stamp_model(stamp, cfg)
        from_stamp = model is not None
        stamped, provider = stamp.get("model"), stamp.get("provider")
        if unreachable is None and isinstance(stamped, str) and stamped:
            role = stamp.get("role")
            ask = routing.Ask(routing.RESUME, model=stamped, whole=True, pins=False,
                              role=role if isinstance(role, str) else None,
                              provider_id=provider if isinstance(provider, str) else None)
    effort = stamped_effort(stamp) if reasoning is None else None
    if effort and model is not None and not from_stamp:
        pick = routing.resolve((*routing.asks_of(cfg), routing.Ask(routing.MODEL_FLAG, model=model))).pick
        if pick is not None and pick.effort:
            effort = None
    return Resume(stamp=stamp, model=model, from_stamp=from_stamp, ask=ask, unreachable=unreachable,
                  layer={"EFFORT": effort} if effort else {}, left=left)


def as_agent(cfg: Any, agent: str) -> Any:
    """``cfg`` with the files of ``agent`` in place of its own agent's."""
    return replace(cfg, agent_id=agent, agent_dir=paths.agent_cache_dir(agent),
                   prompts_dir=paths.agent_dirs(agent, P.config_roots(cfg)))


def _go_on_as(cfg: Any, prompt_spec: P.PromptSpec, resumed: Resume, *, config_pins: bool) -> Resume:
    """``resumed`` for a session that goes on as ``cfg``'s agent, of
    ``prompt_spec``: the model and the effort it ran on give way to the ones
    the agent's agent.yaml names, and do not stay when they were those of
    the agent it leaves."""
    ask, layer = resumed.ask, resumed.layer
    try:
        old = load_spec(as_agent(cfg, resumed.left))
    except (RunNotSettled, ValueError):
        old = P.PromptSpec(system="", tool_selectors=())
    efforts = {old.reasoning_effort}
    if ask is not None:
        named = P.agent_ask(cfg, prompt_spec, None, config_pins=config_pins)
        theirs = P.agent_ask(as_agent(cfg, resumed.left), old, None, config_pins=config_pins, run_pins=False)
        if theirs is not None:
            route = routing.resolve((*routing.asks_of(cfg), theirs))
            if ((route.model, route.provider_id) != (ask.model, ask.provider_id)
                    and (route.pick is None or route.pick.role != ask.role)
                    and not model_roles.can_mean(theirs.model, ask.model)):
                theirs = None
            elif route.pick is not None:
                efforts.add(route.pick.effort)
        if named is not None or theirs is not None:
            ask = None
    if prompt_spec.reasoning_effort is not None or layer.get("EFFORT") in efforts:
        layer = {}
    return replace(resumed, ask=ask, layer=layer,
                   **({"model": None, "from_stamp": False} if ask is None and resumed.from_stamp else {}))


def route(cfg: Any, model: str | None, source: str = routing.MODEL_FLAG) -> Any:
    """``cfg`` on the model this run names (-m, a task's or an agent's model).
    The id ``cfg`` was given as its endpoint's own is not read as
    `provider/model` when it is named again."""
    if model is None:
        return cfg
    return config.asked(cfg, routing.Ask(source, model=model,
                                         whole=model == cfg.model and routing.whole_model(cfg)))


def start_route(cfg: Any, prompt_spec: P.PromptSpec, resumed: Resume, *, config_pins: bool) -> Any:
    """``cfg`` on the model a session starts with: the one the run names, else
    the session's stamp, else agent.yaml's `model:` for a fresh session or
    one that goes on as another agent."""
    if resumed.stays:
        return cfg
    if resumed.ask is not None:
        return config.asked(cfg, resumed.ask)
    if resumed.stamp is None or resumed.left is not None:
        ask = P.agent_ask(cfg, prompt_spec, resumed.model, config_pins=config_pins)
        if ask is not None:
            return config.asked(cfg, ask)
    return config.looked_up(cfg) if resumed.model is None else route(cfg, resumed.model)


def resume_command(cfg: Any, *, prefix: str | None = None, flags: Iterable[str] = (),
                   explicit_endpoint: bool = False) -> str:
    """The command that reopens ``cfg``'s chat as this process runs it.

    ``cfg`` is the config of its latest turn, settled. ``prefix`` starts the
    command in place of `js` and the agent. ``flags`` are what the mode adds
    after the model. ``explicit_endpoint`` says the run was given -u."""
    words = shlex.split(prefix) if prefix else ["js"]
    # The command says which agent it runs, unless both this run and the
    # `DEFAULT_AGENT` setting are on the stock default.
    stock = settings.default_value("DEFAULT_AGENT")
    if not prefix and (cfg.agent_id != stock or settings.knob(cfg.settings, "DEFAULT_AGENT") != stock):
        words += ["--agent", cfg.agent_id]
    words += [*resume_model_words(cfg, explicit_endpoint), *flags, *command_line.options_argv(current())]
    if (active_jail := jail.active()) is not None:
        words += ["-C", str(active_jail.root)]
    words += command_line.argv(("--home", str(paths.home()) if paths.custom_home() else None),
                               *command_line.isolate_argv(),
                               ("--session", session_store.session_hint_arg(cfg)))
    return shlex.join(words)


def resume_model_words(cfg: Any, explicit_endpoint: bool) -> list[str]:
    """The flag that puts a resumed run back on ``cfg``'s model: the role it
    was asked for by, or the model itself for `default`, which nobody typed,
    and for a role that by its name would start on another model or effort."""
    pick = getattr(cfg, "pick", None)
    if (pick is not None and not explicit_endpoint and pick.role != model_roles.DEFAULT
            and pick.effort in (None, cfg.reasoning_effort)
            and (pick.entry,) == model_roles.entries(pick.role, model_roles.table(cfg.settings))[:1]):
        return ["--model", pick.role]
    return model_words(cfg, explicit_endpoint)


def model_words(cfg: Any, explicit_endpoint: bool) -> list[str]:
    """The flag that names ``cfg``'s model itself: its endpoint without
    credentials when the run was given one, or when no provider or login has
    that URL. One on a wire -u has no name for has its URL from the settings."""
    provider = providers.get_provider(cfg.provider_id)
    url = cfg.provider_base_url
    login = login_defaults.login_for(cfg.provider_id, url)
    own_url = (login is not None and login.provider_id == cfg.provider_id) or (
        provider is not None and providers.provider_base_url(provider, None, os.environ) == url)
    wire = routing.resolve_wire(cfg.provider_id).name
    if url and (explicit_endpoint or not own_url) and wire in endpoint_uri.WIRES:
        scheme, _, host = url.partition("://")
        return ["-u", f"{wire}+{scheme}://{cfg.model}@{host}"]
    return ["--model", f"{cfg.provider_id}/{cfg.model}" if cfg.provider_id is not None else cfg.model]


def load_spec(cfg: Any) -> P.PromptSpec:
    """``cfg``'s agent prompt spec, unexpanded. Raises `RunNotSettled`."""
    try:
        return P.load_configured_prompt_spec(cfg, expand=False)
    except (FileNotFoundError, ValueError) as exc:
        raise RunNotSettled(exc, P.format_prompt_load_error(cfg, exc)) from exc


def for_model(prompt_spec: P.PromptSpec, cfg: Any) -> P.PromptSpec:
    """``prompt_spec`` reloaded for the model ``cfg`` is routed to, when that
    model matches a different profile. Raises `RunNotSettled`."""
    try:
        return P.for_model(prompt_spec, cfg)
    except (FileNotFoundError, ValueError) as exc:
        raise RunNotSettled(exc, P.format_prompt_load_error(cfg, exc)) from exc


def expand(prompt_spec: P.PromptSpec, cfg: Any, *, trace: list | None = None) -> P.PromptSpec:
    """``prompt_spec`` with its system prompt's directives expanded for ``cfg``.
    ``trace`` gets each directive's `promptexpand.Directive`."""
    return P._expand_spec(prompt_spec, cfg, trace=trace)


def exact_surface(prompt_spec: P.PromptSpec, cfg: Any, tools: Any) -> tuple[P.PromptSpec, Any]:
    """``prompt_spec`` with ``tools`` as its chain, and the registry that chain
    selects. Raises `policy.ToolPolicyError` for a malformed list or an entry,
    other than a tag, that matches no tool."""
    entries = policy.parse_entries(list(tools) if isinstance(tools, tuple) else tools, "tools")
    full = registry_for(cfg)
    config = policy.load_tools_config()
    for rule in policy.expand(entries, config, "tools"):
        if not rule.via and rule.entry.noun != "tag" and not any(rule.matches(tool) for tool in full.tools):
            raise policy.ToolPolicyError(msgs.TOOLS_LIST_ENTRY_MATCHES_NOTHING.text(entry=rule.entry.text))
    prompt_spec = replace(prompt_spec, tool_selectors=entries)
    registry = full.select(entries, config=config, warn=False, tool_aliases=prompt_spec.tool_aliases,
                           subagents=prompt_spec.subagents, read_only=prompt_spec.read_only)
    return prompt_spec, registry


def settle(cfg: Any, *, model: str | None = None, reasoning: str | None = None,
           resumed: Resume | None = None, config_pins: bool = False, agent_reasoning: bool = True,
           layered: bool = True, expand_recorded: bool = False, tools: Any = None,
           expand_prompt: bool = True, trace: list | None = None) -> SettledRun:
    """The settled run of ``cfg``'s agent on the model this run names.

    ``model`` and ``reasoning`` are what the run names (--model, --reasoning);
    ``resumed`` is `resume` of its session, whose model then stands for
    ``model``, and whose recorded system prompt is sent in place of the
    agent's unless the prompt is replaced or the run is a chat. A run without
    ``resumed`` sends the agent's prompt.

    A resumed session comes back on the model of its last stamp: only a
    model the run names replaces it, and agent.yaml's `model:` is for a fresh
    session, or one that goes on as another agent (`Resume.left`), whose own
    prompt is then sent. ``config_pins`` makes a jsrc `MODEL` keep
    agent.yaml's out of a fresh session, as -m and a JS_* env var always do.
    ``agent_reasoning``: agent.yaml's reasoning is one of the run's layers.
    ``layered`` False leaves the agent and login layers unresolved, for a
    caller that resolves them every turn. ``expand_recorded``: the agent's
    prompt is expanded even when the recorded one is sent.
    ``expand_prompt`` False leaves the agent's prompt unexpanded, for a caller
    that expands it where the run will work. ``trace`` gets each directive of
    the agent's prompt as it is expanded (`promptexpand.Directive`).

    Raises `RunNotSettled`."""
    reads_session = resumed is not None
    if resumed is not None:
        model = resumed.model
    else:
        resumed = Resume(model=model)
    prompt_spec = load_spec(cfg)
    if resumed.left is not None:
        resumed = _go_on_as(cfg, prompt_spec, resumed, config_pins=config_pins)
    try:
        cfg = start_route(cfg, prompt_spec, resumed, config_pins=config_pins)
    except ValueError as exc:
        raise RunNotSettled(exc) from exc
    prompt_spec = for_model(prompt_spec, cfg)
    try:
        if tools is not None:
            prompt_spec, registry = exact_surface(prompt_spec, cfg, tools)
            cfg = replace(cfg, mcp=None)
        else:
            registry = registry_for(cfg).select(prompt_spec.tool_selectors, tool_aliases=prompt_spec.tool_aliases,
                                                subagents=prompt_spec.subagents, read_only=prompt_spec.read_only)
    except policy.ToolPolicyError as exc:
        raise RunNotSettled(exc, P.format_prompt_load_error(cfg, exc)) from exc
    effort = reasoning
    if layered:
        cfg = login_defaults.for_turn(login_defaults.with_agent(cfg, prompt_spec, reasoning=agent_reasoning))
        if resumed.layer:
            cfg = login_defaults.for_turn(replace(cfg, layer_resume=resumed.layer))
            if effort is None:
                effort = resumed.layer["EFFORT"]
    options = current()
    recorded = M.load_system_prompt(cfg.session_file) if reads_session and resumed.left is None else None
    sends_agent_prompt = recorded is None or options.changes_prompt or options.chat
    if expand_prompt and (sends_agent_prompt or expand_recorded):
        prompt_spec = expand(prompt_spec, cfg, trace=trace)
    system = prompt_spec.system if sends_agent_prompt else recorded
    return SettledRun(config=cfg, system=system, prompt_spec=prompt_spec, registry=registry,
                      resume=resumed, recorded_system=recorded, effort=effort)


# The ways a run starts (`settle_for`).
REPL, PROMPT, COMMIT, COMPACT, BENCH = "repl", "headless", "commit", "compact", "bench"


def settle_for(mode: str, cfg: Any, *, resumed: Resume, reasoning: str | None = None,
               expand_prompt: bool = True, trace: list | None = None) -> SettledRun:
    """The settled run a start in ``mode`` works from, for ``cfg``'s session
    as `resume` read it. ``reasoning`` is the run's --reasoning, checked.

    Every mode but PROMPT and COMPACT lets a jsrc `MODEL` keep agent.yaml's
    out. The REPL resolves the agent and login layers every turn, and expands
    the agent's prompt even when the session sends its recorded one. A
    benchmark expands its prompt where each case runs. In the other modes
    agent.yaml's reasoning is left out when the stamp of the agent's own
    session or --reasoning sets the effort, and always in COMMIT.
    Raises `RunNotSettled`."""
    if mode == REPL:
        return settle(cfg, resumed=resumed, config_pins=True, layered=False, expand_recorded=True,
                      expand_prompt=expand_prompt, trace=trace)
    if mode == BENCH:
        return settle(cfg, model=resumed.model, reasoning=reasoning, config_pins=True, expand_prompt=False)
    return settle(cfg, reasoning=reasoning, resumed=resumed, config_pins=mode == COMMIT,
                  agent_reasoning=(mode != COMMIT and reasoning is None
                                   and (resumed.stamp is None or resumed.left is not None)),
                  expand_prompt=expand_prompt, trace=trace)


def _existing(session: str | None) -> Path | None:
    """The file of the existing session ``session`` (or `JS_SESSION`) names."""
    session = session or os.environ.get("JS_SESSION")
    if not session:
        return None
    try:
        return resolve_session_file(session_store.project_folder(Path.cwd()), session)
    except (ValueError, OSError):
        return None


def session_agent(session: str | None) -> str | None:
    """The agent the existing session ``session`` (or `JS_SESSION`) names is
    with; None for none, for one that is gone, and for a --chat run without a
    persona."""
    path = _existing(session)
    agent = session_catalog.last_agent(path) if path is not None else None
    return None if agent == session_catalog.NO_AGENT or agent_gone(agent) else agent


def agent_gone(agent: str | None, cwd: str | None = None) -> bool:
    """Whether no agent has the name ``agent`` any more, for a run in ``cwd``."""
    try:
        return agent is not None and not any(
            directory.is_dir() for directory in paths.agent_dirs(agent, paths.agent_roots(Path(cwd) if cwd else None)))
    except ValueError:
        return True


def inherit_session_chat(session: str | None) -> bool:
    path = _existing(session)
    if path is None or not (first_metadata(path) or {}).get("chat"):
        return False
    agent = current().agent
    restore_chat(session_agent(session) if agent in (None, session_catalog.NO_AGENT) else agent)
    return True


def from_env(
    session: str | None = None,
    *,
    save_session: bool = True,
    sources: InvocationSources = InvocationSources(),
    agent_id: str | None = None,
    chat_kind: str | None = None,
    repl: bool = False,
) -> Config:
    """The run's Config (`config.from_env`). A run that resumes a chat and
    names no agent runs the chat's, or the default one when that is gone.
    A saved run that resumes a chat a REPL has open runs read-only: on a copy
    of the chat in the scratch directory (`session_catalog.open_read_only`), so
    nothing it does reaches the held chat. The ``repl`` itself does so whoever
    holds the chat; any other run is refused one that is not a REPL's
    (`session_catalog.acquire_session`)."""
    if inherit_session_chat(session):
        agent_id = current().agent or (None if agent_id == session_catalog.NO_AGENT else agent_id)
    agent_id = agent_id or session_agent(session)
    held = _held_elsewhere(session, repl) if save_session else None
    cfg = config.from_env(
        save_session=save_session and held is None,
        sources=sources,
        session=session,
        agent_id=agent_id,
        chat_kind=chat_kind,
    )
    if held is None:
        return cfg
    copy = session_catalog.open_read_only(cfg.session_file, held)
    return replace(cfg, session_file=copy)


def _held_elsewhere(session: str | None, repl: bool) -> int | None:
    """The pid of another process holding the existing chat ``session`` (or
    `JS_SESSION`) names; None when it names none, no other process holds it, or
    one that is no REPL does and this is no ``repl`` either."""
    path = _existing(session)
    held = session_catalog.holder(path) if path is not None and path.is_file() else None
    if held is None or repl:
        return held
    # The run that holds a chat writes the last start record, just after it took the chat.
    time.sleep(0.05)
    return held if (session_text.current(path).start or {}).get("mode") == "repl" else None
