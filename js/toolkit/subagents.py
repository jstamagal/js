"""Subagent delegation (task, named-agent tools, the subagent gate)."""

from __future__ import annotations

import asyncio
import os
import time
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from .. import (
    config,
    login_defaults,
    oslock,
    output,
    owning_loop,
    paths,
    session_store,
    settings as _settings,
    snippets,
    supervisor,
    turn_settings as _turn_settings,
)
from ..events import RefusableOnly
from ..mcp_config import resolve as resolve_mcp
from ..session_catalog import record_session_start
from ..text_bytes import byte_size, cap_text
from ..toolkit import subagent_gate
from ..usage import session_key
from . import subagent_budget, task_jobs
from .core import Tool, ToolContext
from .descriptions import load_description, load_parameter_description
from .presentation import Presentation
from .sanitize import int_or_default, text_or_default
from .terminal import close_terminal_sessions


@dataclass(frozen=True)
class SubagentAssembly:
    """Services and output policy shared by a parent's delegated turns."""

    config_factory: Any = None
    registry_factory: Any = None
    worker: Any = None
    turn: Any = None
    write_latest: Any = None
    suppress_output: bool = True


# How the running subagent was launched: "task" (the task tool), "agent" (a
# named-agent tool) or "background" (task with background=true). Set in the
# coroutine each fan-out schedules, so it is the launching call's.
_LAUNCH_KIND: ContextVar[str] = ContextVar("js_subagent_launch_kind", default="task")

# Opens a window for a subagent this context launches: called with the
# subagent_start fields, it returns the window (`subagent_windows.SubagentWindow`)
# or None when none is free. The REPL screen sets it; None means no windows.
window_opener: ContextVar[Any] = ContextVar("js_subagent_window_opener", default=None)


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


