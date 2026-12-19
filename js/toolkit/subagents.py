"""Subagent delegation (task, the subagent gate). A task call runs only the
agents under `subagents/` (`NAMESPACE`, `callable_agent`)."""

from __future__ import annotations

import asyncio
import functools
import inspect
import os
import re
import threading
import time
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, replace
from fnmatch import fnmatchcase
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from .. import (
    board,
    board_watch,
    config,
    login_defaults,
    memory,
    observer,
    oslock,
    output,
    owning_loop,
    paths,
    session_store,
    settings as _settings,
    snippets,
    supervisor,
    swarm,
    turn_settings as _turn_settings,
)
from ..events import RefusableOnly
from ..mcp_config import resolve as resolve_mcp
from ..session_catalog import record_session_start
from ..text_bytes import byte_size, cap_text
from ..toolkit import subagent_gate
from ..usage import session_key
from . import bus_tools, discovery, subagent_budget, task_jobs, task_tree
from .core import CancelledWithResult, Tool, ToolContext
from .descriptions import load_description, load_parameter_description
from .presentation import BookkeepingText, Presentation, Row, outcome
from .sanitize import int_or_default, text_or_default
from .terminal import close_terminal_sessions

if TYPE_CHECKING:
    from ..routing import ModelRoute


@dataclass(frozen=True)
class SubagentAssembly:
    """Services and output policy shared by a parent's delegated turns."""

    config_factory: Any = None
    registry_factory: Any = None
    worker: Any = None
    turn: Any = None
    write_latest: Any = None
    suppress_output: bool = True


@dataclass
class _FanOut:
    """What the subagents of one task call share: whether one of them has
    said that no window was free for it."""

    told_no_window: bool = False


@dataclass(frozen=True)
class _Launch:
    """How the running subagent was launched: ``kind`` "task" (the task
    tool) or "background" (task with background=true); the ``label`` its
    caller gave it, "" for none; the ``fan_out`` it is one of."""

    kind: str = "task"
    label: str = ""
    fan_out: _FanOut | None = None
    # A finished subagent run again (`task` send): its model and effort are
    # the ones it ran on, whoever runs it again.
    resumed: bool = False


# Set in the coroutine each fan-out schedules, so it is the launching call's.
_LAUNCH: ContextVar[_Launch] = ContextVar("js_subagent_launch", default=_Launch())

# Opens a window for a subagent this context launches: called with the
# subagent_start fields, it returns the window (`subagent_windows.SubagentWindow`)
# or None when none is free. The REPL screen sets it; None means no windows.
window_opener: ContextVar[Any] = ContextVar("js_subagent_window_opener", default=None)


# The subagent turns running now, on every loop and at any depth. Each runs
# on the settings its subagent started with.
_running = 0
_running_lock = threading.Lock()


@contextmanager
def _running_turn():
    """Count the body as a running subagent turn."""
    global _running
    with _running_lock:
        _running += 1
    try:
        yield
    finally:
        with _running_lock:
            _running -= 1


def running_count() -> int:
    """How many subagent turns are running now."""
    return _running


def _route(model: str, provider: str | None) -> str:
    """``provider/model`` as a route names it; the model alone when it already
    carries the provider or there is none."""
    if not provider or model.startswith(f"{provider}/"):
        return model
    return f"{provider}/{model}"


def _tool_count(registry: Any) -> int:
    try:
        return len(registry.openai_specs())
    except Exception:  # noqa: BLE001 - a registry stub has no specs
        return 0


def _sent_effort(cfg: Any, reasoning: str = "") -> str | None:
    """The effort a child's requests send: the task call's ``reasoning``,
    which each turn is told, else what its layers resolve to."""
    from ..runtime import with_login_defaults

    return reasoning or with_login_defaults(cfg, None, None, None).reasoning_effort


def _launch_fields(idx: int, total: int, agent: str, cfg: Any, registry: Any, prompt: str,
                   why: dict[str, Any] | None = None, reasoning: str = "") -> dict[str, Any]:
    """What the subagent_start event says of a child about to run: what it
    is for, its own model, the effort its requests send, its tools and its
    session, and ``why``: its depth, where its model and effort came from
    and how full its tree is."""
    effort = _sent_effort(cfg, reasoning)
    session = Path(cfg.session_file)
    saved = session != Path(os.devnull)
    launch = _LAUNCH.get()
    return {
        "agent": agent,
        "kind": launch.kind,
        "label": task_jobs.task_label(launch.label or prompt),
        # Its handle in the task tree, set once it has one, and the run's path.
        "handle": "",
        "path": session_store.run_path(session) if saved else agent,
        "index": idx,
        "total": total,
        "model": cfg.model,
        "provider": cfg.provider_id,
        "route": _route(cfg.model, cfg.provider_id),
        "effort": effort or "",
        "tools": _tool_count(registry),
        "session": session_store.chat_label(session) if saved else "",
        "session_file": str(session) if saved else "",
        **(why or {}),
    }


def choose_model(parent_cfg: Any, prompt_spec: Any, model: str = "") -> tuple[str, str]:
    """The model a subagent runs on and where it came from, the first of:

    1. ``model``, the main agent's task call ("task");
    2. its agent.yaml `model:` ("agent.yaml"), unless SUBAGENT_INHERIT_MODEL;
    3. the model the parent's turn runs on ("parent"): its /model switch or
       the model its own start chose included.

    Only the main agent's call names a model (`_prepare_fan_out` refuses one
    elsewhere), so a tree under one call runs on the model that call chose
    unless an agent.yaml names its own."""
    if model:
        return model, "task"
    agent_model = getattr(prompt_spec, "model", "") or ""
    if agent_model and not getattr(parent_cfg, "prefer_inherit", False):
        return agent_model, "agent.yaml"
    return parent_cfg.model, "parent"


# Where a resolved EFFORT came from, by `login_defaults` layer.
_EFFORT_LAYER_SOURCE = {"agent default": "agent.yaml", "server": "login", "model": "login"}


def _effort_from(cfg: Any, prompt_spec: Any, reasoning: str) -> str:
    """Where a subagent's effort came from: "task", "env", "flag", "set",
    "agent.yaml", "parent", or below those "jsrc", "login" or "default"."""
    if reasoning:
        return "task"
    own = getattr(prompt_spec, "reasoning_effort", None) is not None
    if getattr(cfg, "layer_jsrc", None) is None:
        return "agent.yaml" if own else "parent"
    source = login_defaults.sources_of(cfg).get("EFFORT")
    if source == "agent":
        return "agent.yaml" if own else "parent"
    return _EFFORT_LAYER_SOURCE.get(source, source or "default")


def _depth_cap(context: Any) -> int:
    """SUBAGENT_DEPTH_MAX as ``context`` has it."""
    return int_or_default(getattr(context, "task_max_depth", None),
                          _settings.default_value("SUBAGENT_DEPTH_MAX"), minimum=1)


def _without_fan_out(registry: Any) -> Any:
    """``registry`` without the tools that start subagents: the surface of a
    subagent at the deepest level."""
    keep = frozenset(tool.name for tool in registry.tools if not is_fan_out_handler(tool.handler))
    return registry if len(keep) == len(registry.tools) else registry.within(keep)


def _starts_subagents(registry: Any) -> bool:
    return any(is_fan_out_handler(tool.handler) for tool in getattr(registry, "tools", ()))


def _place_note(total: int, parent: ToolContext, tree: tuple[int, int], delegates: bool,
                on_board: bool = False) -> str:
    """The note a subagent's system prompt opens with: who started it and
    how many with it, at what depth, when it can start subagents how many it
    may (``tree``: how many its tree holds and its cap, `subagent_budget.held`),
    and ``on_board``, what its board is for."""
    parent_agent = f"`{parent.agent_id}`" if parent.agent_id else ""
    if parent.task_depth == 0:
        who = f"the main agent ({parent_agent})" if parent_agent else "the main agent"
    else:
        who = f"{parent_agent} at depth {parent.task_depth}" if parent_agent else f"the subagent at depth {parent.task_depth}"
    budget = ""
    if delegates:
        held, cap = tree
        left = subagent_budget.room(held, cap)
        limits = (f"your tree has {max(0, cap - held)} of {cap} starts left, "
                  "shared with every agent in it, SUBAGENT_TREE_MAX") if cap > 0 else "no cap is set"
        budget = " " + snippets.render(
            "subagent-budget", LEFT="any number of" if left is None else ("no" if left == 0 else f"up to {left}"),
            LIMITS=limits).strip()
    siblings = "" if total <= 1 else f" with {total - 1} other{'s' if total > 2 else ''} in one call"
    place = snippets.render("subagent-place", PARENT=who, SIBLINGS=siblings, DEPTH=parent.task_depth + 1,
                            DEPTH_MAX=_depth_cap(parent), BUDGET=budget).strip()
    if not on_board:
        return place
    return f"{place}\n\n{snippets.render('subagent-board', PARENT=who).strip()}"


def kept_system_prompt(session_file: Path, system: str, source: str) -> str:
    """The system prompt the chat at ``session_file`` sends: the one its
    first launch recorded, so a resumed chat's cached prefix holds though its
    place note and ENV block are new; ``system`` is recorded when none is.
    When the agent's prompt files (``source``) changed since the last launch,
    the chat gets the one note the REPL gives for it. For a subagent and a
    swarm agent, whose prompts are assembled at each launch."""
    recorded = memory.load_system_prompt(session_file)
    changed = memory.record_prompt_seen(session_file, source)
    if recorded is None:
        memory.append_system_prompt(session_file, system)
        return system
    if changed:
        memory.append_message(session_file, {"role": "user", "content": snippets.render("prompt-changed")})
    return recorded


def _task_text(item: Any) -> str:
    return str(item).strip()


