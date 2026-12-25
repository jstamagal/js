"""Subagent delegation (task, the subagent gate). A task call runs only the
agents under `subagents/` (`NAMESPACE`, `callable_agent`)."""

from __future__ import annotations

import asyncio
import functools
import os
import re
import time
import weakref
from collections.abc import Callable, Coroutine
from contextlib import asynccontextmanager, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from fnmatch import fnmatchcase
from itertools import zip_longest
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .. import (
    board,
    board_watch,
    cli_options,
    config,
    history_record,
    login_defaults,
    memory,
    messages as msgs,
    model_roles,
    network_display,
    observer,
    oslock,
    output,
    owning_loop,
    paths,
    providers,
    routing,
    session_store,
    settings as _settings,
    snippets,
    stream_transport,
    supervisor,
    swarm,
    turn_settings as _turn_settings,
)
from ..capped_process import truncation_marker
from ..events import RefusableOnly
from ..mcp_config import resolve as resolve_mcp
from ..session_catalog import agent_left, last_stamp, record_session_start
from ..setting_values import parse_bool
from ..text_bytes import byte_size, cap_text
from ..toolkit import subagent_gate
from ..usage import session_key
from . import bus_tools, discovery, policy, subagent_budget, task_jobs, task_tree
from .core import MESSAGE_CAME, CancelledWithResult, Tool, ToolContext
from .descriptions import load_description, load_parameter_description
from .presentation import Presentation
from .sanitize import int_or_default, text_or_default
from .terminal import close_terminal_sessions

if TYPE_CHECKING:
    from ..routing import ModelRoute


@dataclass(frozen=True)
class _Settled:
    """What the subagents of one task call run as: the Config each one's chat
    is put into (`_child_cfg`), the agent's prompt for its model, not yet
    expanded, their tools, and where the model and the effort came from
    (`choose_model`, `_effort_from`)."""

    cfg: Any
    prompt_spec: Any
    registry: Any
    model_from: str
    effort_from: str


@dataclass
class _Call:
    """What the subagents of one task call share: its ``kind``, "task" (the
    task tool) or "background" (task with background=true); ``resumed``, a
    finished subagent run again (`task` send), whose model and effort are the
    ones it ran on, whoever runs it again; its ``sender``, `board.OWNER` when
    the user wrote its tasks; whether one of them has said that no window was
    free for it; and what the first to run settled for all."""

    kind: str = "task"
    resumed: bool = False
    sender: str = ""
    told_no_window: bool = False
    settled: _Settled | None = None
    # The place note by what the tree held when it was written.
    notes: dict[tuple[int, int], str] = field(default_factory=dict)


# Set in the coroutine each fan-out schedules, so it is the launching call's.
_CALL: ContextVar[_Call] = ContextVar("js_subagent_call")

# Opens a window for a subagent this context launches: called with the
# subagent_start fields, it returns the window (`subagent_windows.SubagentWindow`)
# or None when none is free. The REPL screen sets it; None means no windows.
window_opener: ContextVar[Any] = ContextVar("js_subagent_window_opener", default=None)


# The subagent turns running now, at any depth. Each runs on the settings its
# subagent started with.
_running = 0


@contextmanager
def _running_turn():
    """Count the body as a running subagent turn."""
    global _running
    _running += 1
    try:
        yield
    finally:
        _running -= 1


def running_count() -> int:
    """How many subagent turns are running now."""
    return _running


def _launch_fields(idx: int, total: int, agent: str, cfg: Any, tools: int, worker: task_jobs.Worker,
                   why: dict[str, Any]) -> dict[str, Any]:
    """What the subagent_start event says of a child about to run: what it
    is for, its own model, the effort its requests send, its tools and its
    session, and ``why``: its depth, where its model and effort came from
    and how full its tree is."""
    session = Path(cfg.session_file)
    saved = str(session) != os.devnull
    return {
        "agent": agent,
        "kind": _CALL.get().kind,
        "label": worker.label,
        # Its handle in the task tree, and the run's path.
        "handle": worker.handle,
        "path": session_store.run_path(session) if saved else agent,
        "index": idx,
        "total": total,
        "model": cfg.model,
        "provider": cfg.provider_id,
        "route": providers.qualified_model_id(cfg.provider_id, cfg.model),
        "effort": cfg.reasoning_effort or "",
        "tools": tools,
        "session": session_store.chat_label(session) if saved else "",
        "session_file": str(session) if saved else "",
        **why,
    }


def choose_model(parent_cfg: Any, prompt_spec: Any, model: str = "", role: str = "") -> tuple[str, str]:
    """The model a subagent runs on and where it came from, the first of:

    1. ``model``, the main agent's task call ("task");
    2. ``role``, the role of its name ("role", `role_of`);
    3. its agent.yaml `model:` ("agent.yaml"); neither under SUBAGENT_INHERIT_MODEL;
    4. the model the parent's turn runs on ("parent"): its /model switch or
       the model its own start chose included.

    Only the main agent's call names a model (`_prepare_fan_out` refuses one
    elsewhere), so a tree under one call runs on the model that call chose
    unless a role or an agent.yaml names its own."""
    if model:
        return model, "task"
    if role:
        return role, "role"
    agent_model = getattr(prompt_spec, "model", "") or ""
    if agent_model and not getattr(parent_cfg, "prefer_inherit", False):
        return agent_model, "agent.yaml"
    return parent_cfg.model, "parent"


# Where a resolved EFFORT came from, by `login_defaults` layer.
_EFFORT_LAYER_SOURCE = {"agent default": "agent.yaml", "server": "login", "model": "login", "asked": "role"}


def _effort_from(cfg: Any, prompt_spec: Any, reasoning: str) -> str:
    """Where a subagent's effort came from: "task", "env", "flag", "set",
    "role", "agent.yaml", "parent", or below those "jsrc", "login" or "default"."""
    if reasoning:
        return "task"
    own = getattr(prompt_spec, "reasoning_effort", None) is not None
    if getattr(cfg, "layer_jsrc", None) is None:
        return "role" if cfg.layer_asked or cfg.layer_role and not own else "agent.yaml" if own else "parent"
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


def _full_registry(cfg: Any) -> Any:
    """The registry the subagents of a caller on ``cfg`` select from."""
    from .registry import registry_for_workers

    return registry_for_workers(getattr(cfg, "prompt_roots", None), policy.schema_flags(cfg))


def _own_task_tool(registry: Any, roots: Any, patterns: tuple[str, ...] | None) -> Any:
    """``registry`` with a subagent's task tool in place of the main agent's:
    it offers no model or reasoning (`offers_model`), and lists the agents
    ``roots`` hold now."""
    from .registry import task_tool

    mine = narrowed(task_tool(roots or None, ()), patterns)
    return replace(registry, tools=tuple(
        replace(mine, source=tool.source) if is_fan_out_handler(tool.handler) else tool for tool in registry.tools))


