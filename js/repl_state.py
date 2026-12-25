"""The REPL's live state for one session (`repl.live_state` builds it), the
assembly a session runs with and the command-table row (`Command`), what
carries live settings into the state, and the `on` events a state emits."""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Coroutine, Iterable
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

from . import (
    events,
    login_defaults,
    messages as msgs,
    model_roles,
    network_display,
    providers,
    routing,
    run_assembly,
    runtime,
    settings as _settings,
    turn_settings,
)
from .compaction import AutoCompactState
from .config import Config, _norm_effort, apply_route, configured_asks
from .toolkit import policy as tool_policy

if TYPE_CHECKING:
    from pathlib import Path

    from .agents_view import AgentsView
    from .keys import Keymap
    from .mcp.host import MCPHost
    from .persona import PromptSpec
    from .repl import Turns
    from .session_picker import SessionTarget
    from .subagent_windows import SubagentWindows
    from .toolkit.registry import ToolRegistry


@dataclass(slots=True)
class ReplState:
    """What one REPL session holds between turns and commands."""

    # The conversation and the system prompt it is sent with.
    messages: list[dict] = field(default_factory=list)
    system: str = ""
    # What the route is resolved from (`routing.resolve`), in order: the asks
    # the run started with (None: the session Config's), then what /set and
    # /model asked for since.
    asked: tuple[routing.Ask, ...] | None = None
    # The route fields a `/set KEY ""` empties, of what the settings ask.
    emptied: frozenset[str] = frozenset()
    typed: tuple[routing.Ask, ...] = ()
    # The last /model while its model list is read; None once a model was chosen.
    asking: routing.Ask | None = None
    # The live settings store /set, /fset and the config files' startup run write.
    settings: dict = field(default_factory=dict)
    # The `/set` and resumed-session layers of the login-default settings.
    live_set: dict = field(default_factory=dict)
    live_resume: dict = field(default_factory=dict)
    # What `/save` compares against: settings, /fset entries, rc lines, model.
    saved: dict | None = None
    # The settings files the REPL re-reads when one changes (`js.settings_watch`).
    settings_watch: Any = None
    prompt_spec: PromptSpec | None = None
    tool_selectors: tuple[str, ...] = ()
    tool_registry: ToolRegistry | None = None
    events: events.EventHooks = field(default_factory=events.EventHooks)
    # What the chat's turns report to and draw through.
    telemetry: runtime.Telemetry | None = None
    aliases: dict[str, str] = field(default_factory=dict)
    # Set when the history holds nothing of the last turn: the line it was of,
    # "" when js began that turn or the line is back in the input line.
    left_out: str | None = None
    # Reminders queued for the next user message.
    pending_notes: list[str] = field(default_factory=list)
    # What `/say` and `/echo` lines of the jsrc run left for the REPL to send
    # and to show once it is up.
    to_say: list[str] = field(default_factory=list)
    to_show: list[str] = field(default_factory=list)
    # The tools the model last saw, while a `/tools` note waits in pending_notes.
    tools_seen: list[str] = field(default_factory=list)
    auto_compact: AutoCompactState = field(default_factory=AutoCompactState)
    # The files `/load` and the jsrc run are reading, innermost last.
    load_stack: tuple[Path, ...] = ()
    # True while the startup run of the jsrc files runs.
    rc_replay: bool = False
    # While the jsrc replays: what the files before the running one set, the
    # value its `set -KEY` falls back to.
    rc_baseline: dict | None = None
    mcp_host: MCPHost | None = None
    # Set once the eager MCP servers the REPL connects as it starts are up
    # (`repl_agent_commands.connect_eager_mcp`); None when it connects none.
    mcp_eager_ready: threading.Event | None = None
    keymap: Keymap | None = None
    # --debug-file: the request trace goes here too, beside the autolog.
    debug_file: Path | None = None
    # The subagent windows, while the screen is up.
    windows: SubagentWindows | None = None
    # The agents view (`js.agents_view.AgentsView`), while the screen is up.
    agents_view: AgentsView | None = None
    # The main turns and the sent lines that wait for one, while the REPL runs.
    turns: Turns | None = None
    running: bool = True
    # The session `/session` chose to continue in.
    switch_session: SessionTarget | None = None
    # When this REPL run started (epoch): what /stats and the exit summary cover.
    started: float = field(default_factory=time.time)
    # The run named its endpoint (-u): the resume command names it too.
    explicit_endpoint: bool = False

    def config_now(self, cfg: Config) -> Config:
        """The Config the session is on: ``cfg``, an earlier one, until the
        REPL runs, then the one `/agent` changes. For what waited since it
        was given ``cfg``."""
        return cfg if self.turns is None else self.turns.cfg

    def config_for_turn(self, cfg: Config) -> Config:
        """The Config a turn started now runs with: ``cfg`` on the live route
        and settings, and the login-default settings resolved over every layer
        (login_defaults)."""
        asks = self.asks(cfg)
        active = apply_route(cfg, routing.resolve(asks), settings=self.settings, asks=asks)
        agent_default, agent = login_defaults.agent_layers(self.prompt_spec)
        return login_defaults.for_turn(active.changed(
            **turn_settings.project(self.settings, fallback=active),
            settings=self.settings,
            reasoning_effort=live_reasoning_effort(self.settings, active.reasoning_effort),
            layer_agent_default=agent_default,
            layer_agent=agent,
            layer_set=dict(self.live_set),
            layer_resume=dict(self.live_resume),
        ))

    def asks(self, cfg: Config) -> tuple[routing.Ask, ...]:
        """Everything the route of a turn started now is resolved from, the
        roles as the live settings have them. A role in MODEL that they give
        other models is named again, over the settings' PROVIDER and URL."""
        given, rest = routing.of_settings(self.loaded(cfg))
        for name in self.emptied:
            given = routing.without(given, name)
        roles, role = model_roles.table(self.settings), routing.settings_model(given).model
        if model_roles.changed_role(role, given[0].roles, roles):
            given = (*routing.without(given, "model"), routing.Ask(routing.CONFIG, model=role))
        return (routing.changed(given[0], roles=roles), *given[1:], *rest, *self.typed)

    def loaded(self, cfg: Config) -> tuple[routing.Ask, ...]:
        """The asks the run started with, first what its settings ask."""
        return routing.asks_of(cfg) if self.asked is None else self.asked

    def route(self, cfg: Config) -> routing.ModelRoute:
        """The route a turn started now takes. One without a login for its
        model's provider has no provider (`ModelRoute.unlogged`), and its
        turn is refused when it sends."""
        return routing.resolve(self.asks(cfg))

    async def read_lists(self, cfg: Config) -> None:
        """Fetch the model lists the route's short name still waits for
        (`ModelRoute.unread`), off the loop."""
        await asyncio.to_thread(routing.resolve, self.asks(cfg), fetch=True)


