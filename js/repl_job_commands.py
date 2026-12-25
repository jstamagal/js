"""The REPL's job commands: /jobs and /cancel over the supervisor's jobs, the
programs in the main agent's terminals and the prompts queued behind the turn,
and /agents over the main agent's subagent tree."""

from __future__ import annotations

import asyncio

from . import agents_view, board, messages as msgs, runtime, supervisor
from .agents_view import AgentsView
from .config import Config
from .repl_state import Outcome, ReplState
from .toolkit import ToolContext, subagents, task_jobs, task_tree, terminal


def _cmd_jobs(arg: str, state: ReplState, cfg: Config) -> str | None:
    sup = supervisor.get_current()
    if sup is None:
        msgs.say(msgs.REPL_ONLY, command="/jobs")
        return None
    jobs = sup.jobs()
    tasks = task_jobs.jobs(runtime.T.STOCK_CONTEXT.task_owner)
    terminals = {name: session for name, session in list(runtime.T.STOCK_CONTEXT.terminal_sessions.items())
                 if session.running()}
    if not jobs and not tasks and not terminals:
        msgs.say(msgs.NO_JOBS)
    for j in jobs:
        msgs.say(msgs.JOB_ROW, id=j.id, kind=j.kind, label=f"  {j.label}" if j.label else "")
    for name, session in sorted(terminals.items()):
        msgs.say(msgs.JOB_ROW, id=name, kind="ptyd", label=f"  {session.command}")
    if tasks:
        msgs.say(msgs.JOBS_TASKS, summary=task_tree.header(tasks))
    return None


def _cmd_cancel(arg: str, state: ReplState, cfg: Config) -> Outcome:
    sup = supervisor.get_current()
    if sup is None:
        msgs.say(msgs.REPL_ONLY, command="/cancel")
        return None
    if arg == "queued":
        # The running turn goes on.
        dropped = state.turns.drop() if state.turns is not None else []
        if dropped:
            msgs.say(msgs.DROPPED_QUEUED, prompts=msgs.plural(len(dropped), "queued prompt"))
        else:
            msgs.say(msgs.NO_QUEUED_PROMPTS)
        return None
    if arg:
        if task_jobs.find_worker(arg, runtime.T.STOCK_CONTEXT.task_owner)[0] is not None:
            return _cmd_agents(f"stop {arg}", state, cfg)
        targets = [j for j in sup.jobs() if str(j.id) == arg]
        if not targets and arg in runtime.T.STOCK_CONTEXT.terminal_sessions:
            return _stop_terminal(arg)
        if not arg.isdigit():
            return msgs.USAGE.said(usage="/cancel [id | queued]. Bare cancels the active turn.")
    elif state.turns is not None and state.turns.interrupt():
        return None
    else:
        targets = sup.jobs("turn")
    if not targets:
        if arg:
            msgs.say(msgs.NO_JOB_TO_CANCEL, id=arg)
        else:
            msgs.say(msgs.NO_TURN_TO_CANCEL)
        return None
    for j in targets:
        sup.cancel(j.id)
    ids = ", ".join(f"[{j.id}] {j.kind}" for j in targets)
    msgs.say(msgs.CANCELLING, jobs=ids)
    return None


async def _stop_terminal(session: str) -> None:
    said = await asyncio.to_thread(terminal.ptyd, "stop", session=session, context=runtime.T.STOCK_CONTEXT)
    msgs.say(msgs.AGENTS_TREE, tree=said)


def _main_context(state: ReplState) -> ToolContext:
    """The context the operator acts on the tree through: the main agent's,
    on its live settings, so a task it starts is the main agent's too."""
    if state.windows is not None:
        return state.windows.parent_context()
    return runtime.T.STOCK_CONTEXT


def _why_no_window(state: ReplState, target, handle: str) -> str:
    """Why `/agents open` showed nothing: the same words o says in the pane."""
    if not isinstance(target, task_jobs.Worker):
        return msgs.AGENTS_NO_WINDOWS.words(handle=handle)
    if state.windows is not None and state.windows.window_of(target)[0] == agents_view.WINDOW_CLOSED:
        return msgs.AGENTS_WINDOW_SHUT.words(handle=target.handle)
    return agents_view.no_window(target, windows=state.windows is not None)


# What each /agents op does through the `task` tool's own action.
_TOOL_OPS = {"stop": "kill", "kill": "kill", "pause": "pause", "resume": "resume"}


def _cmd_agents(arg: str, state: ReplState, cfg: Config) -> Outcome:
    words = arg.split(maxsplit=2)
    op = words[0].lower() if words else ""
    view = state.agents_view
    if not op:
        if view is None or getattr(view, "focus_pane", None) is None:
            op = "list"
        else:
            view.focus_pane()
            return None
    context = _main_context(state)
    if op == "list":
        jobs = task_jobs.jobs(context.task_owner)
        msgs.say(msgs.AGENTS_TREE, tree=task_tree.listing(jobs) if jobs else msgs.AGENTS_EMPTY.words())
        return None
    if op == "restart":
        # Interrupted subagents run again; all of them without a handle.
        handle = words[1] if len(words) > 1 else subagents.INTERRUPTED
        call = dict(action="resume", handle=handle)
    elif op == "new":
        if len(words) < 3:
            return msgs.USAGE.said(usage=msgs.AGENTS_USAGE.words())
        call = dict(tasks=[words[2]], agent_id=words[1], background=True, sender=board.OWNER)
    elif op in _TOOL_OPS or op in ("send", "open"):
        if len(words) < 2 or (op == "send" and len(words) < 3):
            return msgs.USAGE.said(usage=msgs.AGENTS_USAGE.words())
        handle = words[1]
        job, worker = task_jobs.find_worker(handle, context.task_owner)
        target = worker if "." in handle else worker or job
        if target is None:
            msgs.say(msgs.AGENTS_NO_SUCH, handle=handle)
            return None
        if op == "open":
            if state.windows is None or not state.windows.show_worker(target):
                msgs.say(msgs.AGENTS_TREE, tree=_why_no_window(state, target, handle))
            return None
        if op == "send":
            call = dict(action="send", handle=handle, message=words[2], sender=board.OWNER)
        else:
            call = dict(action=_TOOL_OPS[op], handle=handle)
    else:
        return msgs.USAGE.said(usage=msgs.AGENTS_USAGE.words())
    return _task_tool(call, context, view)


async def _task_tool(call: dict, context: ToolContext, view: AgentsView | None) -> None:
    """Run the `task` tool as the operator and say what it answered, in the
    agents pane too."""
    said = await subagents.task_async(context=context, **call)
    msgs.say(msgs.AGENTS_TREE, tree=said)
    if view is not None:
        view.say(said.splitlines()[0] if said else "")