def _place_note(total: int, parent: ToolContext, tree: tuple[int, int], delegates: bool) -> str:
    """The note a subagent's system prompt opens with: who started it and
    how many with it, at what depth, when it can start subagents how many it
    may (``tree``: how many its tree holds and its cap, `subagent_budget.held`),
    and what its board is for."""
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
        memory.append_message(session_file, history_record.js_message(snippets.render("prompt-changed")))
    return recorded


def _child_context(parent: ToolContext, registry: Any, agent: str) -> ToolContext:
    # A subagent gets its own kernel (kernel_session stays None) but the
    # parent's per-turn settings, which it keeps while it runs.
    child = ToolContext(cwd=parent.cwd, model=parent.model, **_turn_settings.inherit(parent))
    child.subagent_worker = parent.subagent_worker
    child.tool_registry = registry
    child.tool_ceiling = parent.tool_ceiling
    child.agent_id = agent
    child.passed_told = parent.passed_told
    child.task_depth = parent.task_depth + 1
    if child.tool_ceiling is not None:
        # A surface held to a list still has its board.
        child.tool_ceiling = child.tool_ceiling | bus_tools.BOARD_TOOLS
    return child


def _session_file_for_id(sessions_dir: Path, session_id: str) -> Path:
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
    return session_store.named(chat.parent, chat.name)


@contextmanager
def worker_session(session_file: Path):
    """Hold one worker's conversation through replay, execution and
    persistence: its chat's directory, held alone (`oslock.ChatHold`)."""
    if str(session_file) == os.devnull:
        yield
        return
    chat = session_store.chat_of(session_file.resolve())
    try:
        hold = oslock.ChatHold(chat, oslock.EXCLUSIVE, wait=False)
    except oslock.Busy as exc:
        raise ValueError(f"worker session is already running: {session_file}") from exc
    with hold:
        yield


def _child_cfg(cfg: Any, parent_file: Path, agent: str, session_id: str | None,
               ran: task_jobs.Worker | None = None) -> Any:
    """``cfg``, settled for a task call's subagents, with a chat for one of
    them: the one ``ran``, the finished run it goes on with, had, wherever it
    is; the one ``session_id`` names; else a new one, filed in the parent
    chat's `agents/`. A parent that is not saved has children that are not
    saved either."""
    if ran is not None and ran.chat is not None:
        session_file = Path(ran.chat.cfg.session_file)
        session_store.restore_rotated(session_file)
    elif str(parent_file) == os.devnull:
        session_file = parent_file
    elif session_id:
        session_file = _session_file_for_id(cfg.sessions_dir, session_id)
    else:
        session_file = session_store.claim_subagent(session_store.chat_of(parent_file), agent)
    return cfg.changed(session_file=session_file)


def agent_prompt_config(cfg: Any, agent: str) -> Any:
    from .. import persona

    return cfg.changed(agent_id=agent, prompts_dir=paths.agent_dirs(agent, persona.config_roots(cfg)))


def role_of(agent: str, parent_cfg: Any) -> ModelRoute | None:
    """The route of the role the subagent ``agent`` runs on: its name within
    `subagents/`, when MODEL_ROLES sets that role and something here runs it."""
    name = agent.removeprefix(NAMESPACE + paths.AGENT_SEP)
    if (name == agent or getattr(parent_cfg, "prefer_inherit", False)
            or model_roles.own(name, getattr(parent_cfg, "settings", None)) is None):
        return None
    route = routing.resolve((*routing.asks_of(parent_cfg), routing.Ask("role", model=name)), fetch=True)
    return route if route.pick is not None and route.pick.entry else None


def _stamped_role(parent_cfg: Any, session_id: str | None) -> str | None:
    """The role the finished subagent of chat ``session_id`` ran for."""
    if not session_id or str(parent_cfg.session_file) == os.devnull:
        return None
    chat = session_store.chat_of(Path(parent_cfg.session_file)) / paths.AGENTS_DIR / Path(session_id)
    role = (last_stamp(session_store.session_file_of(chat)) or {}).get("role")
    return role if isinstance(role, str) else None