def _launch_fields(idx: int, total: int, agent: str, cfg: Any, registry: Any,
                   why: dict[str, Any] | None = None, reasoning: str = "") -> dict[str, Any]:
    """What the subagent_start event says of a child about to run: its own
    model, the effort its requests send, its tools and its session, and
    ``why``: its depth and where its model and effort came from."""
    effort = _sent_effort(cfg, reasoning)
    session = Path(cfg.session_file)
    saved = session != Path(os.devnull)
    return {
        "agent": agent,
        "kind": _LAUNCH_KIND.get(),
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


def _place_note(total: int, parent: ToolContext, place: subagent_budget.Place, delegates: bool) -> str:
    """The note a subagent's system prompt opens with: who started it and
    how many with it, at what depth, and, when it can start subagents, how
    many it may."""
    parent_agent = f"`{parent.agent_id}`" if parent.agent_id else ""
    if parent.task_depth == 0:
        who = f"the main agent ({parent_agent})" if parent_agent else "the main agent"
    else:
        who = f"{parent_agent} at depth {parent.task_depth}" if parent_agent else f"the subagent at depth {parent.task_depth}"
    budget = ""
    if delegates:
        children_max = subagent_budget.children_cap(parent)
        left = subagent_budget.can_start(place, children_max)
        limits = []
        if children_max > 0:
            limits.append(f"your own cap is {children_max}, SUBAGENT_CHILDREN_MAX")
        tree_left = place.tree.left()
        if tree_left is not None:
            limits.append(f"your tree has {tree_left} of {place.tree.limit} starts left, "
                          "shared with every agent in it, SUBAGENT_TREE_MAX")
        budget = " " + snippets.render(
            "subagent-budget", LEFT="any number of" if left is None else ("no" if left == 0 else f"up to {left}"),
            LIMITS="; ".join(limits) or "no cap is set").strip()
    siblings = "" if total <= 1 else f" with {total - 1} other{'s' if total > 2 else ''} in one call"
    return snippets.render("subagent-place", PARENT=who, SIBLINGS=siblings, DEPTH=place.depth,
                           DEPTH_MAX=_depth_cap(parent), BUDGET=budget).strip()


def _task_text(item: Any) -> str:
    return str(item).strip()


def _child_context(parent: ToolContext, registry: Any, agent: str,
                   place: subagent_budget.Place | None = None) -> ToolContext:
    # A subagent gets its own kernel (kernel_session stays None) but the
    # parent's per-turn settings, kernel verbosity among them.
    child = ToolContext(cwd=parent.cwd, model=parent.model, **_turn_settings.inherit(parent))
    child.subagent_assembly = parent.subagent_assembly
    child.tool_registry = registry
    child.tool_ceiling = parent.tool_ceiling
    child.agent_id = agent
    child.task_depth = parent.task_depth + 1
    child.subagent_place = place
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
    return replace(
        parent_cfg,
        agent_id=agent,
        agent_dir=agent_dir,
        sessions_dir=sessions_dir,
        session_file=session_file,
        prompts_dir=paths.agent_dirs(agent, P.config_roots(parent_cfg)),
        mcp=resolve_mcp(parent_cfg.settings, agent),
    )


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
) -> str:
    from .. import agent_messages, persona as P, run_assembly
    from ..conversation import Conversation
    from ..runtime import Telemetry

    assembly = parent_context.subagent_assembly or SubagentAssembly()
    prompt = _task_text(item)
    if not prompt:
        return "ERROR task is empty"

    agent = agent_id
    task_session_id = global_session_id
    # Settle the agent and its model before reserving a session or changing
    # its latest pointer: an agent that does not load, or a model that does
    # not route, starts nothing and leaves no chat behind.
    prompts_dir = paths.agent_dirs(agent, P.config_roots(parent_cfg))
    try:
        prompt_spec = run_assembly.load_spec(replace(parent_cfg, agent_id=agent, prompts_dir=prompts_dir))
    except run_assembly.RunNotSettled as exc:
        return f"ERROR could not load agent {agent!r}: {exc}"
    chosen, model_from = choose_model(parent_cfg, prompt_spec, model)
    routed = parent_cfg
    if chosen and chosen != parent_cfg.model:
        try:
            routed = run_assembly.route(parent_cfg, chosen)
        except Exception as exc:  # noqa: BLE001 - a model that does not route is this subagent's error
            return f"ERROR could not run agent {agent!r} on {chosen!r} (model from {model_from}): {exc}"
    try:
        # The child's tools and persona follow its own model, not the parent's.
        prompt_spec = run_assembly.for_model(prompt_spec, replace(routed, agent_id=agent, prompts_dir=prompts_dir))
    except run_assembly.RunNotSettled as exc:
        return f"ERROR could not load agent {agent!r}: {exc}"

    cfg = _agent_cfg(routed, agent, task_session_id, write_latest=assembly.write_latest)
    # Effort, the first of: the main agent's task call `reasoning` (the turn
    # is told it below); EFFORT from env, a flag or /set (layers above the
    # agent layer); the child's agent.yaml `reasoning:`; the effort the
    # parent's turn runs with. The parent's effort is the child's agent-layer
    # EFFORT, which its agent.yaml replaces; `for_child` moves a resumed
    # parent's stamp out of the resume layer so it cannot beat agent.yaml.
    cfg = login_defaults.for_child(cfg)
    parent_effort = getattr(parent_cfg, "reasoning_effort", None)
    if parent_effort is not None:
        cfg = replace(cfg, layer_agent={**(getattr(cfg, "layer_agent", None) or {}), "EFFORT": parent_effort})
    cfg = login_defaults.for_turn(login_defaults.with_agent(cfg, prompt_spec, inherit=True))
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
    effort_from = _effort_from(cfg, prompt_spec, reasoning)
    depth = parent_context.task_depth + 1
    place = subagent_budget.PLACE.get() or subagent_budget.Place(
        subagent_budget.Tree(limit=subagent_budget.tree_cap(parent_context), started=1), depth=depth)
    with worker_session(Path(cfg.session_file)):
        prompt_spec = run_assembly.expand(prompt_spec, cfg)

        registry = full_registry.select(prompt_spec.tool_selectors, agent_id=agent,
                                        tool_aliases=prompt_spec.tool_aliases)
        if depth >= _depth_cap(parent_context):
            registry = _without_fan_out(registry)
        # Its system prompt opens with where it stands, so the agent's own
        # prompt stays the last word on its delivery and the task stays the
        # user message as given. Siblings of one call get the same note.
        note = _place_note(total, parent_context, place, _starts_subagents(registry))
        prompt_spec = replace(prompt_spec, system=f"{note}\n\n{prompt_spec.system}")
        system = prompt_spec.system
        sampling = login_defaults.sampling(cfg)

        child_context = _child_context(parent_context, registry, agent, place)
        child_context.config = cfg

        child_context.usage_chain = (session_key(Path(parent_cfg.session_file), parent_context),
                                     *parent_context.usage_chain)
        child_context.net_label = f"Subagent {idx}"
        # Why it runs as it does, on its chat's first record and its start event.
        why = {"depth": depth, "model_from": model_from, "effort_from": effort_from,
               "tree_started": place.tree.started, "tree_max": place.tree.limit}
        if Path(cfg.session_file) != Path(os.devnull):
            record_session_start(cfg.session_file, cwd=child_context.cwd, agent=agent, model=cfg.model,
                                 provider=cfg.provider_id, mode="subagent", parent=parent_cfg.session_file,
                                 subagent={**why, "parent_agent": parent_context.agent_id,
                                           "effort": _sent_effort(cfg, reasoning)})
        telemetry = Telemetry(debug_log=cfg.debug_log)
        chat = Conversation(cfg, system, registry=registry, context=child_context, telemetry=telemetry,
                            run_turn=assembly.turn)
        job_worker = task_jobs.claim_worker()
        if job_worker is not None:
            # What a poll of its handle shows, and where a sent message goes.
            job_worker.agent = agent
            job_worker.messages = chat.messages
            if Path(cfg.session_file) != Path(os.devnull):
                job_worker.session_file = Path(cfg.session_file)
        parent_hooks = parent_context.tool_call_hooks
        parent_approval = parent_context.tool_approval
        launch = _launch_fields(idx, total, agent, cfg, registry, why, reasoning)
        opener = window_opener.get()
        window = opener(launch) if opener is not None else None
        # The window it shows in: None with no windows, 0 when none was free.
        launch["window"] = None if opener is None else (window.number if window is not None else 0)
        output.emit(output.event("subagent_start", **launch))
        if window is not None:
            # Its window shows what it streams, as window 1 shows a REPL turn.
            telemetry = chat.telemetry = window.telemetry(cfg.debug_log)
            window.running(child_context)
            with window.writing():
                output.sink_of(telemetry).emit(output.event("subagent_start", **launch))
        started = time.monotonic()
        call_stats: list[dict] = []
        # Its answers to the turns before the one it ended on.
        answered: list[str] = []
        outcome = "error"
        error: str | None = None
        turn_kwargs = {
            "trace_override": None if window is not None else False,
            "suppress_output": False if window is not None else assembly.suppress_output,
            "sampling": sampling,
            "event_hooks": None if parent_hooks is None else RefusableOnly(parent_hooks),
            "approve": parent_approval,
        }
        steers = [steer for steer in (window.steer if window is not None else None,
                                      job_worker.take_inbox if job_worker is not None else None)
                  if steer is not None]
        if steers:
            turn_kwargs["steer"] = _joined_steer(steers)
        if reasoning:
            # Every request resolves the effort from the layers again; the
            # tool call's reasoning is told to the turn so it is what is sent.
            turn_kwargs["reasoning_effort_override"] = reasoning
        try:
            with window.writing() if window is not None else nullcontext():
                await agent_messages.initialize(cfg, prompt_spec, chat.messages, telemetry, tool_registry=registry,
                                                tool_context=child_context, checkpoint=chat.save, **turn_kwargs)
                await chat.turn({"role": "user", "content": prompt}, call_stats=call_stats, **turn_kwargs)
                # What was sent to it after its last tool call is its next
                # turn; the answer it had given stays in its result.
                while job_worker is not None and (sent := job_worker.take_inbox(last=True)) is not None:
                    answered.append(chat.answer().strip())
                    await chat.turn(sent, call_stats=call_stats, **turn_kwargs)
            outcome = "ok"
        except snippets.SnippetError:
            raise
        except Exception as exc:  # noqa: BLE001
            error = f"ERROR {type(exc).__name__}: {exc}"
        except BaseException:
            outcome = "cancelled"
            raise
        finally:
            end = output.event(
                "subagent_end", **launch, outcome=outcome, elapsed_s=time.monotonic() - started,
                prompt_tokens=sum(int(stat.get("prompt_tokens") or 0) for stat in call_stats),
                output_tokens=sum(int(stat.get("output_tokens") or 0) for stat in call_stats),
                calls=len(call_stats))
            output.emit(end)
            close_child_tools(child_context)
            if window is not None:
                with window.writing():
                    output.sink_of(telemetry).emit(end)

                async def resume(text: str) -> None:
                    """One turn typed in its window, on its own session."""
                    with worker_session(Path(cfg.session_file)), window.writing():
                        try:
                            await chat.turn({"role": "user", "content": text}, **turn_kwargs)
                        finally:
                            close_child_tools(child_context)

                # Called before the session lock is let go; a turn it starts
                # runs as its own job, after this one has returned.
                window.finished(resume)

    earlier = [answer for answer in answered if answer]
    if error is not None and not earlier:
        return error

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
    if error is not None:
        # A further turn that failed leads with its error, so the result reads
        # as one that failed and the cap keeps the error; the answers before
        # it follow.
        final = "\n\n".join([error, *earlier])
        return cap_text(final, cap, marker) if cap else final
    last = chat.answer().strip() or "(no final response)"
    before = "\n\n".join(earlier)
    if cap:
        # The answer to the last message is kept, up to the share; the answers
        # before it take the room it leaves.
        last = cap_text(last, cap, marker)
        room = cap - byte_size(last) - 2
        before = cap_text(before, room, marker) if before and room > 0 else ""
    return f"{before}\n\n{last}" if before else last