class _Unshown:
    """The sink of a subagent shown nowhere: its kernel cells and notes are
    dropped; every other event goes on to ``sink``."""

    DROPPED = frozenset({"kernel_execution", "kernel_note"})

    def __init__(self, sink: output.Sink) -> None:
        self._sink = sink

    def emit(self, event: output.OutputEvent) -> None:
        if event.name not in self.DROPPED:
            self._sink.emit(event)


def _child_context(parent: ToolContext, registry: Any, agent: str) -> ToolContext:
    # A subagent gets its own kernel (kernel_session stays None) but the
    # parent's per-turn settings, which it keeps while it runs.
    child = ToolContext(cwd=parent.cwd, model=parent.model, **_turn_settings.inherit(parent))
    child.subagent_assembly = parent.subagent_assembly
    child.tool_registry = registry
    child.tool_ceiling = parent.tool_ceiling
    child.agent_id = agent
    child.task_depth = parent.task_depth + 1
    if child.tool_ceiling is not None:
        # A surface held to a list still has its board.
        child.tool_ceiling = child.tool_ceiling | bus_tools.BOARD_TOOLS
    return child


def _session_file_for_id(agent_dir: Path, sessions_dir: Path, session_id: str, *, write_latest=None) -> Path:
    """The session file of the subagent chat ``session_id`` names in
    ``sessions_dir`` (a parent chat's `agents/`): a chat name as the task
    result gave it, used as given, or an absolute path to a chat inside it.
    The chat is made when it is not there."""
    raw = Path(session_id).expanduser()
    if not raw.is_absolute():
        session_store.check_name(str(session_id))
    chat = raw if raw.is_absolute() else sessions_dir / raw
    resolved = chat.resolve(strict=False)
    if not str(session_id).strip() or not resolved.is_relative_to(sessions_dir.resolve(strict=False)) \
            or resolved == sessions_dir.resolve(strict=False):
        raise ValueError(f"session must name a chat inside {sessions_dir}: {session_id}")
    path = session_store.session_file_of(chat)
    session_store.restore_rotated(path)
    path = session_store.named(chat.parent, chat.name)
    (session_store.write_latest if write_latest is None else write_latest)(agent_dir, path)
    return path


def _reserve_worker_session(agent_dir: Path, parent_chat: Path, agent: str, *, write_latest=None) -> Path:
    session_file = session_store.claim_subagent(parent_chat, agent)
    (session_store.write_latest if write_latest is None else write_latest)(agent_dir, session_file)
    return session_file


@contextmanager
def worker_session(session_file: Path):
    """Hold one worker's conversation through replay, execution and
    persistence: its chat's directory, held alone (`oslock.hold_chat`)."""
    if session_file == Path(os.devnull):
        yield
        return
    chat = session_store.chat_of(session_file.resolve())
    if chat.is_relative_to(paths.home()):
        oslock.hold_home(paths.home())
    try:
        hold = oslock.hold_chat(chat, oslock.EXCLUSIVE, wait=False)
        hold.__enter__()
    except oslock.Busy as exc:
        raise ValueError(f"worker session is already running: {session_file}") from exc
    try:
        yield
    finally:
        hold.__exit__(None, None, None)


def _agent_cfg(parent_cfg: Any, agent: str, session_id: str | None, *, write_latest=None) -> Any:
    from .. import persona as P
    from ..cli_options import current

    # The per-agent data dir holds that agent's latest.json and input history.
    # A subagent run is filed in its parent chat's `agents/`; a parent that is
    # not saved has children that are not saved either. MCP
    # policy is an agent authorization boundary, so resolve it for the child
    # from the merged settings instead of copying the parent's already-resolved
    # policy.
    agents_root = parent_cfg.agent_dir.parent
    agent_dir = agents_root / agent
    parent_file = Path(parent_cfg.session_file)
    if parent_file == Path(os.devnull):
        sessions_dir = parent_cfg.sessions_dir
        session_file = parent_file
    else:
        parent_chat = session_store.chat_of(parent_file)
        sessions_dir = parent_chat / paths.AGENTS_DIR
        session_file = (_session_file_for_id(agent_dir, sessions_dir, session_id, write_latest=write_latest) if session_id
                        else _reserve_worker_session(agent_dir, parent_chat, agent, write_latest=write_latest))
    debug_enabled = _settings.live_bool_setting(
        parent_cfg.settings, ("DEBUG_LOG",), parent_cfg.debug_log is not None)
    return replace(
        parent_cfg,
        agent_id=agent,
        agent_dir=agent_dir,
        sessions_dir=sessions_dir,
        session_file=session_file,
        debug_log=config.events_log(session_file, agent) if debug_enabled else None,
        prompts_dir=paths.agent_dirs(agent, P.config_roots(parent_cfg)),
        # --no-mcp is the whole run's: no subagent of it has a server either.
        mcp=None if current().no_mcp else resolve_mcp(parent_cfg.settings),
    )


def agent_prompt_config(cfg: Any, agent: str) -> Any:
    from .. import persona

    return replace(cfg, agent_id=agent, prompts_dir=paths.agent_dirs(agent, persona.config_roots(cfg)))


@dataclass(frozen=True)
class ChildPlan:
    """What `plan_child` settles for one subagent before it runs, in plain
    data (str and int), so it goes into JSON and comes back equal. The
    child's Config and agent prompt, which are not JSON, come beside it."""

    # Its place in its task call: the ``idx``-th of ``total``, at ``depth``.
    idx: int
    total: int
    depth: int
    # The task as given, and the agent's full id (`subagents/coder`).
    prompt: str
    agent_id: str
    # The session file of the chat that started it, its usage chain's head.
    parent_session: str
    # The task call's effort, "" when it names none.
    reasoning: str = ""
    # Where its model and its effort came from (`choose_model`, `_effort_from`).
    model_from: str = ""
    effort_from: str = ""


def plan_child(
    idx: int,
    total: int,
    item: Any,
    parent_context: ToolContext,
    parent_cfg: Any,
    agent_id: str,
    global_session_id: str | None,
    model: str = "",
    reasoning: str = "",
    *,
    model_route: ModelRoute | None = None,
) -> tuple[ChildPlan, Any, Any] | task_jobs.WorkerFailure:
    """Settle one subagent before it runs: its agent and the model it routes
    to, its chat (reserved, the agent's latest pointer moved to it) and its
    effort. ``(plan, cfg, prompt_spec)``: the plan, the child's Config and its
    agent prompt for that model, not yet expanded; or the failure of an agent
    that does not load or a model that does not route, which starts nothing
    and leaves no chat behind."""
    from .. import run_assembly

    assembly = parent_context.subagent_assembly or SubagentAssembly()
    prompt = _task_text(item)
    if not prompt:
        return task_jobs.WorkerFailure("ERROR task is empty")

    agent = agent_id
    task_session_id = global_session_id
    # Settle the agent and its model before reserving a session or changing
    # its latest pointer: an agent that does not load, or a model that does
    # not route, starts nothing and leaves no chat behind.
    prompt_cfg = agent_prompt_config(parent_cfg, agent)
    try:
        prompt_spec = run_assembly.load_spec(prompt_cfg)
    except run_assembly.RunNotSettled as exc:
        return task_jobs.WorkerFailure(f"ERROR could not load agent {agent!r}: {exc}")
    chosen, model_from = choose_model(parent_cfg, prompt_spec, model)
    resumed = _LAUNCH.get().resumed and bool(model)
    if resumed:
        model_from = "resumed"
    routed = parent_cfg
    if model_route is not None:
        routed = config.apply_route(parent_cfg, model_route)
        model_from = "window"
    elif chosen and chosen != parent_cfg.model:
        try:
            routed = run_assembly.route(parent_cfg, chosen)
        except Exception as exc:  # noqa: BLE001 - a model that does not route is this subagent's error
            return task_jobs.WorkerFailure(f"ERROR could not run agent {agent!r} on {chosen!r} (model from {model_from}): {exc}")
    try:
        # The child's tools and persona follow its own model, not the parent's.
        prompt_spec = run_assembly.for_model(prompt_spec, replace(routed, agent_id=agent,
                                                                 prompts_dir=prompt_cfg.prompts_dir))
    except run_assembly.RunNotSettled as exc:
        return task_jobs.WorkerFailure(f"ERROR could not load agent {agent!r}: {exc}")

    cfg = _agent_cfg(routed, agent, task_session_id, write_latest=assembly.write_latest)
    # Effort, the first of: the main agent's task call `reasoning` (the turn
    # is told it below); the child's agent.yaml `reasoning:`; EFFORT from
    # env, a flag or /set; the effort the parent's turn runs with. The
    # parent's effort is the child's agent-layer EFFORT, which its agent.yaml
    # replaces; `for_child` moves a resumed parent's stamp out of the resume
    # layer so it cannot beat agent.yaml.
    cfg = login_defaults.for_child(cfg)
    parent_effort = getattr(parent_cfg, "reasoning_effort", None)
    if parent_effort is not None:
        cfg = replace(cfg, layer_agent={**(getattr(cfg, "layer_agent", None) or {}), "EFFORT": parent_effort})
    cfg = login_defaults.with_agent(cfg, prompt_spec, inherit=True)
    if prompt_spec.reasoning_effort is not None:
        # An agent.yaml that names its effort beats the operator's: the
        # layers above the agent layer lose EFFORT, for every turn it runs.
        cfg = replace(cfg, **{f"layer_{name}": {k: v for k, v in (getattr(cfg, f"layer_{name}", None) or {}).items()
                                                 if k != "EFFORT"}
                              for name in ("env", "flag", "resume", "set")})
    cfg = login_defaults.for_turn(cfg)
    if getattr(cfg, "layer_jsrc", None) is None:
        # A Config with no layers resolves nothing: agent.yaml's reasoning is
        # its effort, and its max_tokens its cap when it has none.
        if prompt_spec.reasoning_effort is not None:
            cfg = replace(cfg, reasoning_effort=prompt_spec.reasoning_effort)
        if prompt_spec.max_output_tokens is not None and cfg.max_output_tokens is None:
            cfg = replace(cfg, max_output_tokens=prompt_spec.max_output_tokens)
    if reasoning:
        # The tool call's reasoning wins, as its model does.
        cfg = replace(cfg, reasoning_effort=reasoning)
    effort_from = "resumed" if resumed and reasoning else _effort_from(cfg, prompt_spec, reasoning)
    plan = ChildPlan(idx=idx, total=total, depth=parent_context.task_depth + 1, prompt=prompt, agent_id=agent,
                     parent_session=str(parent_cfg.session_file), reasoning=reasoning,
                     model_from=model_from, effort_from=effort_from)
    return plan, cfg, prompt_spec