def _settle(parent_context: ToolContext, parent_cfg: Any, full_registry: Any, agent: str, model: str,
            reasoning: str, model_route: ModelRoute | None, session_id: str | None = None) -> _Settled:
    """Settle the subagents of one task call: the agent, the model it routes
    to, its effort and its tools, selected from ``full_registry``. An agent
    that does not load, or a model that does not route, is `_NotSettled`."""
    from .. import run_assembly

    prompt_cfg = agent_prompt_config(parent_cfg, agent)
    try:
        prompt_spec = run_assembly.load_spec(prompt_cfg)
    except run_assembly.RunNotSettled as exc:
        raise _NotSettled(f"ERROR could not load agent {agent!r}: {exc}") from exc
    role = None if model or model_route is not None else role_of(agent, parent_cfg)
    chosen, model_from = choose_model(parent_cfg, prompt_spec, model, role.pick.role if role is not None else "")
    # A window that changes its agent (`go_on_as`) names no model and has no call.
    resumed = bool(model) and _CALL.get().resumed
    if resumed:
        model_from = "resumed"
    routed = parent_cfg
    if model_route is not None:
        routed = config.apply_route(parent_cfg, model_route, asks=model_route.asks)
        model_from = "window"
    elif role is not None:
        routed = config.apply_route(parent_cfg, role, asks=role.asks)
    elif model_from != "parent":
        ran = task_jobs.CURRENT_WORKER.get().resumes if resumed else None
        try:
            if ran is not None and ran.chat is not None:
                # As the chat is now: its window may have changed both while this run waited.
                reasoning = ran.chat.cfg.reasoning_effort or ""
                route = config.route_of(ran.chat.cfg)
                routed = config.apply_route(parent_cfg, route, asks=route.asks)
            elif resumed and (stamped := _stamped_role(parent_cfg, session_id)):
                provider, bare = providers.parse_model_prefix(chosen)
                routed = config.asked(parent_cfg, routing.Ask(routing.RESUME, model=bare, provider_id=provider,
                                                              whole=True, pins=False, role=stamped))
            else:
                routed = run_assembly.route(parent_cfg, chosen,
                                            f"{routing.AGENT} {agent}" if model_from == "agent.yaml" else "task")
        except Exception as exc:  # noqa: BLE001 - a model that does not route is the call's error
            raise _NotSettled(f"ERROR could not run agent {agent!r} on {chosen!r} (model from {model_from}): {exc}") from exc
    # The per-agent data dir holds that agent's latest.json and input history.
    # A subagent run is filed in its parent chat's `agents/`. MCP
    # policy is an agent authorization boundary, so resolve it for the child
    # from the merged settings instead of copying the parent's already-resolved
    # policy.
    parent_file = Path(parent_cfg.session_file)
    cfg = routed.changed(
        agent_id=agent,
        agent_dir=parent_cfg.agent_dir.parent / agent,
        sessions_dir=(parent_cfg.sessions_dir if str(parent_file) == os.devnull
                      else session_store.chat_of(parent_file) / paths.AGENTS_DIR),
        prompts_dir=prompt_cfg.prompts_dir,
        # --no-mcp is the whole run's: no subagent of it has a server either.
        mcp=None if cli_options.current().no_mcp else resolve_mcp(parent_cfg.settings),
    )
    try:
        # The child's tools and persona follow its own model, not the parent's.
        prompt_spec = run_assembly.for_model(prompt_spec, cfg)
    except run_assembly.RunNotSettled as exc:
        raise _NotSettled(f"ERROR could not load agent {agent!r}: {exc}") from exc
    if model_from == "parent":
        # The effort the parent runs at is passed on below, under the agent's own.
        cfg = cfg.changed(layer_role={}, layer_asked={})
    # Effort, the first of: the main agent's task call `reasoning`; the role's,
    # below the agent.yaml's when that names the role; the child's agent.yaml
    # `reasoning:`; EFFORT from env, a flag or
    # /set; the effort the parent's turn runs with. The
    # parent's effort is the child's agent-layer EFFORT, which its agent.yaml
    # replaces; `for_child` moves a resumed parent's stamp out of the resume
    # layer so it cannot beat agent.yaml.
    cfg = login_defaults.for_child(cfg)
    inherited = {} if cfg.layer_role else {"EFFORT": parent_cfg.reasoning_effort}
    cfg = cfg.changed(layer_agent={**{k: v for k, v in (cfg.layer_agent or {}).items() if k != "EFFORT"}, **inherited})
    cfg = login_defaults.with_agent(cfg, prompt_spec, inherit=True)
    if reasoning:
        # The tool call's reasoning wins, as its model does.
        cfg = cfg.changed(layer_asked={**(cfg.layer_asked or {}), "EFFORT": reasoning}, reasoning_effort=reasoning)
    if prompt_spec.reasoning_effort is not None or cfg.layer_asked or cfg.layer_role:
        # An agent.yaml or a role that names its effort beats the operator's,
        # for every turn it runs.
        cfg = login_defaults.with_own_effort(cfg)
    cfg = login_defaults.for_turn(cfg)
    if cfg.layer_jsrc is None:
        # A Config with no layers resolves nothing: agent.yaml's reasoning is
        # its effort, and its max_tokens its cap when it has none.
        if prompt_spec.reasoning_effort is not None and not cfg.layer_asked:
            cfg = cfg.changed(reasoning_effort=prompt_spec.reasoning_effort)
        if prompt_spec.max_output_tokens is not None and cfg.max_output_tokens is None:
            cfg = cfg.changed(max_output_tokens=prompt_spec.max_output_tokens)
    registry = full_registry.select(prompt_spec.tool_selectors, agent_id=agent,
                                    tool_aliases=prompt_spec.tool_aliases, subagents=prompt_spec.subagents, read_only=prompt_spec.read_only)
    if parent_context.task_depth + 1 >= _depth_cap(parent_context):
        registry = _without_fan_out(registry)
    elif _starts_subagents(registry):
        registry = _own_task_tool(registry, getattr(parent_cfg, "prompt_roots", None), prompt_spec.subagents)
    return _Settled(cfg, prompt_spec, bus_tools.with_board_tools(registry), model_from,
                    "resumed" if resumed and reasoning else _effort_from(cfg, prompt_spec, reasoning))


async def go_on_as(chat: Any, parent: ToolContext, agent: str) -> None:
    """The conversation ``chat`` of a finished subagent is ``agent``'s from its
    next turn on, settled as a run of ``agent`` that ``parent`` starts now, on
    the model and effort the chat has. Called with the chat held; raises
    ValueError, and changes nothing, when it does not settle."""
    from .. import compaction, run_assembly

    full_registry = _full_registry(parent.config)
    try:
        # Off the loop: a short name can wait for a login's model list.
        settled = await asyncio.to_thread(_settle, parent, parent.config, full_registry, agent, "", "",
                                          config.route_of(chat.cfg))
    except _NotSettled as exc:
        raise ValueError(str(exc).removeprefix("ERROR ")) from exc
    effort = chat.cfg.reasoning_effort
    cfg = login_defaults.for_turn(login_defaults.with_own_effort(settled.cfg).changed(
        session_file=chat.cfg.session_file, sessions_dir=chat.cfg.sessions_dir,
        reasoning_effort=effort, layer_resume={"EFFORT": effort}))
    prompt_spec = await asyncio.to_thread(run_assembly.expand, settled.prompt_spec, cfg)
    context, registry = chat.context, settled.registry
    worker = context.task_worker
    note = _place_note(1, parent, subagent_budget.held(worker, subagent_budget.tree_cap(parent)), _starts_subagents(registry))
    system = f"{note}\n\n{prompt_spec.system}"
    memory.hand_over(Path(cfg.session_file), chat.messages, worker.agent,
                     memory.agent_marks(agent, memory.config_stamp(cfg), system, prompt_spec.source))
    chat.cfg = context.config = cfg
    chat.registry = context.tool_registry = registry
    chat.system, context.agent_id, worker.agent = system, agent, agent
    compaction.history_rewritten(context)
    worker.model, worker.effort = providers.qualified_model_id(cfg.provider_id, cfg.model), cfg.reasoning_effort or ""


def _noted(chat: Any, text: str) -> dict:
    """The message ``text`` sends to ``chat``, which says so when the chat is
    another agent's than its last reply."""
    from .. import conversation

    note = conversation.agent_switch_note(chat.cfg, chat.messages)
    return conversation.noted({"role": "user", "content": text}, [note] if note else [])


class _NotSettled(Exception):
    """What a subagent answers when its call's agent or model does not
    settle: nothing starts, and no chat is left behind."""


# One lock per event loop: a loop's subagents settle one after another.
_settling: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = weakref.WeakKeyDictionary()