def _joined_steer(steers):
    """One steer from several: the lines each has, as one user message."""
    if len(steers) == 1:
        return steers[0]

    def steer() -> dict | None:
        taken = [message["content"] for message in (each() for each in steers) if message is not None]
        return {"role": "user", "content": "\n\n".join(taken)} if taken else None

    return steer


def close_child_tools(child_context: ToolContext) -> None:
    """Close an agent's terminal sessions and its private kernel: a subagent's
    when its turn ends, a swarm agent's when it ends."""
    close_terminal_sessions(child_context)
    if child_context.kernel_session is not None:
        child_context.kernel_session.shutdown()
        child_context.kernel_session = None


def _fan_out(indexed_items: list[tuple[int, Any]], coro_factory) -> list[str | None]:
    """Run each subagent turn concurrently, results returned in task order. Two
    ramps, chosen by whether a REPL supervisor is live:

    - Supervisor present: schedule each turn as a cancelable "subagent" job on
      the REPL's shared loop via `run_coroutine_threadsafe` (we're on a
      tool-dispatch executor thread here), then block on each result — the
      parent turn can't proceed without them anyway. This is what makes the
      subagents visible/cancelable instead of detached on a private loop.
    - No supervisor (`js -p`, bench, tests): spin one throwaway loop and gather
      the turns here.
    """
    results: list[str | None] = [None] * len(indexed_items)
    sup = supervisor.get_current()
    if sup is not None:
        futures = {
            sup.spawn_from_thread(coro_factory(idx, item), kind="subagent", label=f"task#{idx}"): idx
            for idx, item in indexed_items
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
        return await asyncio.gather(
            *(coro_factory(idx, item) for idx, item in indexed_items),
            return_exceptions=True,
        )

    for (idx, _item), res in zip(indexed_items, owning_loop.run_owning_loop(_gather())):
        if isinstance(res, snippets.SnippetError):
            raise res
        results[idx - 1] = (
            f"ERROR {type(res).__name__}: {res}"
            if isinstance(res, (Exception, asyncio.CancelledError))
            else res
        )
    return results


async def _fan_out_async(indexed_items: list[tuple[int, Any]], coro_factory) -> list[str | None]:
    """On-loop sibling of `_fan_out` for the REPL. The CALLER is
    already a coroutine on the shared loop (the parent turn), so each child turn
    is scheduled as a cancelable "subagent" job on THAT loop and awaited with
    `asyncio.gather` — holding NO dispatch-pool thread while the children run.

    This is the invariant that keeps a deeply nested fan-out from deadlocking the
    bounded js-dispatch executor: a blocked parent no longer parks a worker
    thread that its own descendants need for their leaf tool dispatch. Falls back
    to a plain on-loop gather when no supervisor is live (kept for symmetry)."""
    results: list[str | None] = [None] * len(indexed_items)
    sup = supervisor.get_current()
    if sup is not None:
        jobs = [
            (idx, sup.spawn(coro_factory(idx, item), kind="subagent", label=f"task#{idx}"))
            for idx, item in indexed_items
        ]
        gathered = await asyncio.gather(
            *(job.task for _idx, job in jobs), return_exceptions=True
        )
        for (idx, _job), res in zip(jobs, gathered):
            if isinstance(res, snippets.SnippetError):
                raise res
            results[idx - 1] = (
                f"ERROR {type(res).__name__}: {res}"
                if isinstance(res, BaseException)
                else res
            )
        return results

    gathered = await asyncio.gather(
        *(coro_factory(idx, item) for idx, item in indexed_items),
        return_exceptions=True,
    )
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


def _prepare_fan_out(
    tasks: list[Any],
    agent_id: str,
    session_id: str | None,
    model: str,
    context: ToolContext,
    reasoning: str = "",
    kind: str = "task",
) -> tuple[str, None] | tuple[None, tuple[list[tuple[int, Any]], Any]]:
    """Validate a task/named-agent call and build (indexed_items, coro_factory).

    Returns ``(error_message, None)`` on a validation, depth or budget
    failure, else ``(None, (indexed_items, coro_factory))``. Shared verbatim
    by the sync ``task`` (``-p``/bench) and async ``task_async`` (REPL) paths
    so the two rails can never drift. ``agent_id`` empty is SUBAGENT_AGENT.
    The call's starts are reserved in the caller's tree (`subagent_budget`)
    once it is valid. Each coroutine takes a slot of the process-wide gate,
    so subagents at every depth and from every call together never run more
    than SUBAGENT_WORKERS_MAX at once; a subagent waiting on its own
    subagents lends them its slot. ``coro_factory.places`` holds each new
    subagent's `subagent_budget.Place` by index."""
    agent_id = agent_id or default_agent(context)
    if not agent_id:
        return "ERROR: task requires agent_id (SUBAGENT_AGENT is empty)", None
    if (model or reasoning) and not offers_model(context):
        return _model_refusal(context), None
    if not isinstance(tasks, list):
        return "ERROR: task tasks must be a list of strings", None
    if any(not isinstance(item, str) for item in tasks):
        return "ERROR: task tasks must be strings", None
    normalized_items = [item.strip() for item in tasks if item.strip()]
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

    from .registry import build_default_registry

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
    # The registry the new subagents select from. Their task and agent tools
    # offer no model or reasoning: only the main agent's do (`offers_model`).
    full_registry = registry_factory(getattr(parent_cfg, "prompt_roots", None), flags=())
    total = len(normalized_items)
    limit = _subagent_worker_cap(context)
    tree, parent_place, refused = subagent_budget.reserve(context, total)
    if refused is not None:
        return refused, None
    places = {idx: subagent_budget.Place(tree, depth=context.task_depth + 1, parent=parent_place)
              for idx in range(1, total + 1)}

    def _coro(idx: int, item: Any):
        async def _gated() -> str:
            _LAUNCH_KIND.set(kind)
            subagent_budget.PLACE.set(places[idx])
            await subagent_gate.GATE.acquire(limit)
            slot = subagent_gate.Slot(limit)
            subagent_gate.SLOT.set(slot)
            try:
                return await worker(
                    idx, total, item, context, parent_cfg, full_registry, agent_id, session_id, model,
                    **({"reasoning": reasoning} if reasoning else {}),
                )
            finally:
                slot.active = False
                if slot.held:
                    slot.held = False
                    subagent_gate.GATE.release()

        return _gated()

    _coro.places = places  # type: ignore[attr-defined]
    indexed_items = [(idx, item) for idx, item in enumerate(normalized_items, 1)]
    return None, (indexed_items, _coro)


def default_agent(context: ToolContext) -> str:
    """SUBAGENT_AGENT as ``context`` has it: the agent a task call runs when it
    names none."""
    raw = getattr(context, "subagent_agent", None)
    if not isinstance(raw, str):
        raw = _settings.default_value("SUBAGENT_AGENT")
    return str(raw or "").strip()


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
                           places: dict[int, subagent_budget.Place] | None = None) -> str:
    """One task returns the worker's text verbatim, so an agent whose contract is
    "reply with exactly X" round-trips. A fan-out is numbered in task order under
    one header, with a line naming the workers that started subagents of
    their own (``places``)."""
    filled = [result if result is not None else "ERROR worker did not return" for result in results]
    if len(filled) == 1:
        return filled[0]
    numbered = [f"{idx}. {text}" for idx, text in enumerate(filled, 1)]
    header = f"TASK_RESULTS agent={agent_id}"
    if session_id:
        header += f" session_id={session_id}"
    below = task_jobs.fan_out_line({f"worker {idx}": place.below for idx, place in (places or {}).items()},
                                   next(iter(places.values())).tree if places else None)
    return "\n\n".join([header, *([below] if below else []), *numbered])


