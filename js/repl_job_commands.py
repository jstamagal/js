"""The REPL's job commands: /jobs, /cancel and /flush over the supervisor's
jobs, and /agents over the main agent's subagent tree."""

from __future__ import annotations

import asyncio
from collections.abc import Callable

from . import agents_view, board, messages as msgs, runtime, supervisor
from .config import Config
from .repl_state import Command, ReplState
from .toolkit import ToolContext, subagents, task_jobs, task_tree


def _cmd_jobs(arg: str, state: ReplState, cfg: Config) -> str | None:
    sup = supervisor.get_current()
    if sup is None:
        msgs.say(msgs.REPL_ONLY, command="/jobs")
        return None
    jobs = sup.jobs()
    tasks = task_jobs.jobs(runtime.T.STOCK_CONTEXT.task_owner)
    if not jobs and not tasks:
        msgs.say(msgs.NO_JOBS)
    for j in jobs:
        msgs.say(msgs.JOB_ROW, id=j.id, kind=j.kind, label=f"  {j.label}" if j.label else "")
    if tasks:
        msgs.say(msgs.JOBS_TASKS, summary=task_tree.header(tasks))
    return None


def _cmd_cancel(arg: str, state: ReplState, cfg: Config) -> str | None:
    sup = supervisor.get_current()
    if sup is None:
        msgs.say(msgs.REPL_ONLY, command="/cancel")
        return None
    if arg == "queued":
        # The REPL's input line drops its queue before a line reaches the
        # table (`ReplAssembly.flush_lines`); here nothing queues.
        msgs.say(msgs.NO_QUEUED_PROMPTS)
        return None
    if arg:
        if not arg.isdigit():
            return msgs.USAGE.said(usage="/cancel [id | queued]. Bare cancels the active turn.")
        targets = [j for j in sup.jobs() if j.id == int(arg)]
    else:
        targets = sup.jobs("turn")
    if not targets:
        if arg:
            msgs.say(msgs.NO_JOB_TO_CANCEL, id=arg)
        else:
            msgs.say(msgs.NO_TURN_TO_CANCEL)
        return None
    # Task.cancel() is not thread-safe; hop to the loop thread to fire it.
    for j in targets:
        sup.loop.call_soon_threadsafe(sup.cancel, j.id)
    ids = ", ".join(f"[{j.id}] {j.kind}" for j in targets)
    msgs.say(msgs.CANCELLING, jobs=ids)
    return None


def _on_loop(call: Callable[[], object]) -> object:
    """``call``'s result, run on the REPL's loop from a command's executor thread."""
    sup = supervisor.get_current()
    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        running = None
    if sup is None or running is sup.loop:
        return call()

    async def run():
        return call()

    return asyncio.run_coroutine_threadsafe(run(), sup.loop).result()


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
    if state.windows is not None and _on_loop(lambda: state.windows.window_of(target))[0] == agents_view.WINDOW_CLOSED:
        return msgs.AGENTS_WINDOW_SHUT.words(handle=handle)
    return agents_view.no_window(target, windows=state.windows is not None)


# What each /agents op does through the `task` tool's own action.
_TOOL_OPS = {"stop": "kill", "kill": "kill", "pause": "pause", "resume": "resume"}


def _cmd_agents(arg: str, state: ReplState, cfg: Config) -> str | None:
    words = arg.split(maxsplit=2)
    op = words[0].lower() if words else ""
    view = state.agents_view
    if not op:
        if view is None or getattr(view, "focus_pane", None) is None:
            op = "list"
        else:
            _on_loop(view.focus_pane)
            return None
    context = _main_context(state)
    if op == "list":
        jobs = task_jobs.jobs(context.task_owner)
        msgs.say(msgs.AGENTS_TREE, tree=task_tree.listing(jobs) if jobs else msgs.AGENTS_EMPTY.words())
        return None
    if op == "restart":
        # Interrupted subagents run again; all of them without a handle.
        handle = words[1] if len(words) > 1 else subagents.INTERRUPTED
        said = subagents.task(action="resume", handle=handle, context=context)
    elif op == "new":
        if len(words) < 3:
            return msgs.USAGE.said(usage=msgs.AGENTS_USAGE.words())
        said = subagents.task(tasks=[words[2]], agent_id=words[1], background=True, context=context)
    elif op in _TOOL_OPS or op in ("send", "open"):
        if len(words) < 2 or (op == "send" and len(words) < 3):
            return msgs.USAGE.said(usage=msgs.AGENTS_USAGE.words())
        handle = words[1]
        target = agents_view.find(handle, task_jobs.jobs(context.task_owner))
        if target is None:
            msgs.say(msgs.AGENTS_NO_SUCH, handle=handle)
            return None
        if op == "open":
            if state.windows is None or not _on_loop(lambda: state.windows.show_worker(target)):
                msgs.say(msgs.AGENTS_TREE, tree=_why_no_window(state, target, handle))
            return None
        if op == "send":
            said = subagents.task(action="send", handle=handle, message=words[2], context=context,
                                  sender=board.OWNER)
        else:
            said = subagents.task(action=_TOOL_OPS[op], handle=handle, context=context)
    else:
        return msgs.USAGE.said(usage=msgs.AGENTS_USAGE.words())
    msgs.say(msgs.AGENTS_TREE, tree=said)
    if view is not None:
        view.say(said.splitlines()[0] if said else "")
    return None


COMMANDS: dict[str, Command] = {
    "jobs": Command(_cmd_jobs, "jobs", msgs.CMD_JOBS),
    "agents": Command(_cmd_agents, "agents [op [handle [text]]]", msgs.CMD_AGENTS),
    "cancel": Command(_cmd_cancel, "cancel [id | queued]", msgs.CMD_CANCEL),
    # The async REPL drains its loop-owned queue before a line reaches the
    # table; this entry runs everywhere else, where nothing queues.
    "flush": Command(lambda arg, state, cfg: msgs.say(msgs.NO_QUEUED_PROMPTS),
                     "flush", msgs.CMD_FLUSH, stands_alone=True),
}
