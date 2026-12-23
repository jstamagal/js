"""The bus as tools a model calls: a swarm agent's send, who, claim and
release, subscribe, wake_me, retire, recruit and the work board's tasks; a
subagent's post and ask, to the agent that started it (`js.board`)."""

from __future__ import annotations

import functools
import time
from collections.abc import Callable
from dataclasses import replace
from typing import Any

from .. import board as agent_board, messages as msgs
from ..setting_values import parse_bool
from ..swarm import BROADCAST, CLAIM_TTL_S, board_text, clock, expiry, render, roster_text, standing
from . import policy, subagent_gate
from .core import Tool, view
from .descriptions import load_description, load_parameter_description
from .presentation import BookkeepingText, Presentation, said_row

_OFF_BUS = 'ERROR: this agent is not on a swarm bus (run it with python -m js.swarm run SPEC.json)'


def _send(to: str = "", text: str = "", kind: str = "say", context: Any = None) -> str:
    agent = context.seat
    to = str(to or "").strip()
    text = str(text or "")
    if not to:
        return 'ERROR: to is required: an agent name, or * for everyone else'
    if not text.strip():
        return 'ERROR: text is empty'
    try:
        msg = agent.send(to, text, str(kind or "say"))
    except ValueError as exc:
        return f'ERROR: {exc}'
    view(message=msg.as_dict())
    return f'sent #{msg.seq} to {"everyone" if to == BROADCAST else to}'


def _who(context: Any = None) -> str:
    agent = context.seat
    members = standing(agent.room, agent.name)
    view(members=members)
    return BookkeepingText(roster_text(members), row=("", msgs.plural(len(members), "agent")))


def _claim(key: str = "", ttl: Any = None, context: Any = None) -> str:
    agent = context.seat
    key = str(key or "").strip()
    if not key:
        return 'ERROR: key is empty: name the file, area or task you are taking'
    try:
        seconds = CLAIM_TTL_S if ttl in (None, "") else float(ttl)
        yours, holder, expires = agent.room.claim(key, agent.name, seconds)
    except (TypeError, ValueError, OverflowError):
        return f'ERROR: ttl must be finite seconds with a representable expiry, not {ttl!r}'
    view(key=key, claimed=yours, holder=holder, expires=expires)
    if yours:
        return f'{key} is yours until {clock(expires)}; claim it again to keep it longer'
    if expires is None:
        return f'{key} is held by {holder} until they finish or release it'
    return f'{key} is held by {holder} until {clock(expires)}'


def _release(key: str = "", context: Any = None) -> str:
    agent = context.seat
    key = str(key or "").strip()
    released = agent.room.release(key, agent.name)
    view(key=key, released=released)
    return f'released {key}' if released else f'you do not hold {key}'


def _subscribe(kind: str = "", off: Any = False, context: Any = None) -> str:
    agent = context.seat
    try:
        kinds = agent.room.subscribe(agent.name, str(kind or ""), on=not parse_bool(str(off)))
    except ValueError as exc:
        return f'ERROR: {exc}'
    view(subscriptions=sorted(kinds))
    return 'subscribed to: ' + (', '.join(sorted(kinds)) if kinds else 'nothing')


def _wake_me(seconds: Any = None, context: Any = None) -> str:
    agent = context.seat
    try:
        s = float(seconds)
        expiry(s, time.monotonic())
    except (TypeError, ValueError, OverflowError):
        return f'ERROR: seconds must be finite with a representable deadline, not {seconds!r}'
    left = None if agent.alarm is None else agent.alarm - time.monotonic()
    if s > 0 and left is not None and left > 0:
        return (f'an alarm is already set, {left:.0f} s from now, and it stays set when a message wakes you; nothing changed. Stop calling tools to sleep. Messages wake you by themselves.')
    agent.wake_me(s)
    view(seconds=s, alarm=agent.alarm)
    if s <= 0:
        return 'alarm cleared'
    return f'you will be woken in {s:g} s if nothing lands first; stop calling tools to sleep'