@asynccontextmanager
async def _one_at_a_time():
    """Settle one subagent per turn of the loop: a large fan-out settled in
    one go would hold the screen, which shares the loop, for all of it."""
    async with _settling.setdefault(asyncio.get_running_loop(), asyncio.Lock()):
        yield
        await asyncio.sleep(0)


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
    """Run one subagent of a task call in this process, on its node of the
    task tree (`task_jobs.CURRENT_WORKER`) and in a window of this screen when
    one is free: hold its chat, run its turns and the ones what is sent to it
    starts, and give its result."""
    from .. import agent_messages, conversation, run_assembly
    from ..conversation import Conversation
    from ..runtime import Telemetry

    prompt = str(item).strip()
    call = _CALL.get()
    worker = task_jobs.CURRENT_WORKER.get()
    async with _one_at_a_time():
        try:
            # Off the loop: a short name can wait for a login's model list.
            settled = call.settled = call.settled or await asyncio.to_thread(
                _settle, parent_context, parent_cfg, full_registry, agent_id, model, reasoning, model_route,
                global_session_id)
        except _NotSettled as exc:
            return task_jobs.WorkerFailure(str(exc))
        cfg = _child_cfg(settled.cfg, Path(parent_cfg.session_file), agent_id, global_session_id, worker.resumes)
    seat, registry = worker.seat, settled.registry
    session_file = Path(cfg.session_file)
    saved = str(session_file) != os.devnull

    def prepared() -> Any:
        """Its prompt, which may run shell commands, and the board's shim,
        which may compile: off the loop, which the screen shares."""
        board_watch.prepare()
        return run_assembly.expand(settled.prompt_spec, cfg)

    with worker_session(session_file):
        prompt_spec = await asyncio.to_thread(prepared)
        await owning_loop.one_per_pass()
        # How full its tree is: on its place note, its chat's first record
        # and its start event.
        tree = tree_started, tree_max = subagent_budget.held(worker, subagent_budget.tree_cap(parent_context))
        # Its system prompt opens with where it stands, so the agent's own
        # prompt stays the last word on its delivery and the task stays the
        # user message as given. Siblings of one call get the same note.
        note = call.notes.get(tree)
        if note is None:
            note = call.notes[tree] = _place_note(total, parent_context, tree, _starts_subagents(registry))
        prompt_spec = replace(prompt_spec, system=f"{note}\n\n{prompt_spec.system}")
        system = prompt_spec.system

        context = _child_context(parent_context, registry, agent_id)
        context.config = cfg
        context.seat = seat
        context.task_worker = worker
        context.usage_chain = (session_key(Path(parent_cfg.session_file), parent_context), *parent_context.usage_chain)
        context.net_label = f"Subagent {idx}"
        # Why it runs as it does, on its chat's first record and its start event.
        why = {"depth": context.task_depth, "model_from": settled.model_from, "effort_from": settled.effort_from,
               "tree_started": tree_started, "tree_max": tree_max}
        if saved:
            worker.session_file = session_file
            new = os.stat(session_file).st_size == 0
            handover = (memory.birth_marks(system, prompt_spec.source) if new
                        else [] if agent_left(session_file, agent_id) is None
                        else memory.agent_marks(agent_id, memory.config_stamp(cfg), system, prompt_spec.source))
            # Its handle, so a resumed parent finds this run among its tasks (`task_records`).
            record_session_start(session_file, cwd=context.cwd, agent=agent_id, model=cfg.model,
                                 provider=cfg.provider_id, mode="subagent", parent=str(parent_cfg.session_file),
                                 job_id=worker.handle,
                                 subagent={**why, "parent_agent": parent_context.agent_id,
                                           "effort": cfg.reasoning_effort}, handover=handover)
            if not new:
                system = kept_system_prompt(session_file, system, prompt_spec.source)
        messages = None
        if not saved and worker.resumes is not None:
            system, messages = worker.resumes.chat.system, worker.resumes.chat.messages
        telemetry = Telemetry(session_file=session_file)
        chat = worker.chat = Conversation(cfg, system, registry=registry, context=context, telemetry=telemetry,
                                          messages=messages)
        worker.resumes = None
        launch = _launch_fields(idx, total, agent_id, cfg, len(registry.tools), worker, why)
        # The window it shows in: None with no windows, 0 when none was free.
        opener = window_opener.get()
        window = opener(launch) if opener is not None else None
        launch["window"] = window.number if window is not None else None if opener is None else 0
        # The first of a fan-out to find no window free says why; the rest of
        # it say nothing of a window.
        launch["no_window_reason"] = launch["window"] == 0 and not call.told_no_window
        call.told_no_window |= launch["no_window_reason"]
        # What came for it: a line typed in its window, or on the board.
        typed = window.steer if window is not None else lambda: None
        context.stops.message_waits = lambda: bool(window is not None and window.inbox) or board.urgent(seat)
        # Its node in the tree: what a poll of its handle shows, where a sent
        # message goes, and where the tasks its turns start hang.
        worker.agent = agent_id
        worker.model, worker.effort = launch["route"], launch["effort"]
        worker.window = launch["window"]
        worker.context = context
        worker.track_usage(session_key(session_file, context))
        start = output.event("subagent_start", **launch)
        # The owner sees the answer to a line he typed where he typed it.
        announced = not worker.job.typed
        if announced:
            output.emit(start)
        board.opening(seat, prompt, launch["route"], launch["effort"])
        board_watch.watch(seat, context)
        board.first_worker(seat)
        if window is not None:
            # Its window shows what it streams, as window 1 shows a REPL turn.
            telemetry = chat.telemetry = window.telemetry(session_file)
            window.running(context, prompt)
            if announced:
                window.notice(telemetry, start)
        elif opener is not None:
            # Shown nowhere in the REPL, its retries included.
            telemetry.sink = output.Unattended()
        telemetry.sink = output.followed(output.sink_of(telemetry))
        started = time.monotonic()
        # Its answers to the turns before the one it ended on.
        answered: list[str] = []
        outcome = "error"
        error: str | None = None
        pickups = board.Pickups(seat, chat.messages, registry.public_aliases.get(
            discovery.DISCOVERY_TOOL_NAME, discovery.DISCOVERY_TOOL_NAME))

        async def turn(message: dict, **kwargs: Any) -> None:
            """A turn of its chat, with a note in it when the owner stops it in its window."""
            context.stops.interrupted = None
            try:
                await chat.turn(message, **kwargs)
            except asyncio.CancelledError:
                if context.stops.interrupted is not None:
                    conversation.note_interrupted(chat, in_tool=context.stops.interrupted)
                    msgs.say(msgs.TURN_INTERRUPTED_KEPT)
                raise

        async def steer() -> dict | None:
            """What came for it, read at a tool boundary: the lines typed in
            its window, its inbox and its tasks' results. It is part of the
            running turn, not a new one. A paused one holds here."""
            await worker.hold()
            pickups()
            return came([typed(), worker.take_inbox()], task_notes(context), steered=True)

        turn_kwargs = {
            "trace": window is not None,
            "suppress_output": window is None,
            "sampling": login_defaults.sampling(cfg),
            "event_hooks": (None if parent_context.tool_call_hooks is None
                            else RefusableOnly(parent_context.tool_call_hooks)),
            "approve": parent_context.tool_approval,
            "steer": steer,
        }
        try:
            with _running_turn(), window.writing() if window is not None else nullcontext():
                await worker.hold()
                await agent_messages.initialize(cfg, prompt_spec, chat.messages, telemetry, tool_registry=registry,
                                                tool_context=context, checkpoint=chat.save, **turn_kwargs)
                message = _noted(chat, prompt)
                if call.sender != board.OWNER:
                    message["typed"] = None  # nothing the user wrote (`memory.user_wrote`)
                await turn(message, **turn_kwargs)
                # What was sent to it after its last tool call is its next
                # turn; the answer it had given stays in its result.
                while (more := await _next_message(worker, context, typed)) is not None:
                    answered.append(chat.answer().strip())
                    await turn(more, **turn_kwargs)
            outcome = "ok"
        except snippets.SnippetError:
            raise
        except Exception as exc:  # noqa: BLE001
            said = network_display.error_text(exc)
            error = f"ERROR {said}"
            stream_transport.say_or_print(network_display.LabelledLine(context.net_label, said))
        except BaseException:
            outcome = "cancelled"
            raise
        finally:
            used = worker.own_usage()
            end = output.event("subagent_end", **launch, outcome=outcome, elapsed_s=time.monotonic() - started,
                               prompt_tokens=used.input_tokens, output_tokens=used.output_tokens)
            if announced:
                output.emit(end)
            close_child_tools(context)
            if window is not None and announced:
                window.notice(telemetry, end)

    if outcome == "ok" and announced and observer.wanted(cfg, agent_id.removeprefix(NAMESPACE + paths.AGENT_SEP)):
        # Its chat is let go: the observer reads it in the background.
        observer.observe(seat, worker.job.owner, chat, turn_kwargs["sampling"])
    # Its result ends with a digest of what js posted for it, its last changes included.
    board_watch.unwatch(seat)
    text = _result_text(parent_context, total, "" if error else chat.answer().strip() or "(no final response)",
                        answered, error, board.digest(seat))
    return text if error is None else task_jobs.WorkerFailure(text)