class ParentLink(Protocol):
    """What a subagent's run (`run_child`) asks of the tree it runs in: its
    node there, its seat, its inbox and pause, the results of the tasks it
    started, its gate slot, and where its start and end are told.
    `LocalParent` is the tree in this process."""

    # Its node's handle in the task tree (`t1.2`); None for a run that is no node.
    handle: str | None
    # Its seat on the bus (`js.board`); None for none.
    seat: Any

    def held(self, tree_max: int) -> tuple[int, int]:
        """How many subagents its tree holds and the tree's cap (0 for none);
        ``tree_max`` is the cap of a run outside any tree."""

    def started(self, launch: dict[str, Any], chat: Any, context: ToolContext) -> output.OutputEvent:
        """Tell its start: its node takes its model, window, messages and
        context from here, and the subagent_start event is emitted; that event."""

    def ended(self, fields: dict[str, Any]) -> output.OutputEvent:
        """Tell its end: emit the subagent_end event of ``fields``; that event."""

    async def hold(self) -> None:
        """Wait here while it is paused."""

    @property
    def steer(self) -> Any:
        """Its tool-boundary read (`task_jobs.Worker.steer`); None with no node."""

    def take_inbox(self, *, last: bool = False) -> dict | None:
        """What was sent to it since its last read, as one user message."""

    def notes(self, max_bytes: int) -> list[str]:
        """The completion notes of its background tasks, as the main agent gets them."""

    def waited_on(self) -> bool:
        """Whether it waits on a task it cut short or an observer of its own (`_waited_on`)."""

    def unread(self) -> bool:
        """Whether a task it started has a result it has not had."""

    def lend_slot(self) -> Any:
        """An async context in which its gate slot is lent (`subagent_gate.lend_slot`)."""

    def observe(self, chat: Any, turn_kwargs: dict) -> None:
        """Start the observer on its finished chat (`js.observer`)."""


class LocalParent:
    """`ParentLink` to the task tree of this process: its node is the
    `task_jobs.Worker` the run claimed (None for a run that is no node)."""

    def __init__(self, worker: task_jobs.Worker | None) -> None:
        self._worker = worker
        self.handle = worker.handle if worker is not None else None
        self.seat = worker.seat if worker is not None else None
        # The task owner of the run's own context: the jobs its turns start.
        self._owner = ""

    def held(self, tree_max: int) -> tuple[int, int]:
        return subagent_budget.held(self._worker, tree_max)

    def started(self, launch: dict[str, Any], chat: Any, context: ToolContext) -> output.OutputEvent:
        worker = self._worker
        if worker is not None:
            worker.agent = launch["agent"]
            worker.model, worker.effort = launch["route"], launch["effort"]
            worker.window = launch["window"]
            worker.messages = chat.messages
            worker.context = context
            context.task_worker = worker
            worker.track_usage(session_key(Path(chat.cfg.session_file), context))
            if Path(chat.cfg.session_file) != Path(os.devnull):
                worker.session_file = Path(chat.cfg.session_file)
        self._owner = context.task_owner
        start = output.event("subagent_start", **launch)
        output.emit(start)
        return start

    def ended(self, fields: dict[str, Any]) -> output.OutputEvent:
        end = output.event("subagent_end", **fields)
        output.emit(end)
        return end

    async def hold(self) -> None:
        if self._worker is not None:
            await self._worker.hold()

    @property
    def steer(self) -> Any:
        return self._worker.steer if self._worker is not None else None

    def take_inbox(self, *, last: bool = False) -> dict | None:
        return self._worker.take_inbox(last=last) if self._worker is not None else None

    def notes(self, max_bytes: int) -> list[str]:
        return task_jobs.completion_notes(self._owner, max_bytes)

    def waited_on(self) -> bool:
        return _waited_on(self._owner)

    def unread(self) -> bool:
        return task_jobs.unread(self._owner)

    def lend_slot(self) -> Any:
        return subagent_gate.lend_slot()

    def observe(self, chat: Any, turn_kwargs: dict) -> None:
        if self._worker is not None:
            observer.observe(self.seat, self._worker.job.owner, chat, turn_kwargs)


class WindowLink(Protocol):
    """Where a subagent's run (`run_child`) is shown: the REPL window it
    streams into, once `open` has given it one. `LocalWindow` is a window
    of this process's screen."""

    def open(self, launch: dict[str, Any]) -> int | None:
        """Open its window for the subagent_start fields ``launch``: its
        number, 0 when none was free, None where there are no windows."""

    @property
    def shown(self) -> bool:
        """Whether `open` gave it a window; the calls below need one."""

    @property
    def steer(self) -> Any:
        """The lines typed in its window, read at its tool boundaries; None with no window."""

    def writing(self) -> Any:
        """A context in which its prints land in its window (none with no window)."""

    def telemetry(self, debug_log: Any) -> Any:
        """The telemetry whose events its window draws."""

    def running(self, context: ToolContext, prompt: str) -> None:
        """Its turn on ``context`` has started on ``prompt``."""

    def notice(self, telemetry: Any, event: output.OutputEvent) -> None:
        """Draw its start or end line."""

    def finished(self, resume: Any, outcome: str, *, chat: Any) -> None:
        """Its run is over: a line typed in its window then runs ``resume``."""


class LocalWindow:
    """`WindowLink` to a `subagent_windows.SubagentWindow`, as ``opener``
    (`window_opener`) gives it; None for no windows."""

    def __init__(self, opener: Any) -> None:
        self._opener = opener
        self._window: Any = None

    def open(self, launch: dict[str, Any]) -> int | None:
        if self._opener is None:
            return None
        self._window = self._opener(launch)
        return self._window.number if self._window is not None else 0

    @property
    def shown(self) -> bool:
        return self._window is not None

    @property
    def steer(self) -> Any:
        return self._window.steer if self._window is not None else None

    def writing(self) -> Any:
        return self._window.writing() if self._window is not None else nullcontext()

    def telemetry(self, debug_log: Any) -> Any:
        return self._window.telemetry(debug_log)

    def running(self, context: ToolContext, prompt: str) -> None:
        self._window.running(context, prompt)

    def notice(self, telemetry: Any, event: output.OutputEvent) -> None:
        self._window.notice(telemetry, event)

    def finished(self, resume: Any, outcome: str, *, chat: Any) -> None:
        self._window.finished(resume, outcome, chat=chat)


async def _run_one_task_async(
    idx: int,
    total: int,
    item: Any,
    parent_context: ToolContext,
    parent_cfg: Any,
    full_registry: Any,
    agent_id: str,
    global_session_id: str | None,
    model: str = "",
    reasoning: str = "",
    *,
    model_route: ModelRoute | None = None,
) -> str | task_jobs.WorkerFailure:
    """Run one subagent of a task call in this process: settled
    (`plan_child`), then run on its node of the task tree and in a window of
    this screen (`run_child`)."""
    planned = plan_child(idx, total, item, parent_context, parent_cfg, agent_id, global_session_id, model,
                         reasoning, model_route=model_route)
    if isinstance(planned, task_jobs.WorkerFailure):
        return planned
    plan, cfg, prompt_spec = planned
    # Its node in the task tree, which the budget counts on.
    parent = LocalParent(task_jobs.claim_worker())
    return await run_child(plan, cfg, prompt_spec, parent_context, full_registry, parent,
                           LocalWindow(window_opener.get()))