def live_reasoning_effort(live_settings: dict, default: str | None) -> str | None:
    """The live EFFORT setting, normalized; ``default`` when it is unset or not a string."""
    raw = _settings.get_dotted(live_settings, ("EFFORT",), None)
    if isinstance(raw, str):
        return _norm_effort(raw)
    return default


QUIT_WORDS = ("exit", "quit", ":q")  # quit without the leading '/'


# What a command returns: what went wrong or None, or, when it has something
# slow to wait for, a coroutine that gives that once it is over.
Outcome = str | None | Coroutine[Any, Any, str | None]


def disabled_skills(state: ReplState) -> tuple[str, ...]:
    """The SKILLS_DISABLED names in the live settings."""
    return turn_settings.project(state.settings)["skills_disabled"]


def _typed(asks: Iterable[routing.Ask]) -> set[str]:
    """The route fields the /set lines among ``asks`` hold."""
    return {name for ask in asks if ask.source == routing.SET for name in routing.FIELDS.values() if getattr(ask, name)}


def _without(asks: Iterable[routing.Ask], *names: str) -> list[routing.Ask]:
    """``asks`` without each /set of one of the fields ``names``."""
    return [ask for ask in asks if not _typed([ask]) & set(names)]


def ask_route(state: ReplState, cfg: Config, typed: Iterable[routing.Ask]) -> None:
    """Make ``typed`` what was asked of the route since the start. A URL or
    key /set before the route moved to another provider or URL is forgotten,
    in the settings store too: it belongs to the endpoint it was set with. So
    is an effort when the chat moves to a role that brings its own."""
    before, was = _typed(state.typed), state.route(cfg).pick
    state.typed = tuple(typed)
    route = state.route(cfg)
    sources, pick = route.sources, route.pick
    state.typed = tuple(_without(state.typed, *(
        routing.FIELDS[key] for key in ("BASE_URL", "API_KEY") if sources.get(key) != routing.SET)))
    baseline = cfg.settings if isinstance(cfg.settings, dict) else {}
    for key, name in routing.FIELDS.items():
        if name in before - _typed(state.typed):
            state.settings[key] = baseline.get(key)
    if pick is not None and pick.effort and (was is None or was.role != pick.role):
        state.live_set, state.live_resume = ({key: value for key, value in layer.items() if key != "EFFORT"}
                                             for layer in (state.live_set, state.live_resume))
        state.settings["EFFORT"] = baseline.get("EFFORT")