def task_notes(context: ToolContext) -> list[str]:
    """The results of the background tasks a subagent or a swarm agent started, as the main agent gets them."""
    return task_jobs.completion_notes(context.task_owner, int(context.max_tool_result_bytes or 0))


def came(messages: list[dict | None], notes: list[str], **flags: bool) -> dict | None:
    """``messages`` and js's ``notes`` as the one message a subagent or a swarm agent reads."""
    sent = [message for message in messages if message is not None]
    if not sent and not notes:
        return None
    authors = {history_record.author(message) for message in sent} | ({"js"} if notes else set())
    return task_jobs.joined([*(message["content"] for message in sent), *notes], authors, **flags)


async def _next_message(worker: task_jobs.Worker, context: ToolContext,
                        typed: Callable[[], dict | None]) -> dict | None:
    """What a subagent's next turn answers once a turn has ended: what was
    ``typed`` in its window and sent to it since, and its tasks' results; None
    when nothing came and it ends. While a task it stopped waiting on to answer
    a message runs on, it waits for it, or for a message, with no model call. It waits, too, for the
    observers still reading the workers it started (`js.observer`): a flag is
    a turn of its own."""
    owner = context.task_owner

    def told() -> bool:
        return board.wake_due(worker.seat) or context.stops.message_waits()

    while True:
        await worker.hold()
        notes = task_notes(context)
        if not notes and not told() and _waited_on(owner):
            async with subagent_gate.lend_slot():
                while _waited_on(owner) and not task_jobs.unread(owner) and not told():
                    await swarm.next_look()
            continue
        line = typed()
        return came([line, worker.take_inbox(last=not notes and line is None)], notes)


def _result_text(parent_context: ToolContext, total: int, last: str, answered: list[str], error: str | None,
                 told: str) -> str:
    """A subagent's result: what it ``answered`` before its ``last`` answer and
    that one, or its ``error`` ahead of them, then ``told``, its board's
    digest, held to its share of its caller's budget."""
    if error is not None and not answered:
        return f"{error}\n\n{told}" if told else error
    earlier = [answer for answer in answered if answer]

    # Give each child a FAIR SHARE of the aggregate budget, not the whole thing.
    # The parent's dispatch layer re-clips the joined TASK_RESULTS at
    # max_tool_result_bytes; if every child could fill that full budget, one fat
    # sibling would fill it alone and the aggregate re-clip would slice the rest
    # away — the short siblings vanish. Capping each at budget//total bounds a fat
    # sibling to its 1/N slice, so the short ones always survive the join. (A run
    # where ALL N are fat still trims the tail at the aggregate cap — inherent to a
    # fixed budget, not silent starvation.) Read the parent context: the child's
    # runtime rewrites its own max_tool_result_bytes mid-turn.
    budget = int(parent_context.max_tool_result_bytes or 0)
    cap = budget // max(1, total) if budget > 0 and parent_context.subagent_result_share else 0
    marker = f"\n{truncation_marker(cap, 'TOOL_RESULT_MAX')}"
    if told and cap:
        # The digest comes out of its share, when it leaves the answer most of it.
        told = told if byte_size(told) + 2 <= cap // 4 else ""
        cap -= byte_size(told) + 2 if told else 0
    if error is not None:
        # A further turn that failed leads with its error, so the result reads
        # as one that failed and the cap keeps the error; the answers before
        # it follow.
        text = "\n\n".join([error, *earlier])
        text = cap_text(text, cap, marker) if cap else text
    else:
        before = "\n\n".join(earlier)
        if cap:
            # The answer to the last message is kept, up to the share; the answers
            # before it take the room it leaves.
            last = cap_text(last, cap, marker)
            room = cap - byte_size(last) - 2
            before = cap_text(before, room, marker) if before and room > 0 else ""
        text = f"{before}\n\n{last}" if before else last
    return f"{text}\n\n{told}" if told else text


def _waited_on(owner: str) -> bool:
    """What a subagent waits for before it ends: a task it stopped waiting
    on to answer a message (`_left_running`), still running or with a result
    it has not had, or an observer still reading a worker it started."""
    return any(job.cut_short for job in task_jobs.outstanding(owner)) or observer.pending(owner)


def close_child_tools(child_context: ToolContext) -> None:
    """Close an agent's terminal sessions and its private kernel: a subagent's
    when its turn ends, a swarm agent's when it ends."""
    close_terminal_sessions(child_context)
    if child_context.kernel_session is not None:
        child_context.kernel_session.shutdown()
        child_context.kernel_session = None


def _subagent_worker_cap(context: ToolContext) -> int:
    """SUBAGENT_WORKERS_MAX as ``context`` has it: the most subagents running at
    once in the whole process."""
    default = _settings.default_value("SUBAGENT_WORKERS_MAX")
    return int_or_default(context.subagent_max_workers, default, minimum=1)