async def run_child(
    plan: ChildPlan,
    cfg: Any,
    prompt_spec: Any,
    parent_context: ToolContext,
    full_registry: Any,
    parent: ParentLink,
    window: WindowLink,
) -> str | task_jobs.WorkerFailure:
    """Run the subagent ``plan`` settled, on its Config ``cfg`` and agent
    prompt ``prompt_spec`` (`plan_child`), with tools selected from
    ``full_registry``: hold its chat, run its turns and the ones what is sent
    to it starts, and give its result. ``parent`` is its place in the task
    tree, ``window`` where it is shown."""
    from .. import agent_messages, run_assembly
    from ..conversation import Conversation
    from ..runtime import Telemetry

    assembly = parent_context.subagent_assembly or SubagentAssembly()
    idx, total, prompt, agent, reasoning = plan.idx, plan.total, plan.prompt, plan.agent_id, plan.reasoning
    with worker_session(Path(cfg.session_file)):
        prompt_spec = run_assembly.expand(prompt_spec, cfg)

        registry = full_registry.select(prompt_spec.tool_selectors, agent_id=agent,
                                        tool_aliases=prompt_spec.tool_aliases, subagents=prompt_spec.subagents)
        if plan.depth >= _depth_cap(parent_context):
            registry = _without_fan_out(registry)
        seat = parent.seat
        if seat is not None:
            registry = bus_tools.with_board_tools(registry)
        # How full its tree is: on its place note, its chat's first record
        # and its start event.
        tree_started, tree_max = parent.held(subagent_budget.tree_cap(parent_context))
        # Its system prompt opens with where it stands, so the agent's own
        # prompt stays the last word on its delivery and the task stays the
        # user message as given. Siblings of one call get the same note.
        note = _place_note(total, parent_context, (tree_started, tree_max), _starts_subagents(registry),
                           seat is not None)
        prompt_spec = replace(prompt_spec, system=f"{note}\n\n{prompt_spec.system}")
        system = prompt_spec.system
        sampling = login_defaults.sampling(cfg)

        child_context = _child_context(parent_context, registry, agent)
        child_context.config = cfg
        child_context.seat = seat

        child_context.usage_chain = (session_key(Path(plan.parent_session), parent_context),
                                     *parent_context.usage_chain)
        child_context.net_label = f"Subagent {idx}"
        # Why it runs as it does, on its chat's first record and its start event.
        why = {"depth": plan.depth, "model_from": plan.model_from, "effort_from": plan.effort_from,
               "tree_started": tree_started, "tree_max": tree_max}
        if Path(cfg.session_file) != Path(os.devnull):
            # Its handle, so a resumed parent finds this run among its tasks (`task_records`).
            record_session_start(cfg.session_file, cwd=child_context.cwd, agent=agent, model=cfg.model,
                                 provider=cfg.provider_id, mode="subagent", parent=plan.parent_session,
                                 job_id=parent.handle,
                                 subagent={**why, "parent_agent": parent_context.agent_id,
                                           "effort": _sent_effort(cfg, reasoning)})
            system = kept_system_prompt(Path(cfg.session_file), system, prompt_spec.source)
        telemetry = Telemetry(debug_log=cfg.debug_log)
        chat = Conversation(cfg, system, registry=registry, context=child_context, telemetry=telemetry,
                            run_turn=assembly.turn)
        parent_hooks = parent_context.tool_call_hooks
        parent_approval = parent_context.tool_approval
        launch = _launch_fields(idx, total, agent, cfg, registry, prompt, why, reasoning)
        if parent.handle is not None:
            # Its node in the tree: what a poll of its handle shows, where a
            # sent message goes, and where the tasks its turns start hang.
            launch["handle"] = parent.handle
        # The window it shows in: None with no windows, 0 when none was free.
        launch["window"] = window.open(launch)
        # The first of a fan-out to find no window free says why; the rest of
        # it say nothing of a window.
        fan_out = _LAUNCH.get().fan_out
        launch["no_window_reason"] = launch["window"] == 0 and not (fan_out and fan_out.told_no_window)
        if launch["no_window_reason"] and fan_out is not None:
            fan_out.told_no_window = True
        start = parent.started(launch, chat, child_context)
        if seat is not None:
            board.opening(seat, prompt, launch["route"], launch["effort"])
            board_watch.watch(seat, child_context)
            board.first_worker(seat)
        if window.shown:
            # Its window shows what it streams, as window 1 shows a REPL turn.
            telemetry = chat.telemetry = window.telemetry(cfg.debug_log)
            window.running(child_context, prompt)
            window.notice(telemetry, start)
        started = time.monotonic()
        call_stats: list[dict] = []
        # Its answers to the turns before the one it ended on.
        answered: list[str] = []
        outcome = "error"
        error: str | None = None
        shown = window.shown or not assembly.suppress_output
        if not shown:
            # Shown nowhere: its kernel cells are not drawn, as its answers
            # and tool calls are not.
            telemetry.sink = _Unshown(output.sink_of(telemetry))
        turn_kwargs = {
            "trace_override": None if window.shown else False,
            "suppress_output": not shown,
            "sampling": sampling,
            "event_hooks": None if parent_hooks is None else RefusableOnly(parent_hooks),
            "approve": parent_approval,
        }
        in_tree = parent.handle is not None

        def finished() -> list[str]:
            # Its background tasks' results, as the main agent gets them.
            return parent.notes(int(child_context.max_tool_result_bytes or 0))

        def board_steer() -> dict | None:
            if pickups is not None:
                pickups()
            return board.handover(finished())

        pickups = (board.Pickups(seat, chat.messages, registry.public_aliases.get(
            discovery.DISCOVERY_TOOL_NAME, discovery.DISCOVERY_TOOL_NAME)) if seat is not None else None)
        steers = [steer for steer in (window.steer, parent.steer, board_steer) if steer is not None]
        if steers:
            turn_kwargs["steer"] = _joined_steer(steers)
        if reasoning:
            # Every request resolves the effort from the layers again; the
            # tool call's reasoning is told to the turn so it is what is sent.
            turn_kwargs["reasoning_effort_override"] = reasoning
        try:
            with _running_turn(), window.writing():
                if in_tree:
                    await parent.hold()
                await agent_messages.initialize(cfg, prompt_spec, chat.messages, telemetry, tool_registry=registry,
                                                tool_context=child_context, checkpoint=chat.save, **turn_kwargs)
                await chat.turn({"role": "user", "content": prompt}, call_stats=call_stats, **turn_kwargs)
                # What was sent to it after its last tool call is its next
                # turn; the answer it had given stays in its result. While a
                # task it stopped waiting on to answer a message runs on, it
                # waits for it, or for a message, with no model call.
                # It waits, too, for the observers still reading the workers
                # it started (`js.observer`): a flag is a turn of its own.
                while in_tree:
                    await parent.hold()
                    notes = finished()
                    if not notes and not board.wake_due(seat) and parent.waited_on():
                        async with parent.lend_slot():
                            while parent.waited_on() and not parent.unread() and not board.wake_due(seat):
                                await asyncio.sleep(swarm.POLL_S)
                        continue
                    sent = parent.take_inbox(last=not notes)
                    if sent is None and not notes:
                        break
                    parts = ([sent["content"]] if sent is not None else []) + notes
                    answered.append(chat.answer().strip())
                    await chat.turn({"role": "user", "content": "\n\n".join(parts)},
                                    call_stats=call_stats, **turn_kwargs)
            outcome = "ok"
        except snippets.SnippetError:
            raise
        except Exception as exc:  # noqa: BLE001
            error = f"ERROR {type(exc).__name__}: {exc}"
        except BaseException:
            outcome = "cancelled"
            raise
        finally:
            end = parent.ended({
                **launch, "outcome": outcome, "elapsed_s": time.monotonic() - started,
                "prompt_tokens": sum(int(stat.get("prompt_tokens") or 0) for stat in call_stats),
                "output_tokens": sum(int(stat.get("output_tokens") or 0) for stat in call_stats),
                "calls": len(call_stats)})
            close_child_tools(child_context)
            if window.shown:
                window.notice(telemetry, end)

                async def resume(text: str) -> None:
                    """One turn typed in its window, on its own session."""
                    with worker_session(Path(cfg.session_file)), window.writing(), _running_turn():
                        try:
                            await chat.turn({"role": "user", "content": text},
                                            **{**turn_kwargs, "sampling": login_defaults.sampling(chat.cfg)})
                        finally:
                            close_child_tools(child_context)

                # Called before the session lock is let go; a turn it starts
                # runs as its own job, after this one has returned.
                window.finished(resume, outcome, chat=chat)

    if outcome == "ok" and error is None and in_tree and observer.wanted(cfg, agent.removeprefix(NAMESPACE + paths.AGENT_SEP)):
        # Its chat is let go: the observer reads it in the background.
        parent.observe(chat, turn_kwargs)
    earlier = [answer for answer in answered if answer]
    # Its result ends with a digest of what js posted for it, its last changes included.
    board_watch.unwatch(seat)
    told = board.digest(seat)
    if error is not None and not answered:
        return task_jobs.WorkerFailure(f"{error}\n\n{told}" if told else error)

    # Give each child a FAIR SHARE of the aggregate budget, not the whole thing.
    # The parent's dispatch layer re-clips the joined TASK_RESULTS at
    # max_tool_result_bytes; if every child could fill that full budget, one fat
    # sibling would fill it alone and the aggregate re-clip would slice the rest
    # away — the short siblings vanish. Capping each at budget//total bounds a fat
    # sibling to its 1/N slice, so the short ones always survive the join. (A run
    # where ALL N are fat still trims the tail at the aggregate cap — inherent to a
    # fixed budget, not silent starvation.) Read the parent context: the child's
    # runtime rewrites child_context.max_tool_result_bytes mid-turn.
    budget = int(parent_context.max_tool_result_bytes or 0)
    cap = budget // max(1, total) if budget > 0 and parent_context.subagent_result_share else 0
    marker = f"\n[truncated: TOOL_RESULT_MAX ({cap}) reached]"
    if told and cap:
        # The digest comes out of its share, when it leaves the answer most of it.
        told = told if byte_size(told) + 2 <= cap // 4 else ""
        cap -= byte_size(told) + 2 if told else 0
    ending = f"\n\n{told}" if told else ""
    if error is not None:
        # A further turn that failed leads with its error, so the result reads
        # as one that failed and the cap keeps the error; the answers before
        # it follow.
        final = "\n\n".join([error, *earlier])
        return task_jobs.WorkerFailure((cap_text(final, cap, marker) if cap else final) + ending)
    last = chat.answer().strip() or "(no final response)"
    before = "\n\n".join(earlier)
    if cap:
        # The answer to the last message is kept, up to the share; the answers
        # before it take the room it leaves.
        last = cap_text(last, cap, marker)
        room = cap - byte_size(last) - 2
        before = cap_text(before, room, marker) if before and room > 0 else ""
    return (f"{before}\n\n{last}" if before else last) + ending


def _waited_on(owner: str) -> bool:
    """What a subagent waits for before it ends: a task it stopped waiting
    on to answer a message (`_cut_short`), or an observer still reading a
    worker it started."""
    return bool(_cut_short(owner)) or observer.pending(owner)


def _cut_short(owner: str) -> list[task_jobs.TaskJob]:
    """``owner``'s tasks it stopped waiting on to answer a message, still
    running or with a result it has not had (`_left_running`)."""
    return [job for job in task_jobs.outstanding(owner) if job.cut_short]