def _flag(raw: Any) -> bool:
    if isinstance(raw, str):
        return raw.strip().lower() in {"1", "true", "yes", "on"}
    return bool(raw)


def _job_action(action: Any) -> str:
    return (text_or_default(action, "run") or "run").strip().lower()


ACTIONS = ("run", "list", "poll", "wait", "kill", "send")


def _find_job(action: str, handle: Any, context: ToolContext) -> tuple[str | None, task_jobs.TaskJob | None]:
    job = task_jobs.find(str(text_or_default(handle) or "").partition(".")[0] or None, context.task_owner)
    if job is None:
        return f"ERROR: no task{' ' + str(handle) if handle else ''} to {action}", None
    return None, job


def _wait_limit(timeout: Any) -> float | None:
    """Seconds a wait blocks; None (no timeout given) waits for the end."""
    if timeout is None:
        return None
    return float(int_or_default(timeout, 0, minimum=0))


def _pollable(context: ToolContext) -> bool:
    registry = context.tool_registry
    return registry is None or registry.resolve("task") is not None


def _start_background(indexed_items, coro_factory, agent_id: str, session_id: str | None,
                      context: ToolContext, *, on_loop: bool) -> str:
    job = task_jobs.start(
        indexed_items, coro_factory,
        lambda results: _assemble_task_results(results, agent_id, session_id),
        agent_id=agent_id,
        places=getattr(coro_factory, "places", None),
        depth=context.task_depth,
        owner=context.task_owner,
        results_dir=context.tool_results_dir,
        # A subagent can write anything, so the parent's memoized fs_search
        # results are stale once it is done.
        on_done=context.invalidate_search_cache,
        on_loop=on_loop,
    )
    return task_jobs.started_text(job, pollable=_pollable(context),
                                  comes_back=_when_idle(context) if _results_come_back(context) else None,
                                  left=_left(context))