@dataclass(frozen=True)
class _Run:
    """A task call that passed its checks: the full id of its agent, its
    (index, task) items, the label each was given, "" for none, and the
    coroutine that runs one of them."""

    agent_id: str
    items: list[tuple[int, str]]
    labels: list[str]
    start: Callable[[int, Any], Coroutine[Any, Any, str | task_jobs.WorkerFailure]]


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
    sender: str = "",
) -> _Run:
    """Validate a task call; `task_jobs.Refused` says why it does not run.
    ``labels`` says what each task is for, in task order; a task without one
    is labelled from its text.

    Used by both the awaitable (live-turn) and sync
    (REPL) paths so the two rails can never drift. ``any_agent`` runs
    ``agent_id`` as given, outside that rule: the operator's own choice (a
    window's agent), or a subagent resumed after it was admitted.
    ``resumed`` runs a subagent again on the ``model`` and ``reasoning`` it
    ran on, which any caller may then name. The
    budget is held when the call's job opens (`task_jobs.open_job`). Each coroutine
    takes a slot of the process-wide gate, so subagents at every depth and
    from every call together never run more than SUBAGENT_WORKERS_MAX at
    once; a subagent waiting on its own subagents lends them its slot."""
    if (model or reasoning) and not offers_model(context) and not resumed:
        raise task_jobs.Refused(_model_refusal(context))
    if not isinstance(tasks, list):
        raise task_jobs.Refused("ERROR: task tasks must be a list of strings")
    if any(not isinstance(item, str) for item in tasks):
        raise task_jobs.Refused("ERROR: task tasks must be strings")
    if labels is not None and (not isinstance(labels, list) or any(not isinstance(label, str) for label in labels)):
        raise task_jobs.Refused("ERROR: task labels must be a list of strings")
    # Each label stays with its task when empty tasks are dropped.
    labelled = [(item.strip(), label.strip()) for item, label in zip_longest(tasks, (labels or ())[:len(tasks)], fillvalue="")
                if item.strip()]
    if not labelled:
        raise task_jobs.Refused("ERROR: task requires at least one non-empty task")
    if session_id and len(labelled) > 1:
        raise task_jobs.Refused(
            "ERROR: session_id runs one task per session. Pass a single task, or omit "
            "session_id so each parallel worker gets its own fresh session.")

    max_depth = _depth_cap(context)
    if context.task_depth >= max_depth:
        raise task_jobs.Refused(f"ERROR: task recursion depth limit reached ({max_depth})")

    from .. import persona as P

    if any_agent:
        try:
            config.validate_agent_id(agent_id)
        except ValueError as exc:
            raise task_jobs.Refused(f"ERROR: {exc}") from exc

    worker = context.subagent_worker or _run_one_task_async
    # With no chat to file it under, the run is a chat of its own, kind `task`.
    parent_cfg = context.config or config.from_env(save_session=True, chat_kind="task")
    # The roots the child loads from (`agent_prompt_config`); a config that
    # names none searches the home's.
    roots = (P.config_roots(parent_cfg) if getattr(parent_cfg, "prompt_roots", None)
             or getattr(parent_cfg, "prompts_dir", None) else None)
    if not any_agent:
        agent_id, refused = callable_agent(agent_id, roots)
        if refused:
            raise task_jobs.Refused(refused)
    full_registry = _full_registry(parent_cfg)
    limit = _subagent_worker_cap(context)
    call = _Call(kind, resumed, sender)
    more = {**({"reasoning": reasoning} if reasoning else {}),
            **({"model_route": model_route} if model_route is not None else {})}

    async def start(idx: int, item: Any) -> str | task_jobs.WorkerFailure:
        _CALL.set(call)
        node = task_jobs.CURRENT_WORKER.get()
        node.queue()
        async with subagent_gate.slot(limit):
            node.begin()
            return await worker(idx, len(labelled), item, context, parent_cfg, full_registry, agent_id, session_id,
                                model, **more)

    return _Run(agent_id, list(enumerate((item for item, _label in labelled), 1)),
                [label for _item, label in labelled], start)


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
    ``roots``: ``agent_id`` given by its name within `subagents/` (`do`,
    `group/leaf`) or whole (`subagents/do`). ("", the ERROR naming the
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
            "unless MODEL_ROLES or their agent.yaml names one.")


def _assemble_task_results(results: list[str], agent_id: str, job: task_jobs.TaskJob | None = None) -> str:
    """One task returns the worker's text verbatim, so an agent whose contract is
    "reply with exactly X" round-trips. A fan-out is numbered in task order under
    one header, with the tree's summary line when its workers started
    subagents of their own (``job``'s, `task_tree.summary_line`). A
    background job's notes carry that line instead."""
    if len(results) == 1:
        return results[0]
    below = [task_tree.summary_line(job)] if job is not None and any(w.children for w in job.workers) else []
    return "\n\n".join([f"TASK_RESULTS agent={agent_id}", *below,
                        *(f"{idx}. {text}" for idx, text in enumerate(results, 1))])


def _flag(raw: Any) -> bool:
    if isinstance(raw, str):
        return parse_bool(raw) is True
    return bool(raw)


def _job_action(action: Any) -> str:
    return (text_or_default(action, "run") or "run").strip().lower()


ACTIONS = ("run", "list", "poll", "wait", "kill", "pause", "resume", "send")


_TASK_HANDLE = re.compile(r"t[1-9][0-9]*(?:\.0*[1-9][0-9]*)?")


def _pollable(context: ToolContext) -> bool:
    registry = context.tool_registry
    return registry is None or registry.resolve("task") is not None


def _start(run: _Run, context: ToolContext, *, background: bool = True) -> task_jobs.TaskJob:
    def assemble(results: list[str]) -> str:
        return _assemble_task_results(results, run.agent_id, None if background else job)

    job = task_jobs.start(context, run.items, run.start, assemble, agent_id=run.agent_id, background=background,
                          labels=run.labels)
    return job


def _started(job: task_jobs.TaskJob, context: ToolContext) -> str:
    """What the call that started the background ``job`` answers."""
    return task_jobs.started_text(job, pollable=_pollable(context),
                                  comes_back=_when_idle(context) if _result_wakes(context) else None,
                                  left=subagent_budget.left(context))


def _results_come_back(context: ToolContext) -> bool:
    """True where the result of a task left running is handed back on its
    own (``ToolContext.delivers_task_results``): the REPL's main agent and a
    `-p` run, not a subagent, whose turn ends with its answer. There the
    caller never waits on its tasks, so the operator can talk to it while
    they run."""
    return context.task_depth == 0 and context.delivers_task_results


def _result_wakes(context: ToolContext) -> bool:
    """True, too, for a swarm agent, which may also wait on a task."""
    return _results_come_back(context) or getattr(context.seat, "recruiter", None) is not None


def _when_idle(context: ToolContext) -> str:
    """How a finished task's result reaches an idle caller whose results come
    back: a turn of its own for a swarm agent and with SUBAGENT_WAKE on, else
    the next user message."""
    if not _results_come_back(context) or _settings.knob(getattr(context.config, "settings", None), "SUBAGENT_WAKE"):
        return "starts a new turn when you are idle"
    return "rides the operator's next message when you are idle"


def _in_background(background: Any, context: ToolContext) -> bool:
    """Always on where results come back (`_results_come_back`); elsewhere
    ``background`` as given, off when unset."""
    return _results_come_back(context) or _flag(background)


# The handle that names every interrupted subagent of the caller.
INTERRUPTED = "interrupted"


def _drop(workers: list[task_jobs.Worker]) -> str:
    """Interrupted subagents the caller gives up on: never restarted."""
    for worker in workers:
        worker.fate = "stopped"
        task_jobs.trim(worker.job.owner)
    return "\n".join(f"killed {w.handle}: it was interrupted and will not be restarted" for w in workers)