def _joined_steer(steers):
    """One steer from several: the lines each has, as one user message. A
    steer may return its message or an awaitable of it."""
    if len(steers) == 1:
        return steers[0]

    def joined(messages: list) -> dict | None:
        taken = [message["content"] for message in messages if message is not None]
        return {"role": "user", "content": "\n\n".join(taken)} if taken else None

    def steer():
        messages = [each() for each in steers]
        if not any(inspect.isawaitable(message) for message in messages):
            return joined(messages)

        async def awaited() -> dict | None:
            return joined([await m if inspect.isawaitable(m) else m for m in messages])

        return awaited()

    return steer


def close_child_tools(child_context: ToolContext) -> None:
    """Close an agent's terminal sessions and its private kernel: a subagent's
    when its turn ends, a swarm agent's when it ends."""
    close_terminal_sessions(child_context)
    if child_context.kernel_session is not None:
        child_context.kernel_session.shutdown()
        child_context.kernel_session = None


def _worker_runs(job: task_jobs.TaskJob, indexed_items: list[tuple[int, Any]], coro_factory):
    """(index, supervisor label, coroutine) of each of ``job``'s workers."""
    return [(idx, f"{worker.handle} {job.agent_id}", worker.run(coro_factory, idx, item))
            for worker, (idx, item) in zip(job.workers, indexed_items)]


def _fan_out(job: task_jobs.TaskJob, indexed_items: list[tuple[int, Any]], coro_factory) -> list[str | None]:
    """Run each of ``job``'s subagent turns concurrently, results returned in
    task order. Two ramps, chosen by whether a REPL supervisor is live:

    - Supervisor present: schedule each turn as a cancelable "subagent" job on
      the REPL's shared loop via `run_coroutine_threadsafe` (we're on a
      tool-dispatch executor thread here), then block on each result — the
      parent turn can't proceed without them anyway. This is what makes the
      subagents visible/cancelable instead of detached on a private loop.
    - No supervisor (`js -p`, bench, tests): spin one throwaway loop and gather
      the turns here.
    """
    results: list[str | None] = [None] * len(indexed_items)
    runs = _worker_runs(job, indexed_items, coro_factory)
    sup = supervisor.get_current()
    if sup is not None:
        futures = {
            sup.spawn_from_thread(coro, kind="subagent", label=label): idx
            for idx, label, coro in runs
        }
        for future, idx in futures.items():
            try:
                results[idx - 1] = future.result()
            except snippets.SnippetError:
                raise
            except Exception as exc:  # noqa: BLE001
                results[idx - 1] = f"ERROR {type(exc).__name__}: {exc}"
        return results

    async def _gather():
        return await asyncio.gather(*(coro for _idx, _label, coro in runs), return_exceptions=True)

    for (idx, _item), res in zip(indexed_items, owning_loop.run_owning_loop(_gather())):
        if isinstance(res, snippets.SnippetError):
            raise res
        results[idx - 1] = (
            f"ERROR {type(res).__name__}: {res}"
            if isinstance(res, (Exception, asyncio.CancelledError))
            else res
        )
    return results


async def _fan_out_async(job: task_jobs.TaskJob, indexed_items: list[tuple[int, Any]],
                         coro_factory) -> list[str | None]:
    """On-loop sibling of `_fan_out` for the REPL. The CALLER is
    already a coroutine on the shared loop (the parent turn), so each child turn
    is scheduled as a cancelable "subagent" job on THAT loop and awaited with
    `asyncio.gather` — holding NO dispatch-pool thread while the children run.

    This is the invariant that keeps a deeply nested fan-out from deadlocking the
    bounded js-dispatch executor: a blocked parent no longer parks a worker
    thread that its own descendants need for their leaf tool dispatch. Falls back
    to a plain on-loop gather when no supervisor is live (kept for symmetry)."""
    results: list[str | None] = [None] * len(indexed_items)
    runs = _worker_runs(job, indexed_items, coro_factory)
    sup = supervisor.get_current()
    if sup is not None:
        spawned = [(idx, sup.spawn(coro, kind="subagent", label=label)) for idx, label, coro in runs]
        gathered = await asyncio.gather(
            *(tracked.task for _idx, tracked in spawned), return_exceptions=True
        )
        for (idx, _tracked), res in zip(spawned, gathered):
            if isinstance(res, snippets.SnippetError):
                raise res
            results[idx - 1] = (
                f"ERROR {type(res).__name__}: {res}"
                if isinstance(res, BaseException)
                else res
            )
        return results

    gathered = await asyncio.gather(*(coro for _idx, _label, coro in runs), return_exceptions=True)
    for (idx, _item), res in zip(indexed_items, gathered):
        if isinstance(res, snippets.SnippetError):
            raise res
        results[idx - 1] = (
            f"ERROR {type(res).__name__}: {res}"
            if isinstance(res, BaseException)
            else res
        )
    return results


def _subagent_worker_cap(context: ToolContext) -> int:
    """SUBAGENT_WORKERS_MAX as ``context`` has it: the most subagents running at
    once in the whole process."""
    default = _settings.default_value("SUBAGENT_WORKERS_MAX")
    return int_or_default(context.subagent_max_workers, default, minimum=1)


def _given_labels(tasks: list[str], labels: list[str] | None) -> list[str]:
    """The label the caller gave each non-empty task, in order, "" where it
    gave none: each label stays with its task when empty tasks are dropped."""
    given = list(labels or ())
    return [given[n].strip() if n < len(given) else "" for n, item in enumerate(tasks) if item.strip()]


def _prepare_fan_out(
    tasks: list[Any],
    agent_id: str,
    session_id: str | None,
    model: str,
    context: ToolContext,
    reasoning: str = "",
    kind: str = "task",
    labels: Any = None,
    any_agent: bool = False,
    *,
    model_route: ModelRoute | None = None,
    resumed: bool = False,
) -> tuple[str, None] | tuple[None, tuple[list[tuple[int, Any]], Any, str]]:
    """Validate a task call and build (indexed_items, coro_factory, agent id).
    ``labels`` says what each task is for, in task order; a task without one
    is labelled from its text.

    Returns ``(error_message, None)`` on a validation or depth failure, or
    for an agent a task call does not run (`callable_agent`), else
    ``(None, (indexed_items, coro_factory, the agent's full id))``. Shared
    verbatim by the sync ``task`` (``-p``/bench) and async ``task_async``
    (REPL) paths so the two rails can never drift. ``any_agent`` runs
    ``agent_id`` as given, outside that rule: the operator's own choice (a
    window's agent), or a subagent resumed after it was admitted.
    ``resumed`` runs a subagent again on the ``model`` and ``reasoning`` it
    ran on, which any caller may then name. The
    budget is held when the call's job opens (`_budget`). Each coroutine
    takes a slot of the process-wide gate, so subagents at every depth and
    from every call together never run more than SUBAGENT_WORKERS_MAX at
    once; a subagent waiting on its own subagents lends them its slot."""
    if (model or reasoning) and not offers_model(context) and not resumed:
        return _model_refusal(context), None
    if not isinstance(tasks, list):
        return "ERROR: task tasks must be a list of strings", None
    if any(not isinstance(item, str) for item in tasks):
        return "ERROR: task tasks must be strings", None
    if labels is not None and (not isinstance(labels, list) or any(not isinstance(label, str) for label in labels)):
        return "ERROR: task labels must be a list of strings", None
    labelled = list(zip([item.strip() for item in tasks if item.strip()], _given_labels(tasks, labels),
                        strict=True))
    normalized_items = [item for item, _label in labelled]
    if not normalized_items:
        return "ERROR: task requires at least one non-empty task", None
    if session_id and len(normalized_items) > 1:
        return (
            "ERROR: session_id runs one task per session. Pass a single task, or omit "
            "session_id so each parallel worker gets its own fresh session.",
            None,
        )

    max_depth = _depth_cap(context)
    if context.task_depth >= max_depth:
        return f"ERROR: task recursion depth limit reached ({max_depth})", None

    from .. import persona as P
    from .registry import build_default_registry

    if any_agent:
        try:
            config.validate_agent_id(agent_id)
        except ValueError as exc:
            return f"ERROR: {exc}", None

    assembly = context.subagent_assembly or SubagentAssembly()
    config_factory = config.from_env if assembly.config_factory is None else assembly.config_factory
    registry_factory = build_default_registry if assembly.registry_factory is None else assembly.registry_factory
    worker = _run_one_task_async if assembly.worker is None else assembly.worker
    # With no chat to file it under, the run is a chat of its own, kind `task`.
    parent_cfg = context.config or config_factory(save_session=True, chat_kind="task")
    # The roots the child loads from (`plan_child`); a config that
    # names none searches the home's.
    roots = (P.config_roots(parent_cfg) if getattr(parent_cfg, "prompt_roots", None)
             or getattr(parent_cfg, "prompts_dir", None) else None)
    if not any_agent:
        agent_id, refused = callable_agent(agent_id, roots)
        if refused:
            return refused, None
    # The registry the new subagents select from. Their task tool offers no
    # model or reasoning: only the main agent's do (`offers_model`).
    full_registry = registry_factory(getattr(parent_cfg, "prompt_roots", None), flags=())
    total = len(normalized_items)
    limit = _subagent_worker_cap(context)
    fan_out = _FanOut()

    def _coro(idx: int, item: Any):
        async def _gated() -> str | task_jobs.WorkerFailure:
            _LAUNCH.set(_Launch(kind, labelled[idx - 1][1], fan_out, resumed))
            node = task_jobs.CURRENT_WORKER.get()
            if node is not None:
                node.queue()
            await subagent_gate.GATE.acquire(limit)
            if node is not None:
                node.begin()
            slot = subagent_gate.Slot(limit)
            subagent_gate.SLOT.set(slot)
            try:
                return await worker(
                    idx, total, item, context, parent_cfg, full_registry, agent_id, session_id, model,
                    **({"reasoning": reasoning} if reasoning else {}),
                    **({"model_route": model_route} if model_route is not None else {}),
                )
            finally:
                slot.active = False
                if slot.held:
                    slot.held = False
                    subagent_gate.GATE.release()

        return _gated()

    indexed_items = [(idx, item) for idx, item in enumerate(normalized_items, 1)]
    return None, (indexed_items, _coro, agent_id)