def _retire(handoff: str = "", context: Any = None) -> str:
    agent = context.seat
    handoff = str(handoff or "")
    if not handoff.strip():
        return 'ERROR: handoff is empty: say what you did, what is left, and where things are'
    msg = agent.retire(handoff)
    view(retired=True, handoff=handoff, seq=msg.seq)
    return f'retired; your handoff is #{msg.seq}. This turn is your last: finish and stop calling tools'


def _recruit(name: str = "", opener: str = "", context: Any = None) -> str:
    agent = context.seat
    name, opener = str(name or "").strip(), str(opener or "")
    if not opener.strip():
        return 'ERROR: opener is empty: the new agent needs to be told who it is and what to do'
    try:
        agent.recruiter(name, opener)
    except (ValueError, OSError) as exc:
        return f'ERROR: {exc}'
    view(recruited=name, opener=opener)
    return f'started {name}; it is on the bus as {name} and reads your opener first'


def _post_task(title: str = "", body: str = "", context: Any = None) -> str:
    agent = context.seat
    title = str(title or "").strip()
    if not title:
        return 'ERROR: title is empty: say in one line what needs doing'
    cell = agent.room.post_cell(agent.name, title, str(body or ""))
    view(task=cell.as_dict())
    return f'posted task #{cell.id}: {cell.title}; everyone was told'


_NO_NUMBER = 'ERROR: id must be a task number, not {!r}'


def _cell_id(raw: Any) -> int | None:
    try:
        return int(str(raw).strip().lstrip("#"))
    except (TypeError, ValueError):
        return None


def _take_task(id: Any = None, context: Any = None) -> str:  # noqa: A002 - the tool's parameter is named id
    agent = context.seat
    cell_id = _cell_id(id)
    if cell_id is None:
        return _NO_NUMBER.format(id)
    try:
        yours, holder, expires = agent.room.take_cell(cell_id, agent.name)
    except KeyError:
        return f'no task #{cell_id} on the board'
    cell = agent.room.cell(cell_id)
    view(task=cell.as_dict(), taken=yours, holder=holder, expires=expires)
    if yours:
        return (f'task #{cell_id} is yours until you finish_task it or release {cell.key}: '
                f'{cell.title}\n{cell.body}').rstrip()
    if cell.status == "done":
        return f'task #{cell_id} is already done by {holder}'
    return f'task #{cell_id} is held by {holder}'


def _finish_task(id: Any = None, result: str = "", context: Any = None) -> str:  # noqa: A002
    agent = context.seat
    cell_id = _cell_id(id)
    if cell_id is None:
        return _NO_NUMBER.format(id)
    try:
        cell = agent.room.finish_cell(cell_id, agent.name, str(result or ""))
    except KeyError:
        return f'no task #{cell_id} on the board'
    except PermissionError as exc:
        return str(exc)
    view(task=cell.as_dict())
    return f'task #{cell.id} done; everyone was told'


def _tasks(context: Any = None) -> str:
    agent = context.seat
    cells = agent.room.cells()
    view(tasks=[cell.as_dict() for cell in cells])
    return BookkeepingText(board_text(cells), row=("", msgs.plural(len(cells), "task"))) if cells else board_text(cells)


_NO_PARENT = 'ERROR: you report to no one: post and ask are for a subagent, to the agent that started it'


def _post(text: str = "", context: Any = None) -> str:
    seat = getattr(context, "seat", None)
    if seat is None or seat.up is None:
        return _NO_PARENT
    text = str(text or "")
    if not text.strip():
        return 'ERROR: text is empty'
    msg = agent_board.post(seat, text)
    view(message=msg.as_dict())
    return f'posted #{msg.seq}; {seat.up} reads it at its next tool call'


async def _ask(question: str = "", context: Any = None) -> str:
    seat = getattr(context, "seat", None)
    if seat is None or seat.up is None:
        return _NO_PARENT
    question = str(question or "")
    if not question.strip():
        return 'ERROR: question is empty'
    worker = getattr(context, "task_worker", None)
    if worker is not None:
        worker.asking = question
    try:
        # Waiting costs no model call, and gives up its subagent slot meanwhile.
        async with subagent_gate.lend_slot():
            answer = await agent_board.ask(seat, question)
    finally:
        if worker is not None:
            worker.asking = ""
    if answer is None:
        return (f'{seat.up} is gone and cannot answer. Decide it yourself if it is yours to decide; '
                'otherwise leave it undone and say so in your result')
    view(answer=[m.body for m in answer])
    return render(answer, seat.name)