def _restart(workers: list[task_jobs.Worker], model: str, reasoning: str, context: ToolContext) -> str:
    """Run each interrupted subagent again: one that had started its turn
    continues its own chat, told its turn was cut off; one that never
    started, or whose chat kept none of its turn, is given its task again."""
    blocks = []
    for worker in workers:
        item = worker.interrupted
        note = snippets.render("subagent-restart")
        text = note if item.ran else f"{item.task}\n\n{note}" if item.began else item.task
        try:
            job = _go_on(worker, text, context, model, reasoning, worker.label)
        except task_jobs.Refused as refused:
            blocks.append(f"ERROR {worker.handle} was not restarted: {refused}")
            continue
        worker.fate = "restarted"
        _record(job.workers[0], context, "task_restarted", of=item.handle, session_id=str(worker.session_file or ""))
        blocks.append(f"restarted {worker.handle} as {job.id}\n{_started(job, context)}")
    task_jobs.trim(context.task_owner)
    return "\n\n".join(blocks)


async def _kill(target: task_jobs.TaskJob | task_jobs.Worker) -> str:
    """Stop ``target`` and everything beneath it, wait for it to wind down,
    and say what stopped."""
    kill = task_jobs.kill_tree(target)

    def reply() -> str:
        if isinstance(target, task_jobs.TaskJob):
            if not kill.stopping and not target.running():
                # Nothing left to stop: the result is the answer.
                return task_jobs.report(target, "kill")
            target.mark_delivered()
        return task_tree.kill_text(kill, task_jobs.KILL_GRACE_S)

    try:
        await task_jobs.wait_killed(kill, task_jobs.KILL_GRACE_S)
    except asyncio.CancelledError as cancelled:
        # The kill is done as it is asked for: a call cancelled while
        # what it stopped winds down still says what it did.
        raise CancelledWithResult(reply()) from cancelled
    return reply()


async def _wait(target: task_jobs.TaskJob | task_jobs.Worker, timeout: Any, context: ToolContext, detail: bool) -> str:
    """Block for ``target`` to end, up to ``timeout`` seconds (None: until it
    has), then say how it stands."""
    limit = None if timeout is None else float(int_or_default(timeout, 0, minimum=0))
    told = False
    if limit != 0:
        # The deadline bounds the wait on the target. The caller then
        # takes its turn at the gate before resuming.
        async with subagent_gate.lend_slot() if target.running() else nullcontext():
            waited = asyncio.ensure_future(task_jobs.wait_async(target, limit))
            told = not await _until_done_or_told(waited, context)
            if told:
                waited.cancel()
    reply = (task_tree.worker_text(target) if isinstance(target, task_jobs.Worker)
             else task_jobs.report(target, "wait", detail=detail))
    return f"{reply}\n{MESSAGE_CAME}" if told else reply


def _send(job: task_jobs.TaskJob, worker: task_jobs.Worker | None, handle: str, text: str, sender: str, model: str,
          reasoning: str, context: ToolContext) -> str:
    """Put ``text`` in the inbox of ``worker``, or of each running subagent of
    ``job``. A finished subagent runs again on its session."""
    if worker is None:
        # A job of several: each of its running subagents gets it.
        reached = [w for w in job.workers if w.running() and w.send(text, sender)]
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
    if worker.session_file is None and worker.chat is None:
        return f"ERROR: {worker.handle} has no saved session to continue"
    return _resumed(worker, handle, text, sender, model, reasoning, context)


def _go_on(worker: task_jobs.Worker, text: str, context: ToolContext, model: str = "", reasoning: str = "",
           label: str = "", *, background: bool = True, sender: str = "") -> task_jobs.TaskJob:
    """Run the finished or interrupted ``worker`` again on its chat: on the
    model and effort it ran on, unless the call names others."""
    session = str(session_store.chat_of(worker.session_file)) if worker.session_file is not None else None
    run = _prepare_fan_out([text], worker.agent, session, model or worker.model, context, reasoning or worker.effort,
                           "background" if background else "task", [label], any_agent=True,
                           resumed=not (model or reasoning), sender=sender)
    job = _start(run, context, background=background)
    worker.go_on_as(job.workers[0])
    return job


def _record(worker: task_jobs.Worker, context: ToolContext, kind: str, **fields: Any) -> None:
    """Note the start and the end of a run in the main chat, where no result
    of a task call has to say them (`task_records`)."""
    note = functools.partial(memory.append_event, Path(context.config.session_file), handle=worker.handle)
    note(kind, **fields)

    def ended(_task: asyncio.Task) -> None:
        # One that js took with it as it ended has no end.
        if worker.stopped or worker.state != "stopped":
            note("task_ended")

    worker.task.add_done_callback(ended)


def start_typed(text: str, context: ToolContext, *, ran: task_jobs.Worker | None = None, agent: str = "",
                model_route: ModelRoute | None = None) -> task_jobs.Worker:
    """The run a line the operator typed in a subagent's window starts: the
    chat of the finished ``ran`` goes on, or a new one of ``agent``, whichever
    agent that is, on ``model_route`` when he picked one. It is his: nobody
    else is told its result."""
    if ran is None:
        job = _start(_prepare_fan_out([text], agent, None, "", context, any_agent=True, model_route=model_route,
                                      sender=board.OWNER), context, background=False)
    else:
        job = _go_on(ran, text, context, label=ran.label, background=False, sender=board.OWNER)
        job.typed = True
    worker = job.workers[0]
    _record(worker, context, "task_typed", agent=worker.agent, label=worker.label, task=text,
            model=ran.model if ran else "", reasoning=ran.effort if ran else "",
            session_id=str(ran.session_file or "") if ran else "")
    return worker


def _resumed(worker: task_jobs.Worker, handle: str, text: str, sender: str, model: str, reasoning: str,
             context: ToolContext) -> str:
    """Run the finished ``worker`` again in the background (`_go_on`).
    ``handle`` is what the call named it by."""
    started = _started(_go_on(worker, text, context, model, reasoning, sender=sender), context)
    # Said before its handle line, which stays the last.
    lead, _, last = started.rpartition("\n")
    runs_on = ", effort ".join(part for part in (worker.model, worker.effort) if part)
    if (model or worker.model, reasoning or worker.effort) == (worker.model, worker.effort):
        said = (f"It continues {handle}'s chat, which holds what it did and said, on what it ran on"
                + (f": {runs_on}." if runs_on else "."))
    else:
        said = (f"{handle} ran on {runs_on}: on another model or effort it reads its whole chat again without the "
                "cache. For a small follow-up a new worker with a short brief costs far less.")
    return f"{lead}\n{said}\n{last}"