# The agents other agents may call: those under a `subagents/` directory of
# an agent root (stock, home or project). A task call runs these and no other.
NAMESPACE = "subagents"


def callable_names(roots: tuple[Path, ...] | None = None) -> list[str]:
    """The name within `subagents/` of each agent under it in ``roots``
    (default `paths.agent_roots()`), sorted."""
    prefix = NAMESPACE + paths.AGENT_SEP
    return sorted({name.removeprefix(prefix) for root in (roots or paths.agent_roots())
                   for name, _ in paths.walk_agent_dirs(root) if name.startswith(prefix)})


def callable_agent(agent_id: str, roots: tuple[Path, ...] | None = None) -> tuple[str, str]:
    """(full id, "") of the agent a task call names among the agents of
    ``roots``: ``agent_id`` given by its name within `subagents/` (`coder`,
    `group/leaf`) or whole (`subagents/coder`). ("", the ERROR naming the
    agents it may name) when it names none, or no agent under `subagents/`:
    every other agent is out of a task call's reach."""
    roots = tuple(roots) if roots else None
    if agent_id and (full := paths.agent_within(NAMESPACE, agent_id, roots)):
        return full, ""
    names = ", ".join(callable_names(roots)) or f"none, no agent is under {NAMESPACE}/"
    if not agent_id:
        return "", f"ERROR: task needs agent_id, the agent to run, one of the agents under {NAMESPACE}/: {names}"
    return "", (f"ERROR: task runs only the agents under {NAMESPACE}/, and {agent_id!r} is not one of them. "
                f"agent_id is one of: {names}")


def offers_model(context: ToolContext) -> bool:
    """Whether ``context``'s task calls may name a model and effort: the main
    agent's (depth 0), unless SUBAGENT_MODEL_LOCK."""
    return context.task_depth == 0 and not getattr(context.config, "lock_subagent_model", False)


def _model_refusal(context: ToolContext) -> str:
    why = ("SUBAGENT_MODEL_LOCK is on" if context.task_depth == 0
           else "only the main agent picks a subagent's model and effort")
    return (f"ERROR: model and reasoning cannot be set here: {why}. Call again without them; "
            "the subagents run on the model and effort of the agent that starts them, "
            "unless their agent.yaml names its own.")


def _assemble_task_results(results: list[str | None], agent_id: str, session_id: str | None,
                           job: task_jobs.TaskJob | None = None) -> str:
    """One task returns the worker's text verbatim, so an agent whose contract is
    "reply with exactly X" round-trips. A fan-out is numbered in task order under
    one header, with the tree's summary line when its workers started
    subagents of their own (``job``'s, `task_tree.summary_line`). A
    background job's notes carry that line instead."""
    filled = [result if result is not None else "ERROR worker did not return" for result in results]
    if len(filled) == 1:
        return filled[0]
    numbered = [f"{idx}. {text}" for idx, text in enumerate(filled, 1)]
    header = f"TASK_RESULTS agent={agent_id}"
    if session_id:
        header += f" session_id={session_id}"
    below = task_tree.summary_line(job) if job is not None and any(w.children for w in job.workers) else ""
    return "\n\n".join([header, *([below] if below else []), *numbered])


def _flag(raw: Any) -> bool:
    if isinstance(raw, str):
        return raw.strip().lower() in {"1", "true", "yes", "on"}
    return bool(raw)


def _job_action(action: Any) -> str:
    return (text_or_default(action, "run") or "run").strip().lower()


ACTIONS = ("run", "list", "poll", "wait", "kill", "pause", "resume", "send")


_TASK_HANDLE = re.compile(r"t[1-9][0-9]*(?:\.0*[1-9][0-9]*)?")


def _wait_limit(timeout: Any) -> float | None:
    """Seconds a wait blocks; None (no timeout given) waits for the end."""
    if timeout is None:
        return None
    return float(int_or_default(timeout, 0, minimum=0))


def _pollable(context: ToolContext) -> bool:
    registry = context.tool_registry
    return registry is None or registry.resolve("task") is not None


def _start_background(indexed_items, coro_factory, agent_id: str, session_id: str | None,
                      context: ToolContext, *, on_loop: bool, labels: list[str] = (), resuming: str = "") -> str:
    try:
        job = task_jobs.start(
            indexed_items, coro_factory,
            lambda results: _assemble_task_results(results, agent_id, session_id),
            agent_id=agent_id,
            depth=context.task_depth,
            owner=context,
            results_dir=context.tool_results_dir,
            on_loop=on_loop,
            parent=context.task_worker,
            labels=labels,
            **_budget(context, len(indexed_items)),
        )
    except task_jobs.Refused as refused:
        return str(refused)
    return task_jobs.started_text(job, pollable=_pollable(context),
                                  comes_back=_when_idle(context) if _results_come_back(context) else None,
                                  left=_left(context), resuming=resuming)


def _left(context: ToolContext) -> int | None:
    """How many more subagents a subagent's context may start; None for the
    main agent, or when nothing caps it."""
    if context.task_depth == 0:
        return None
    return subagent_budget.left(context.task_worker, subagent_budget.tree_cap(context))


def _budget(context: ToolContext, n: int) -> dict[str, Any]:
    """`task_jobs.open_job`'s budget for a job of ``n`` subagents started
    from ``context``: the check it must pass, and the cap of a tree it is
    the root of."""
    return {"admit": subagent_budget.admit(context, n), "tree_max": subagent_budget.tree_cap(context)}


def _results_come_back(context: ToolContext) -> bool:
    """True where the result of a task left running is handed back on its
    own (``ToolContext.delivers_task_results``): the REPL's main agent and a
    `-p` run, not a subagent, whose turn ends with its answer. There the
    caller never waits on its tasks, so the operator can talk to it while
    they run."""
    return context.task_depth == 0 and context.delivers_task_results


def _when_idle(context: ToolContext) -> str:
    """How a finished task's result reaches an idle caller whose results come
    back: a turn of its own with SUBAGENT_WAKE on, else the next user message."""
    live = getattr(context.config, "settings", None) or {}
    if _settings.live_bool_setting(live, ("SUBAGENT_WAKE",), True):
        return "starts a new turn when you are idle"
    return "rides the operator's next message when you are idle"


def _in_background(background: Any, context: ToolContext) -> bool:
    """Always on where results come back (`_results_come_back`); elsewhere
    ``background`` as given, off when unset."""
    if _results_come_back(context):
        return True
    if background is None or background == "":
        return False
    return _flag(background)


@dataclass(frozen=True)
class _Resume:
    """A message for a finished subagent: a new turn on its session, on the
    model and effort it ran on."""

    agent_id: str
    session_id: str
    message: str
    model: str = ""
    effort: str = ""


@dataclass(frozen=True)
class _Restart:
    """Interrupted subagents to run again, each in its own chat."""

    workers: list[task_jobs.Worker]


# The handle that names every interrupted subagent of the caller.
INTERRUPTED = "interrupted"


def _drop(workers: list[task_jobs.Worker]) -> str:
    """Interrupted subagents the caller gives up on: never restarted."""
    for worker in workers:
        worker.state = "stopped"
    task_jobs._prune()
    return "\n".join(f"killed {w.handle}: it was interrupted and will not be restarted" for w in workers)


def _restart(restart: _Restart, model: str, reasoning: str, context: ToolContext, *, on_loop: bool) -> str:
    """Run each interrupted subagent again: one that had started its turn
    continues its own chat, told its turn was cut off; one that never
    started, or whose chat kept none of its turn, is given its task again."""
    blocks = []
    for worker in restart.workers:
        item = worker.interrupted
        session = str(item.folder) if item.folder is not None else None
        note = snippets.render("subagent-restart")
        text = note if item.ran else f"{item.task}\n\n{note}" if item.began else item.task
        error, prepared = _prepare_fan_out([text], worker.agent, session, model or item.model, context,
                                           reasoning or item.reasoning, "background", [worker.label],
                                           any_agent=True, resumed=not (model or reasoning))
        if prepared is None:
            blocks.append(f"ERROR {worker.handle} was not restarted: {error}")
            continue
        indexed_items, coro_factory, agent_id = prepared
        started = _start_background(indexed_items, coro_factory, agent_id, session, context, on_loop=on_loop,
                                    labels=[worker.label])
        job_id = re.match(r"task (t\d+) started", started)
        if job_id is None:
            blocks.append(f"ERROR {worker.handle} was not restarted: {started}")
            continue
        worker.state = "restarted"
        # The first line is how a later resume of this chat follows the restart (`task_records`).
        blocks.append(f"restarted {worker.handle} as {job_id[1]}\n{started}")
    task_jobs._prune()
    return "\n\n".join(blocks)


@dataclass(frozen=True)
class _Wait:
    """A wait on one resolved tree target."""

    target: task_jobs.TaskJob | task_jobs.Worker


@dataclass(frozen=True)
class _Killing:
    """A kill under way, for the caller to wait out and report."""

    kill: task_jobs.Kill


def _kill_reply(killing: _Killing) -> str:
    kill = killing.kill
    target = kill.target
    if isinstance(target, task_jobs.TaskJob):
        if not kill.stopping and not target.running():
            # Nothing left to stop: the result is the answer.
            return task_jobs.report(target, "kill")
        target.mark_delivered()
    return task_tree.kill_text(kill, task_jobs.KILL_GRACE_S)