def _left(context: ToolContext) -> int | None:
    """How many more subagents a subagent's context may start; None for the
    main agent, or when nothing caps it."""
    place = context.subagent_place
    if context.task_depth == 0 or place is None:
        return None
    return subagent_budget.can_start(place, subagent_budget.children_cap(context))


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
    """A message for a finished subagent: a new turn on its session."""

    agent_id: str
    session_id: str
    message: str


def _handle_action(action: str, handle: Any, message: Any, context: ToolContext):
    """What list, poll, kill (of one subagent) and send answer without
    waiting: the reply text, a `_Resume` to start, or a job for the caller to
    wait on, kill or report (``(job, was_running)``)."""
    if action not in ACTIONS:
        return f"ERROR: unknown action {action!r}; expected one of {', '.join(ACTIONS)}"
    if action == "list":
        return task_jobs.list_text(context.task_owner)
    if action == "wait" and _results_come_back(context):
        return ("ERROR: wait is for subagents. Your tasks' results come to you on their own: "
                f"a finished task's result reaches you at your next tool call, or {_when_idle(context)}. "
                "If you have nothing else to do, end your turn; the operator can talk to you meanwhile.")
    error, job = _find_job(action, handle, context)
    if job is None:
        return error
    wanted = str(text_or_default(handle) or "").strip()
    _job, worker = task_jobs.find_worker(wanted or job.id, context.task_owner)
    if action == "send":
        text = str(text_or_default(message) or "").strip()
        if not text:
            return 'ERROR: send needs a message'
        if worker is None:
            handles = ", ".join(w.handle for w in job.workers)
            return f"ERROR: task {job.id} has several subagents; send to one of {handles}"
        if worker.running():
            if worker.send(text):
                return (f"sent to {worker.handle}; it reads it at its next tool call, "
                        "or as its next turn when it makes none")
            return f"ERROR: {worker.handle} is ending; send again once it has"
        if worker.session_file is None:
            return f"ERROR: {worker.handle} has no saved session to continue"
        return _Resume(worker.agent, str(worker.session_file), text)
    if "." in wanted:
        if worker is None:
            return f"ERROR: task {job.id} has no subagent {wanted}"
        if action == "poll":
            return worker.report()
        if action == "kill":
            if not worker.stop():
                return f"{worker.handle} is not running ({worker.state})"
            return f"stopping {worker.handle}; the rest of task {job.id} carries on"
    return job, job.running()