def set_route(state: ReplState, cfg: Config, key: str, *, unset: bool) -> None:
    """A typed `/set KEY value`, which the store holds now, or `/set -KEY`
    (``unset``): that takes each /set of KEY back out, and with PROVIDER or
    BASE_URL each URL and key set after it, which went with it."""
    name, value = routing.FIELDS[key], state.settings.get(key) or None
    if name == "model":
        state.asking = None
    if value is not None and not unset:
        typed = [*state.typed, routing.Ask(routing.SET, here=True, **{name: value})]
        state.emptied -= {name}
        if name == "api_key":
            typed[-1] = routing.key_kept((*state.asks(cfg), typed[-1]), model_roles.table(state.settings))
    else:
        at = next((at for at, ask in enumerate(state.typed) if name in _typed([ask])), len(state.typed))
        typed = [*state.typed[:at], *_without(state.typed[at:], name, *routing.FOLLOWS.get(name, ()))]
        if name == "model":
            # The store held the picked model as it holds a /set one.
            typed = [ask for ask in typed if ask.source != routing.PICK]
        else:
            # `/set KEY ""` empties what the run loaded; `/set -KEY` puts it back.
            state.emptied = state.emptied - {name} if unset else state.emptied | {name}
    ask_route(state, cfg, typed)
    state.settings[key] = value


def reload_route(state: ReplState, cfg: Config, keys: Iterable[str], asks: Iterable[routing.Ask]) -> None:
    """The settings files changed ``keys``, as the store has them now, and ask
    ``asks`` of the route. A new URL or key stands where the old one did; a
    new MODEL or PROVIDER, with the URL it goes with, comes over what was
    chosen since the start, but for a PROVIDER the settings' own MODEL leaves."""
    given = configured_asks(asks, state.settings, explicit_endpoint=state.explicit_endpoint)
    rest = routing.of_settings(state.loaded(cfg))[1]
    if rest and rest[0].source == routing.MODEL_FLAG:
        given = routing.flag_key_for(given, rest[0])
    state.asked = (*given, *rest)
    changed = {name: value for key, name in routing.FIELDS.items() if key in keys
               if (value := state.settings.get(key) or None) or name != "model"}
    if not changed:
        return
    if "model" in changed:
        state.asking = None
    state.emptied -= changed.keys()
    typed = [replace(ask, **dict.fromkeys(changed)) if ask.source in (routing.SET, routing.CONFIG) else ask
             for ask in state.typed]
    over = {name: changed[name] for name in ("model", "provider_id") if changed.get(name)}
    if "provider_id" in over:
        route = routing.resolve(given)
        if route.provider_id != providers.normalize_provider_id(over["provider_id"]):
            del over["provider_id"]
        elif "BASE_URL" in route.sources:
            over["base_url"] = route.base_url
    ask_route(state, cfg, [*typed, routing.Ask(routing.CONFIG, here=True, **over)])


def sync_tool_registry_from_live_settings(cfg: Config, state: ReplState) -> Exception | None:
    """Rebuild the live registry; the error when it could not be rebuilt.
    The agent load already printed the unmatched-entry notices; a tools.yaml
    that no longer resolves, or a tool description that cannot be read,
    keeps the current registry and prints one line."""
    selectors = state.tool_selectors
    spec = state.prompt_spec
    aliases, starts, read_only = (spec.tool_aliases, spec.subagents, spec.read_only) if spec is not None else ({}, None, False)
    try:
        state.tool_registry = run_assembly.registry_for(state.config_for_turn(cfg)).select(
            selectors, warn=False, tool_aliases=aliases, subagents=starts, read_only=read_only,
        )
    except (tool_policy.ToolPolicyError, ValueError, OSError) as exc:
        msgs.say(msgs.TOOL_SURFACE_KEPT, error=exc)
        return exc
    return None


async def emit_repl_event(state: ReplState, telemetry: runtime.Telemetry, event: str, **payload) -> events.EventEmission:
    """Raise ``event`` to the `on` handlers, the event loop free while a command of theirs runs."""
    return events.recorded(await state.events.emit_waiting(event, **payload), telemetry)


async def say_failed(state: ReplState, telemetry: runtime.Telemetry, error: BaseException, *,
                     file: Any = None) -> None:
    """Raise `error` for what ended a turn, unless the turn did, and say it
    unless a `^` handler of the event keeps that back."""
    if not events.was_raised(error):
        await emit_repl_event(state, telemetry, "error", **network_display.error_payload(error))
    if not state.events.keeps_back("FAILED"):
        msgs.say(msgs.FAILED, file=file, flush=True, error=network_display.error_text(error))


def session_payload(state: ReplState, cfg: Config) -> dict[str, Any]:
    """What session_start and session_end say of the session ``state`` runs."""
    return {
        "session": str(cfg.session_file),
        "agent": cfg.agent_id,
        "model": state.route(cfg).model,
        "cwd": str(runtime.T.STOCK_CONTEXT.cwd),
        "messages": len(state.messages),
    }