def _send(job: task_jobs.TaskJob, worker: task_jobs.Worker | None, text: str, sender: str) -> str | _Resume:
    if worker is None:
        # A job of several: each of its running subagents gets it.
        running = [w for w in job.workers if w.running()]
        reached = [w for w in running if w.send(text, sender)]
        if not reached:
            handles = ", ".join(w.handle for w in job.workers)
            return (f"ERROR: no subagent of task {job.id} is running to read it; "
                    f"send to one of {handles} to continue its session")
        return (f"sent to {len(reached)} subagent{'s' if len(reached) != 1 else ''} of task {job.id} "
                f"({', '.join(w.handle for w in reached)}); each reads it at its next tool call, "
                "or as its next turn when it makes none")
    if worker.running():
        if worker.send(text, sender):
            return (f"sent to {worker.handle}; it reads it at its next tool call, "
                    "or as its next turn when it makes none")
        return f"ERROR: {worker.handle} is ending; send again once it has"
    if worker.session_file is None:
        return f"ERROR: {worker.handle} has no saved session to continue"
    return _Resume(worker.agent, str(session_store.chat_of(worker.session_file)), text, worker.model, worker.effort)


def _handle_action(action: str, handle: Any, message: Any, context: ToolContext, *, detail: bool = False,
                   sender: str = ""):
    """What an action on the tree answers: the reply text, a `_Resume` to
    start, a `_Wait` to block on or a `_Killing` to wait out. A handle names
    any job or subagent in the caller's trees. ``sender`` is who a message
    is from on the board: the caller's seat unless named (the owner's)."""
    if action not in ACTIONS:
        return f"ERROR: unknown action {action!r}; expected one of {', '.join(ACTIONS)}"
    if action == "list":
        return task_jobs.list_text(context.task_owner, detail=detail)
    if action == "wait" and _results_come_back(context):
        return ("ERROR: wait is for subagents. Your tasks' results come to you on their own: "
                f"a finished task's result reaches you at your next tool call, or {_when_idle(context)}. "
                "If you have nothing else to do, end your turn; the operator can talk to you meanwhile.")
    wanted = handle.strip() if isinstance(handle, str) else ""
    if wanted == INTERRUPTED and action in ("resume", "kill"):
        stuck = task_jobs.interrupted_workers(context.task_owner)
        if not stuck:
            return "ERROR: no interrupted subagents"
        return _Restart(stuck) if action == "resume" else _drop(stuck)
    if handle is not None and not _TASK_HANDLE.fullmatch(wanted):
        return "ERROR: expected a task handle (t1) or worker handle (t1.2)"
    job, worker = task_jobs.find_worker(wanted or None, context.task_owner)
    if action == "poll" and wanted and (job is None or ("." in wanted and worker is None)):
        return f"no task status available for {wanted}"
    if job is None:
        return f"ERROR: no task{' ' + wanted if wanted else ''} to {action}"
    if "." in wanted and worker is None:
        if action == "poll":
            return f"no task status available for {wanted}"
        return f"ERROR: task {job.id} has no subagent {wanted}"
    if action == "send":
        text = str(text_or_default(message) or "").strip()
        if not text:
            return 'ERROR: send needs a message'
        return _send(job, worker, text, sender or board.seat_of(context).name)
    # A subagent's handle names it and what is beneath it; a task's handle
    # names the task.
    target: task_jobs.TaskJob | task_jobs.Worker = worker if "." in wanted else job
    if action in ("resume", "kill") and (stuck := task_jobs.interrupted_workers(context.task_owner, target)):
        return _Restart(stuck) if action == "resume" else _drop(stuck)
    if action == "poll":
        if isinstance(target, task_jobs.Worker):
            return task_tree.worker_text(target)
        return task_jobs.report(job, "poll", detail=detail)
    if action == "kill":
        return _Killing(task_jobs.kill_tree(target))
    if action in ("pause", "resume"):
        paused = action == "pause"
        return task_tree.pause_text(target, task_jobs.pause_tree(target, paused), paused)
    return _Wait(target)


def _wait_reply(waiting: _Wait, *, detail: bool) -> str:
    target = waiting.target
    if isinstance(target, task_jobs.Worker):
        return task_tree.worker_text(target)
    return task_jobs.report(target, "wait", detail=detail)


def _open_waited(indexed_items, agent_id: str, context: ToolContext, labels: list[str]) -> task_jobs.TaskJob:
    """The job of a call that waits for its subagents, in the caller's tree."""
    return task_jobs.open_job(indexed_items, agent_id=agent_id, depth=context.task_depth,
                              owner=context, parent=context.task_worker, background=False,
                              results_dir=context.tool_results_dir, labels=labels,
                              **_budget(context, len(indexed_items)))


def _resumed(resume: _Resume, model: str, reasoning: str, context: ToolContext, *, on_loop: bool, handle: Any) -> str:
    """Run a finished subagent again on its session: on the model and effort
    it ran on, unless the call names others."""
    kept = not (model or reasoning)
    error, prepared = _prepare_fan_out([resume.message], resume.agent_id, resume.session_id,
                                       model or resume.model, context, reasoning or resume.effort,
                                       "background", any_agent=True, resumed=kept)
    if prepared is None:
        return error  # type: ignore[return-value]
    indexed_items, coro_factory, agent_id = prepared
    resuming = str(text_or_default(handle) or "").strip()
    started = _start_background(indexed_items, coro_factory, agent_id, None, context, on_loop=on_loop,
                                resuming=resuming)
    if not kept or not isinstance(started, BookkeepingText):
        return started
    # Said before its handle line, which stays the last.
    lead, _, last = started.rpartition("\n")
    runs_on = ", effort ".join(part for part in (resume.model, resume.effort) if part)
    said = (f"It continues {resuming}'s chat, which holds what it did and said, on what it ran on"
            + (f": {runs_on}." if runs_on else "."))
    return started.with_text(f"{lead}\n{said}\n{last}")


def task(
    tasks: list[Any] | None = None,
    agent_id: str = "",
    session_id: str | None = None,
    model: str = "",
    background: bool | None = None,
    action: str = "run",
    handle: str | None = None,
    timeout: int | None = None,
    context: ToolContext | None = None,
    reasoning: str = "",
    message: str = "",
    detail: bool | None = None,
    labels: list[Any] | None = None,
    sender: str = "",
) -> str:
    """The task tool, off the loop. ``sender`` names who a message is from
    on the board when it is not the caller (the owner's `/agents send`)."""
    assert context is not None
    action = _job_action(action)
    model = str(model or "").strip()
    reasoning = str(reasoning or "").strip().lower()
    if action != "run":
        answer = _handle_action(action, handle, message, context, detail=_flag(detail), sender=sender)
        if isinstance(answer, str):
            return answer
        if isinstance(answer, _Resume):
            return _resumed(answer, model, reasoning, context, on_loop=False, handle=handle)
        if isinstance(answer, _Restart):
            return _restart(answer, model, reasoning, context, on_loop=False)
        if isinstance(answer, _Killing):
            task_jobs.wait_killed(answer.kill, task_jobs.KILL_GRACE_S)
            return _kill_reply(answer)
        task_jobs.wait(answer.target, _wait_limit(timeout))
        return _wait_reply(answer, detail=_flag(detail))
    in_background = _in_background(background, context)
    kind = "background" if in_background else "task"
    error, prepared = _prepare_fan_out(tasks, str(agent_id or "").strip(), session_id, model, context, reasoning,
                                       kind, labels)
    if prepared is None:
        return error  # type: ignore[return-value]
    indexed_items, coro_factory, agent_id = prepared
    named = _given_labels(tasks, labels)
    if in_background:
        return _start_background(indexed_items, coro_factory, agent_id, session_id, context, on_loop=False,
                                 labels=named)
    try:
        job = _open_waited(indexed_items, agent_id, context, named)
    except task_jobs.Refused as refused:
        return str(refused)
    text = None
    try:
        results = _fan_out(job, indexed_items, coro_factory)
        # A subagent runs with its own ToolContext and can write anything under any
        # root, so the parent's memoized fs_search results are no longer trustworthy.
        context.invalidate_search_cache()
        text = _assemble_task_results(results, agent_id, session_id, job)
        return text
    finally:
        task_jobs.finish(job, text)


task._js_fan_out = True  # type: ignore[attr-defined]


