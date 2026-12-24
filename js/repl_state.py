"""The REPL's live state for one session (`repl.live_state` builds it), the
assembly a session runs with and the command-table row (`Command`), what
carries live settings into the state, and the `on` events a state emits."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Coroutine, Iterable
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

from . import (
    events,
    login_defaults,
    messages as msgs,
    routing,
    run_assembly,
    runtime,
    settings as _settings,
    turn_settings,
)
from .compaction import AutoCompactState
from .config import Config, _norm_effort, apply_route
from .toolkit import policy as tool_policy

if TYPE_CHECKING:
    from pathlib import Path

    from .agents_view import AgentsView
    from .keys import Keymap
    from .mcp.host import MCPHost
    from .persona import PromptSpec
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
    typed: tuple[routing.Ask, ...] = ()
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
    events: events.EventHooks | None = None
    aliases: dict[str, str] = field(default_factory=dict)
    # Reminders queued for the next user message.
    pending_notes: list[str] = field(default_factory=list)
    # The tools the model last saw, while a `/tools` note waits in pending_notes.
    tools_seen: list[str] = field(default_factory=list)
    auto_compact: AutoCompactState = field(default_factory=AutoCompactState)
    # The files `/load` and the jsrc run are reading, innermost last.
    load_stack: list = field(default_factory=list)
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
    # Runs a coroutine on the screen's loop, while the screen is up.
    schedule_on_screen: Callable[[Coroutine], None] | None = None
    # Drops the prompts queued behind the running turn and the lines typed to
    # steer it, and returns how many. Set while the REPL runs; the queue is the
    # loop's, so this is called on the loop thread.
    drop_pending: Callable[[], int] | None = None
    running: bool = True
    # The session `/session` chose to continue in.
    switch_session: SessionTarget | None = None
    # When this REPL run started (epoch): what /stats and the exit summary cover.
    started: float = field(default_factory=time.time)
    # The run named its endpoint (-u): the resume command names it too.
    explicit_endpoint: bool = False

    def config_for_turn(self, cfg: Config) -> Config:
        """The Config a turn started now runs with: ``cfg`` on the live route
        and settings, and the login-default settings resolved over every layer
        (login_defaults)."""
        asks = self.asks(cfg)
        active = apply_route(cfg, routing.resolve(asks), settings=self.settings, asks=asks)
        agent_default, agent = login_defaults.agent_layers(self.prompt_spec)
        return login_defaults.for_turn(replace(
            active,
            **turn_settings.project(self.settings, fallback=active),
            settings=self.settings,
            reasoning_effort=live_reasoning_effort(self.settings, active.reasoning_effort),
            layer_agent_default=agent_default,
            layer_agent=agent,
            layer_set=dict(self.live_set),
            layer_resume=dict(self.live_resume),
        ))

    def asks(self, cfg: Config) -> tuple[routing.Ask, ...]:
        """Everything the route of a turn started now is resolved from."""
        return (*self.loaded(cfg), *self.typed)

    def loaded(self, cfg: Config) -> tuple[routing.Ask, ...]:
        """The asks the run started with, first what its settings ask."""
        return routing.asks_of(cfg) if self.asked is None else self.asked

    def route(self, cfg: Config) -> routing.ModelRoute:
        """The route a turn started now takes. One without a login for its
        model's provider has no provider (`ModelRoute.unlogged`), and its
        turn is refused when it sends."""
        return routing.resolve(self.asks(cfg))


def live_reasoning_effort(live_settings: dict, default: str | None) -> str | None:
    """The live EFFORT setting, normalized; ``default`` when it is unset or not a string."""
    raw = _settings.get_dotted(live_settings, ("EFFORT",), None)
    if isinstance(raw, str):
        return _norm_effort(raw)
    return default


QUIT_WORDS = ("exit", "quit", ":q")  # quit without the leading '/'


@dataclass(frozen=True)
class Command:
    """One command: ``run(arg, state, cfg)`` returns an error string or None."""

    run: Callable[[str, ReplState | None, Config], str | None]
    usage: str
    doc: msgs.Message
    complete: str | None = None  # argument completion source (see replcomplete)
    turn_state: bool = False     # clears/rotates/compacts the live message list
    # Reads and changes no REPL state: runs with a ``state`` of None, as an
    # `on` handler of a run outside the REPL.
    stands_alone: bool = False


# Orders the async REPL's live-state writes against turn starts. A command holds
# it for its whole run on its executor thread; a turn takes its cfg snapshot under
# it, also off the loop thread (repl._live_cfg_snapshot), so a command that waits on
# the loop (a modal picker) never deadlocks it and a slow command never stalls input.
LIVE_STATE_LOCK = threading.Lock()


def queue_note(state: ReplState, note: str) -> None:
    state.pending_notes.append(note)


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
    in the settings store too: it belongs to the endpoint it was set with."""
    before = _typed(state.typed)
    state.typed = tuple(typed)
    sources = state.route(cfg).sources
    state.typed = tuple(_without(state.typed, *(
        routing.FIELDS[key] for key in ("BASE_URL", "API_KEY") if sources.get(key) != routing.SET)))
    baseline = cfg.settings if isinstance(cfg.settings, dict) else {}
    for key, name in routing.FIELDS.items():
        if name in before - _typed(state.typed):
            state.settings[key] = baseline.get(key)