def _resumed(resume: _Resume, model: str, reasoning: str, context: ToolContext, *, on_loop: bool) -> str:
    error, prepared = _prepare_fan_out([resume.message], resume.agent_id, resume.session_id, model, context,
                                       reasoning, "background")
    if prepared is None:
        return error  # type: ignore[return-value]
    indexed_items, coro_factory = prepared
    return _start_background(indexed_items, coro_factory, resume.agent_id, None, context, on_loop=on_loop)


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
) -> str:
    return _run_task(tasks, agent_id, session_id, model, background, action, handle, timeout, context,
                     reasoning, launch="task", message=message)


def _run_task(tasks, agent_id, session_id, model, background, action, handle, timeout, context, reasoning,
              *, launch: str, message: str = "") -> str:
    """`task`, launched as ``launch`` ("task" or "agent")."""
    assert context is not None
    action = _job_action(action)
    model = str(model or "").strip()
    reasoning = str(reasoning or "").strip().lower()
    if action != "run":
        answer = _handle_action(action, handle, message, context)
        if isinstance(answer, str):
            return answer
        if isinstance(answer, _Resume):
            return _resumed(answer, model, reasoning, context, on_loop=False)
        job, was_running = answer
        if action == "kill":
            job.kill()
            task_jobs.wait(job, task_jobs.KILL_GRACE_S)
        elif action == "wait":
            task_jobs.wait(job, _wait_limit(timeout))
        return task_jobs.report(job, action, was_running=was_running)
    agent_id = str(agent_id or "").strip() or default_agent(context)
    in_background = _in_background(background, context)
    kind = "background" if in_background else launch
    error, prepared = _prepare_fan_out(tasks, agent_id, session_id, model, context, reasoning, kind)
    if prepared is None:
        return error  # type: ignore[return-value]
    indexed_items, coro_factory = prepared
    if in_background:
        return _start_background(indexed_items, coro_factory, agent_id, session_id, context, on_loop=False)
    results = _fan_out(indexed_items, coro_factory)
    # A subagent runs with its own ToolContext and can write anything under any
    # root, so the parent's memoized fs_search results are no longer trustworthy.
    context.invalidate_search_cache()
    return _assemble_task_results(results, agent_id, session_id, getattr(coro_factory, "places", None))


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
    launch: str = "task",
    message: str = "",
) -> str:
    """Async twin of :func:`task`: awaits child turns
    on the caller's loop via :func:`_fan_out_async` instead of blocking a
    dispatch thread. The runtime routes fan-out calls here
    (see ``turn_dispatch.dispatch_batch``). ``launch`` is "agent" for a
    named-agent tool's call."""
    assert context is not None
    action = _job_action(action)
    model = str(model or "").strip()
    reasoning = str(reasoning or "").strip().lower()
    if action != "run":
        answer = _handle_action(action, handle, message, context)
        if isinstance(answer, str):
            return answer
        if isinstance(answer, _Resume):
            return _resumed(answer, model, reasoning, context, on_loop=True)
        job, was_running = answer
        if action == "kill":
            job.kill()
            await task_jobs.wait_async(job, task_jobs.KILL_GRACE_S)
        elif action == "wait":
            limit = _wait_limit(timeout)
            # A wait to the end lends this subagent's slot to the job; a timed
            # wait keeps it, so it returns when its time is up.
            async with subagent_gate.lend_slot() if limit is None else nullcontext():
                await task_jobs.wait_async(job, limit)
        return task_jobs.report(job, action, was_running=was_running)
    agent_id = str(agent_id or "").strip() or default_agent(context)
    in_background = _in_background(background, context)
    kind = "background" if in_background else launch
    error, prepared = _prepare_fan_out(tasks, agent_id, session_id, model, context, reasoning, kind)
    if prepared is None:
        return error  # type: ignore[return-value]
    indexed_items, coro_factory = prepared
    if in_background:
        return _start_background(indexed_items, coro_factory, agent_id, session_id, context, on_loop=True)
    async with subagent_gate.lend_slot():
        results = await _fan_out_async(indexed_items, coro_factory)
    context.invalidate_search_cache()
    return _assemble_task_results(results, agent_id, session_id, getattr(coro_factory, "places", None))