async def task_async(
    tasks: list[Any] | None = None,
    agent_id: str = "",
    session_id: str | None = None,
    model: str = "",
    background: bool | None = None,
    action: str = "run",
    handle: str | None = None,
    timeout: int | None = None,
    context: ToolContext | None = None,
    reasoning: str = "",
    message: str = "",
    detail: bool | None = None,
    labels: list[Any] | None = None,
    any_agent: bool = False,
    *,
    model_route: ModelRoute | None = None,
) -> str:
    """Async twin of :func:`task`: awaits child turns
    on the caller's loop via :func:`_fan_out_async` instead of blocking a
    dispatch thread. The runtime routes fan-out calls here
    (see ``turn_dispatch.dispatch_batch``). ``any_agent`` is
    `_prepare_fan_out`'s, for the operator's own launches."""
    assert context is not None
    action = _job_action(action)
    model = str(model or "").strip()
    reasoning = str(reasoning or "").strip().lower()
    if action != "run":
        answer = _handle_action(action, handle, message, context, detail=_flag(detail))
        if isinstance(answer, str):
            return answer
        if isinstance(answer, _Resume):
            return _resumed(answer, model, reasoning, context, on_loop=True, handle=handle)
        if isinstance(answer, _Restart):
            return _restart(answer, model, reasoning, context, on_loop=True)
        if isinstance(answer, _Killing):
            try:
                await task_jobs.wait_killed_async(answer.kill, task_jobs.KILL_GRACE_S)
            except asyncio.CancelledError as cancelled:
                # The kill is done as it is asked for: a call cancelled while
                # what it stopped winds down still says what it did.
                raise CancelledWithResult(_kill_reply(answer)) from cancelled
            return _kill_reply(answer)
        limit = _wait_limit(timeout)
        told = False
        if limit != 0:
            # The deadline bounds the wait on the target. The caller then
            # takes its turn at the gate before resuming.
            async with nullcontext() if answer.target.future.done() else subagent_gate.lend_slot():
                waited = asyncio.ensure_future(task_jobs.wait_async(answer.target, limit))
                told = not await _until_done_or_told(waited, context)
                if told:
                    waited.cancel()
        reply = _wait_reply(answer, detail=_flag(detail))
        return f"{reply}\n{_TOLD}" if told else reply
    in_background = _in_background(background, context)
    kind = "background" if in_background else "task"
    error, prepared = _prepare_fan_out(tasks, str(agent_id or "").strip(), session_id, model, context, reasoning,
                                       kind, labels, any_agent=any_agent, model_route=model_route)
    if prepared is None:
        return error  # type: ignore[return-value]
    indexed_items, coro_factory, agent_id = prepared
    named = _given_labels(tasks, labels)
    if in_background:
        return _start_background(indexed_items, coro_factory, agent_id, session_id, context, on_loop=True,
                                 labels=named)
    try:
        job = _open_waited(indexed_items, agent_id, context, named)
    except task_jobs.Refused as refused:
        return str(refused)
    text = None
    try:
        async with subagent_gate.lend_slot():
            fan = asyncio.ensure_future(_fan_out_async(job, indexed_items, coro_factory))
            if not await _until_done_or_told(fan, context):
                # A question from below, or word from above, cuts the wait
                # short: the job runs on in the background, its result coming
                # back as a background task's does.
                text = _left_running(job, fan, lambda results: _assemble_task_results(
                    results, agent_id, session_id, job))
                return text
            results = fan.result()
        context.invalidate_search_cache()
        text = _assemble_task_results(results, agent_id, session_id, job)
        return text
    finally:
        if not job.background:
            task_jobs.finish(job, text)


_TOLD = ("A message came for you while you waited; it follows this result. "
         "Answer it, then wait again or carry on.")


async def _until_done_or_told(work: asyncio.Future, context: ToolContext) -> bool:
    """Await ``work``; True when it finished, False when a subagent's caller
    was told something first that it should see now (`board.until_message`):
    a question from below, or a message from above or from the owner. The
    main agent is not cut short: its waits do not block its messages."""
    seat = getattr(context, "seat", None)
    if context.task_depth == 0 or seat is None:
        await work
        return True
    told = asyncio.ensure_future(board.until_message(seat))
    try:
        await asyncio.wait({work, told}, return_when=asyncio.FIRST_COMPLETED)
    except asyncio.CancelledError:
        work.cancel()
        raise
    finally:
        told.cancel()
    return work.done()


def _left_running(job: task_jobs.TaskJob, fan: asyncio.Future, assemble) -> str:
    """Hand a job its caller stopped waiting on to the background: its result
    is noted to the caller when it finishes, as a background task's is."""
    job.background = True
    job.delivered = False
    job.cut_short = True
    fan.add_done_callback(lambda done: task_jobs.settle(job, done, assemble))
    return "\n".join([
        f"task {job.id} is still running, now in the background: a message came for you while you "
        "waited, and it follows this result. Answer it; the task's result comes to you when it finishes, "
        f'or action="wait", handle="{job.id}" waits for it again.',
        f"HANDLE {job.id} RUNNING",
    ])


def is_fan_out_handler(handler: Any) -> bool:
    """True for a tool handler that spawns child turns and blocks on them (the
    `task` tool). The runtime routes these on-loop under a supervisor to avoid
    the dispatch-pool inversion."""
    return bool(getattr(handler, "_js_fan_out", False))


async def dispatch_fan_out_async(tool: Tool, args: dict[str, Any], context: ToolContext) -> str:
    """Await one fan-out tool call on the current loop. Bridges the runtime's
    on-loop dispatch to :func:`task_async`. A run naming an agent outside the
    caller's agent.yaml `subagents:` is refused before anything starts."""
    patterns = getattr(tool.handler, "_js_subagents", None)
    agent_id = str(args.get("agent_id", "")).strip()
    if _job_action(args.get("action", "run")) == "run" and patterns is not None and not may_start(agent_id, patterns):
        names = ", ".join(name for name, _ in getattr(tool.handler, "_js_agents", ())) or "none"
        return (f"ERROR: this agent may start only the agents its agent.yaml `subagents:` names, "
                f"and {agent_id!r} is not one of them. agent_id is one of: {names}")
    return await task_async(
        tasks=args.get("tasks"),
        agent_id=str(args.get("agent_id", "")).strip(),
        session_id=args.get("session_id"),
        model=args.get("model", ""),
        background=args.get("background"),
        action=args.get("action", "run"),
        handle=args.get("handle"),
        timeout=args.get("timeout"),
        context=context,
        reasoning=args.get("reasoning", ""),
        message=args.get("message", ""),
        detail=args.get("detail"),
        labels=args.get("labels"),
    )


def _task_params(flags: tuple[str, ...]) -> dict:
    params = {
        "tasks": {"type": "array", "items": {"type": "string"}, "description": load_parameter_description('task', 'tasks')},
        "labels": {"type": "array", "items": {"type": "string"}, "description": load_parameter_description('task', 'labels')},
        "agent_id": {"type": "string", "description": load_parameter_description('task', 'agent_id')},
        "session_id": {"type": "string", "description": load_parameter_description('task', 'session_id')},
        "background": {"type": "boolean", "description": load_parameter_description('task', 'background')},
        "action": {"type": "string", "enum": list(ACTIONS), "default": "run", "description": load_parameter_description('task', 'action')},
        "handle": {"type": "string", "description": load_parameter_description('task', 'handle')},
        "message": {"type": "string", "description": load_parameter_description('task', 'message')},
        "timeout": {"type": "integer", "description": load_parameter_description('task', 'timeout')},
        "detail": {"type": "boolean", "description": load_parameter_description('task', 'detail')},
    }
    if "model_override" in flags:
        params["model"] = {"type": "string", "description": load_parameter_description('task', 'model')}
        params["reasoning"] = {"type": "string", "description": load_parameter_description('task', 'reasoning')}
    return params


def task_row(args: dict, text: str | None) -> Row | None:
    """The row for an action on the caller's task tree."""
    action = _job_action(args.get("action"))
    if action == "run":
        return None
    handle = str(text_or_default(args.get("handle")) or "").strip()
    about = f"{action} {handle}".strip()
    if text is None:
        return about, ""
    # A reply names its target first: `task t3 …` for a task, `t3.1 …` for a subagent.
    return about, outcome(text, drop="" if not handle else handle if "." in handle else f"task {handle}")


def _agent_list(agents: tuple[tuple[str, str], ...]) -> str:
    """The task description's list of the agents it runs: those under `subagents/`."""
    if not agents:
        return f"No agent is under {NAMESPACE}/, so a task call runs none."
    return "\n".join(f"- `{agent_id}`: {text}" if text else f"- `{agent_id}`" for agent_id, text in agents)


def _named_or_blank(args: dict[str, Any]) -> dict[str, Any]:
    """``args`` with a missing ``agent_id`` as "": the schema requires it, and
    the call is refused by the handler with the agents it may name (a run)
    or does not need it (the other actions)."""
    return args if "agent_id" in args else {**args, "agent_id": ""}


def may_start(agent_id: str, patterns: tuple[str, ...] | None) -> bool:
    """Whether an agent whose agent.yaml `subagents:` is ``patterns`` may start
    ``agent_id`` (`reader` or `subagents/reader`); None allows every agent."""
    if patterns is None:
        return True
    name = agent_id.strip().removeprefix(NAMESPACE + paths.AGENT_SEP)
    return any(fnmatchcase(name, pattern) for pattern in patterns)


def _handler(agents: tuple[tuple[str, str], ...], patterns: tuple[str, ...] | None):
    """The task tool's handler, carrying the agents its description lists and
    the `subagents:` patterns that chose them (None: every agent)."""
    @functools.wraps(task)
    def run(*args: Any, **kwargs: Any) -> str:
        return task(*args, **kwargs)

    run._js_fan_out = True  # type: ignore[attr-defined]
    run._js_agents = agents  # type: ignore[attr-defined]
    run._js_subagents = patterns  # type: ignore[attr-defined]
    return run


def narrowed(tool: Tool, patterns: tuple[str, ...] | None) -> Tool:
    """The task tool limited to the agents ``patterns`` names: its description
    lists only those, and a run naming another is refused."""
    if patterns is None:
        return tool
    agents = tuple(a for a in getattr(tool.handler, "_js_agents", ()) if may_start(a[0], patterns))
    flags = ("model_override",) if "model" in tool.params else ()
    fresh = tools(flags, agents)[0]
    return replace(tool, description=fresh.description, handler=_handler(agents, patterns))


def tools(flags: tuple[str, ...] = ("model_override",),
          agents: tuple[tuple[str, str], ...] = ()) -> tuple[Tool, ...]:
    """The task tool. ``agents`` is (name, description) of each agent under
    `subagents/` (`registry.described_agents`), listed in its description;
    an agent with no description is listed by name alone."""
    text = snippets.substitute(load_description("task", flags=flags), {"AGENT_LIST": _agent_list(agents)})
    return (
        Tool(
            "task",
            text,
            _handler(agents, None),
            _task_params(flags),
            required=("agent_id",),
            prepare_args=_named_or_blank,
            presentation=Presentation(key=("agent_id",), row=task_row),
        ),
    )