async def _act(action: str, handle: Any, message: Any, timeout: Any, model: str, reasoning: str,
               context: ToolContext, *, detail: bool, sender: str) -> str:
    """What an action on the caller's trees answers. A handle names any job
    or subagent in them. ``sender`` is who a message is from on the board:
    the caller's seat unless named (the owner's)."""
    if action not in ACTIONS:
        return f"ERROR: unknown action {action!r}; expected one of {', '.join(ACTIONS)}"
    if action == "list":
        return task_jobs.list_text(context.task_owner, detail=detail)
    if action == "wait" and _results_come_back(context):
        return ("ERROR: wait is for subagents. Your tasks' results come to you on their own: "
                f"a finished task's result reaches you at your next tool call, or {_when_idle(context)}. "
                "If you have nothing else to do, end your turn; the operator can talk to you meanwhile.")
    wanted = handle.strip() if isinstance(handle, str) else ""
    # A subagent's handle names it and what is beneath it; a task's handle
    # names the task.
    target: task_jobs.TaskJob | task_jobs.Worker | None = None
    job = worker = None
    if wanted != INTERRUPTED or action not in ("resume", "kill"):
        if handle is not None and not _TASK_HANDLE.fullmatch(wanted):
            return "ERROR: expected a task handle (t1) or worker handle (t1.2)"
        job, worker = task_jobs.find_worker(wanted or None, context.task_owner)
        target = worker if "." in wanted else job
        if target is None:
            if action == "poll" and wanted:
                return f"no task status available for {wanted}"
            if job is None:
                return f"ERROR: no task{' ' + wanted if wanted else ''} to {action}"
            return f"ERROR: task {job.id} has no subagent {wanted}"
    if action in ("send", "kill", "pause", "resume"):
        # One whose chat has gone on since is reached where it runs now.
        if worker is not None and (now := worker.latest()) is not worker and (now.running() or action == "send"):
            target, job, worker = (now if target is worker else now.job), now.job, now
        if (action == "send" and not sender and worker is not None and worker.running()
                and worker.seat.up == board.OWNER and job.owner == context.task_owner):
            # The owner started it, and this is his main agent. From here on it answers what the run asks
            # and gets its result; a subagent has no handle for it, so there the run stays the owner's.
            worker.seat.up = board.seat_of(context).name
            job.hand_back()
    if action in ("resume", "kill"):
        stuck = task_jobs.interrupted_workers(context.task_owner, target)
        if stuck:
            return _restart(stuck, model, reasoning, context) if action == "resume" else _drop(stuck)
        if target is None:
            return "ERROR: no interrupted subagents"
    if action == "send":
        text = str(text_or_default(message) or "").strip()
        if not text:
            return 'ERROR: send needs a message'
        return _send(job, worker, wanted or job.id, text, sender or board.seat_of(context).name, model, reasoning, context)
    if action == "wait":
        return await _wait(target, timeout, context, detail)
    if action == "kill":
        return await _kill(target)
    if action == "poll":
        return (task_tree.worker_text(target) if isinstance(target, task_jobs.Worker)
                else task_jobs.report(target, "poll", detail=detail))
    paused = action == "pause"
    return task_tree.pause_text(target, task_jobs.pause_tree(target, paused), paused)


def task(*args: Any, **call: Any) -> str:
    """`task_async` for a caller off any loop (`/agents` on its worker
    thread): run on the REPL's loop when there is one, else on its own."""
    sup = supervisor.get_current()
    if sup is not None:
        return asyncio.run_coroutine_threadsafe(task_async(*args, **call), sup.loop).result()
    return owning_loop.run_owning_loop(task_async(*args, **call))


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
    *,
    sender: str = "",
) -> str:
    """The task tool. Child turns are awaited on the caller's loop, which
    holds no dispatch thread (see ``turn_dispatch.dispatch_batch``).
    ``sender`` names who a message or the tasks are from when it is not the
    caller (`board.OWNER`: the user typed them)."""
    assert context is not None
    action = _job_action(action)
    model = str(model or "").strip()
    reasoning = str(reasoning or "").strip().lower()
    try:
        if action != "run":
            return await _act(action, handle, message, timeout, model, reasoning, context,
                              detail=_flag(detail), sender=sender)
        in_background = _in_background(background, context)
        run = _prepare_fan_out(tasks, str(agent_id or "").strip(), session_id, model, context, reasoning,
                               "background" if in_background else "task", labels, sender=sender)
        if in_background:
            return _started(_start(run, context), context)
        job = _start(run, context, background=False)
    except task_jobs.Refused as refused:
        return str(refused)
    try:
        async with subagent_gate.lend_slot():
            if not await _until_done_or_told(job.task, context):
                # A question from below, or word from above, cuts the wait
                # short: the job runs on in the background, its result coming
                # back as a background task's does.
                return _left_running(job)
    except asyncio.CancelledError:
        # The subagents a cancelled call waits on end before it does.
        if left := job.cancel_workers():
            await asyncio.wait(left)
        raise
    return job.result()


async def _until_done_or_told(work: asyncio.Future, context: ToolContext) -> bool:
    """Await ``work``; True when it finished, False when the subagent or the
    swarm agent that waits was told something first that it should see now
    (`StopScope.message_waits`). The main agent is not cut short: its waits do
    not block its messages."""
    if _results_come_back(context):
        await work
        return True

    async def message() -> None:
        while not context.stops.message_waits():
            await swarm.next_look()

    told = asyncio.ensure_future(message())
    try:
        await asyncio.wait({work, told}, return_when=asyncio.FIRST_COMPLETED)
    except asyncio.CancelledError:
        work.cancel()
        raise
    finally:
        told.cancel()
    return work.done()


def _left_running(job: task_jobs.TaskJob) -> str:
    """What a call answers that stopped waiting on ``job`` for a message."""
    job.hand_back()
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
    if _job_action(args.get("action", "run")) == "run" and not may_start(agent_id, patterns):
        names = ", ".join(name for name, _ in getattr(tool.handler, "_js_agents", ())) or "none"
        return (f"ERROR: this agent may start only the agents its agent.yaml `subagents:` names, "
                f"and {agent_id!r} is not one of them. agent_id is one of: {names}")
    taken = ("tasks", "session_id", "model", "background", "action", "handle", "timeout", "reasoning", "message",
             "detail", "labels")
    return await task_async(agent_id=agent_id, context=context, **{name: args[name] for name in taken if name in args})


def _task_params(flags: tuple[str, ...]) -> dict:
    strings = {"type": "array", "items": {"type": "string"}}
    text = {"type": "string"}
    schemas = {
        "tasks": strings,
        "labels": strings,
        "agent_id": text,
        "session_id": text,
        "background": {"type": "boolean"},
        "action": {"type": "string", "enum": list(ACTIONS), "default": "run"},
        "handle": text,
        "message": text,
        "timeout": {"type": "integer"},
        "detail": {"type": "boolean"},
        **({"model": text, "reasoning": text} if "model_override" in flags else {}),
    }
    return {name: {**schema, "description": load_parameter_description("task", name)}
            for name, schema in schemas.items()}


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
    ``agent_id`` (`look` or `subagents/look`); None allows every agent."""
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
            presentation=Presentation(key=("agent_id", "action"),
                                      counts=lambda args: "agent" if isinstance(args.get("tasks"), list) else ""),
        ),
    )