def is_fan_out_handler(handler: Any) -> bool:
    """True for a tool handler that spawns child turns and blocks on them (the
    `task` tool and every named-agent tool). The runtime routes these on-loop
    under a supervisor to avoid the dispatch-pool inversion."""
    return bool(getattr(handler, "_js_fan_out", False))


async def dispatch_fan_out_async(tool: Tool, args: dict[str, Any], context: ToolContext) -> str:
    """Await one fan-out tool call on the current loop. Bridges the runtime's
    on-loop dispatch to :func:`task_async`, resolving the worker ``agent_id`` from
    a named-agent tag when present, else from the call args."""
    handler = tool.handler
    agent_id = getattr(handler, "_js_agent_id", None)
    launch = "task" if agent_id is None else "agent"
    if agent_id is None:
        agent_id = str(args.get("agent_id", "")).strip()
    return await task_async(
        tasks=args.get("tasks"),
        agent_id=agent_id,
        session_id=args.get("session_id"),
        model=args.get("model", ""),
        background=args.get("background"),
        action=args.get("action", "run"),
        handle=args.get("handle"),
        timeout=args.get("timeout"),
        context=context,
        reasoning=args.get("reasoning", ""),
        launch=launch,
        message=args.get("message", ""),
    )


def named_agent_tool(agent_id: str, description: str | None = None,
                     flags: tuple[str, ...] = ("model_override",)) -> Tool:
    def run_named_agent(tasks: list[Any], model: str = "", reasoning: str = "",
                        background: bool | None = None, context: ToolContext | None = None) -> str:
        return _run_task(tasks, agent_id, None, model, background, "run", None, None, context, reasoning,
                         launch="agent")

    # Tag so the runtime recognizes this as fan-out and awaits it on-loop under a
    # supervisor (like the `task` tool); `_js_agent_id` carries the fixed worker.
    run_named_agent._js_fan_out = True  # type: ignore[attr-defined]
    run_named_agent._js_agent_id = agent_id  # type: ignore[attr-defined]

    text = description or (
        snippets.substitute(load_description("named_agent", flags=flags), {"AGENT_ID": agent_id})
    )
    params: dict[str, Any] = {
        "tasks": {"type": "array", "items": {"type": "string"}, "description": load_parameter_description('named_agent', 'tasks')}}
    if "model_override" in flags:
        params["model"] = {"type": "string", "description": load_parameter_description('named_agent', 'model')}
        params["reasoning"] = {"type": "string", "description": load_parameter_description('named_agent', 'reasoning')}
    params["background"] = {"type": "boolean", "description": load_parameter_description('named_agent', 'background')}
    return Tool(agent_id, text, run_named_agent, params, required=("tasks",))