def set_route(state: ReplState, cfg: Config, key: str, *, unset: bool) -> None:
    """A typed `/set KEY value`, which the store holds now, or `/set -KEY`
    (``unset``): that takes each /set of KEY back out, and with PROVIDER or
    BASE_URL each URL and key set after it, which went with it."""
    name, value = routing.FIELDS[key], state.settings.get(key) or None
    if value is not None and not unset:
        typed = [*state.typed, routing.Ask(routing.SET, here=True, **{name: value})]
    else:
        at = next((at for at, ask in enumerate(state.typed) if name in _typed([ask])), len(state.typed))
        follows = {"provider_id": ("base_url", "api_key"), "base_url": ("api_key",)}.get(name, ())
        typed = [*state.typed[:at], *_without(state.typed[at:], name, *follows)]
        if name == "model":
            # The store held the picked model as it holds a /set one.
            typed = [ask for ask in typed if ask.source != routing.PICK]
        elif value is not None or not unset:
            # `/set KEY ""` empties what the run loaded; `/set -KEY` puts it back.
            first, *rest = state.loaded(cfg)
            state.asked = (replace(first, **{name: value}), *rest)
    ask_route(state, cfg, typed)
    state.settings[key] = value


def reload_route(state: ReplState, cfg: Config, keys: Iterable[str]) -> None:
    """The settings files changed ``keys``, as the store has them now. A new
    URL or key stands where the old one did; a new MODEL or PROVIDER, with the
    URL and key it goes with, comes over what was chosen since the start."""
    new = {name: state.settings.get(key) or None for key, name in routing.FIELDS.items()}
    changed = {name: new[name] for key, name in routing.FIELDS.items() if key in keys}
    if "model" in changed and not changed["model"]:
        del changed["model"]
    if not changed:
        return
    first, *rest = state.loaded(cfg)
    if "model" in changed:
        first = replace(first, source=routing.CONFIG, whole=False)
    state.asked = (replace(first, **changed), *rest)
    typed = [replace(ask, **dict.fromkeys(changed)) if ask.source in (routing.SET, routing.CONFIG) else ask
             for ask in state.typed]
    over = {name: changed[name] for name in ("model", "provider_id") if changed.get(name)}
    if "provider_id" in over:
        over |= {"base_url": new["base_url"], "api_key": new["api_key"]}
    ask_route(state, cfg, [*typed, routing.Ask(routing.CONFIG, here=True, **over)])


def sync_tool_registry_from_live_settings(cfg: Config, state: ReplState) -> Exception | None:
    """Rebuild the live registry; the error when it could not be rebuilt.
    The agent load already printed the unmatched-entry notices; a tools.yaml
    that no longer resolves, or a tool description that cannot be read,
    keeps the current registry and prints one line."""
    selectors = state.tool_selectors
    aliases = state.prompt_spec.tool_aliases if state.prompt_spec is not None else {}
    starts = state.prompt_spec.subagents if state.prompt_spec is not None else None
    try:
        state.tool_registry = run_assembly.registry_for(state.config_for_turn(cfg)).select(
            selectors, warn=False, tool_aliases=aliases, subagents=starts,
        )
    except (tool_policy.ToolPolicyError, ValueError, OSError) as exc:
        msgs.say(msgs.TOOL_SURFACE_KEPT, error=exc)
        return exc
    return None


def emit_repl_event(
    state: ReplState,
    telemetry: runtime.Telemetry,
    event: str,
    **payload,
) -> events.EventEmission:
    hook_table = state.events
    if hook_table is None:
        return events.EventEmission(event=event, payload=dict(payload), hooks=[])
    emission = hook_table.emit(event, **payload)
    for result in emission.results:
        if result.error:
            telemetry.event(
                "event_handler_error",
                event=emission.event,
                handler=result.hook.handler,
                error=result.error,
            )
    return emission


def emit_session_event(state: ReplState, telemetry: runtime.Telemetry, cfg: Config, event: str) -> None:
    """session_start or session_end for the REPL session ``state`` runs."""
    emit_repl_event(
        state, telemetry, event,
        session=str(cfg.session_file),
        agent=cfg.agent_id,
        model=state.route(cfg).model,
        cwd=str(runtime.T.STOCK_CONTEXT.cwd),
        messages=len(state.messages),
    )