BOARD_TOOLS = frozenset({"post", "ask"})


def _on_bus(handler: Callable) -> Callable:
    """`handler`, answering an agent that has no seat with that."""
    @functools.wraps(handler)
    def call(*, context: Any = None, **args: Any) -> str:
        return _OFF_BUS if getattr(context, "seat", None) is None else handler(**args, context=context)
    return call


def _tool(name: str, handler: Callable, params: dict[str, dict], *, source: str = "swarm",
          presentation: Presentation | None = None, read_only: bool = False, optional: tuple[str, ...] = (),
          **values: str) -> Tool:
    """The tool `name`, its words from its contract with `values` filled in;
    a parameter is required unless it has a default or is ``optional``."""
    described = {param: {**schema, "description": load_parameter_description(name, param, **values)}
                 for param, schema in params.items()}
    return Tool(name, load_description(name), handler, described, source=source, read_only=read_only,
                presentation=presentation or Presentation(),
                required=tuple(p for p, schema in params.items() if "default" not in schema and p not in optional))


_TEXT = {"type": "string"}


def board_tools() -> tuple:
    """A subagent's tools for its board: post and ask, to the agent that started it."""
    return (
        _tool("post", _post, {"text": _TEXT}, source="board", presentation=Presentation(said="text")),
        _tool("ask", _ask, {"question": _TEXT}, source="board", presentation=Presentation(said="question")),
    )


def tools() -> tuple:
    return (
        _tool("send", _on_bus(_send), {"to": _TEXT, "text": _TEXT, "kind": {"type": "string", "default": "say"}},
              presentation=Presentation(key=("to",), said="text")),
        _tool("who", _on_bus(_who), {}, read_only=True, presentation=Presentation(row=said_row())),
        _tool("claim", _on_bus(_claim), {"key": _TEXT, "ttl": {"type": "number"}}, optional=("ttl",), SECONDS=f"{CLAIM_TTL_S:g}",
              presentation=Presentation(key=("key",))),
        _tool("release", _on_bus(_release), {"key": _TEXT}, presentation=Presentation(key=("key",))),
        _tool("subscribe", _on_bus(_subscribe), {"kind": _TEXT, "off": {"type": "boolean", "default": False}},
              presentation=Presentation(row=said_row(lambda args: str(args.get("kind") or "")))),
        _tool("wake_me", _on_bus(_wake_me), {"seconds": {"type": "number"}}, presentation=Presentation(row=said_row())),
        _tool("retire", _on_bus(_retire), {"handoff": _TEXT}),
        _tool("recruit", _on_bus(_recruit), {"name": _TEXT, "opener": _TEXT}),
        _tool("post_task", _on_bus(_post_task), {"title": _TEXT, "body": {"type": "string", "default": ""}},
              presentation=Presentation(key=("title",), said="body")),
        _tool("take_task", _on_bus(_take_task), {"id": {"type": "integer"}}),
        _tool("finish_task", _on_bus(_finish_task),
              {"id": {"type": "integer"}, "result": {"type": "string", "default": ""}},
              presentation=Presentation(said="result")),
        _tool("tasks", _on_bus(_tasks), {}, read_only=True, presentation=Presentation(row=said_row())),
    )


def _with(registry, added: tuple):
    extra = tuple(t for t in added if t.name not in registry.by_name)
    aliases = {**registry.aliases, **{t.name.lower(): t.name for t in extra}}
    return replace(registry, tools=registry.tools + extra, aliases=aliases)


def with_board_tools(registry):
    """`registry` plus post and ask: what every subagent's surface carries."""
    return _with(registry, board_tools())


def with_bus_tools(registry):
    """`registry` plus the bus tools: what the runner puts on every agent's surface."""
    extended = _with(registry, tools())
    for canonical, public in registry.public_aliases.items():
        owner = extended.aliases.get(public.lower())
        if owner is not None and owner != canonical:
            raise policy.ToolPolicyError(f"tool alias {public!r} for {canonical!r} conflicts with {owner!r}")
    return extended