def _task_params(flags: tuple[str, ...]) -> dict:
    params = {
        "tasks": {"type": "array", "items": {"type": "string"}, "description": load_parameter_description('task', 'tasks')},
        "agent_id": {"type": "string", "description": load_parameter_description('task', 'agent_id')},
        "session_id": {"type": "string", "description": load_parameter_description('task', 'session_id')},
        "background": {"type": "boolean", "description": load_parameter_description('task', 'background')},
        "action": {"type": "string", "enum": list(ACTIONS), "default": "run", "description": load_parameter_description('task', 'action')},
        "handle": {"type": "string", "description": load_parameter_description('task', 'handle')},
        "message": {"type": "string", "description": load_parameter_description('task', 'message')},
        "timeout": {"type": "integer", "description": load_parameter_description('task', 'timeout')},
    }
    if "model_override" in flags:
        params["model"] = {"type": "string", "description": load_parameter_description('task', 'model')}
        params["reasoning"] = {"type": "string", "description": load_parameter_description('task', 'reasoning')}
    return params


def _agent_list(agents: tuple[tuple[str, str], ...]) -> str:
    """The task description's list of the agents for delegated work."""
    if not agents:
        return "No agent has a description; leave `agent_id` unset."
    return "\n".join(f"- `{agent_id}`: {text}" for agent_id, text in agents)


def tools(flags: tuple[str, ...] = ("model_override",),
          agents: tuple[tuple[str, str], ...] = ()) -> tuple[Tool, ...]:
    """The task tool. ``agents`` is (agent id, description) of each agent
    whose agent.yaml describes it (`registry.agent_catalog`), listed in its
    description as the agents for delegated work."""
    text = snippets.substitute(load_description("task", flags=flags), {"AGENT_LIST": _agent_list(agents)})
    return (
        Tool(
            "task",
            text,
            task,
            _task_params(flags),
            presentation=Presentation(key=("agent_id",)),
        ),
    )
