"""The observer: when a task worker finishes, js audits its chat.

A worker of an agent `OBSERVER_AGENTS` names (default: do), at any depth,
that ends with an answer is read once more, in the background, by a turn
that continues its own last request: the same system prompt, the same tool
list, its whole chat, and the stock snippet `observer` (a home's
`etc/snippets/observer.md` replaces it) appended as one user message. On the
worker's own model and effort, the default, the request is the worker's last
one plus that message, so its chat is read from the prompt cache.
`OBSERVER_MODEL` and `OBSERVER_EFFORT` run it on another instead.

The turn runs on a copy of the chat in the scratch directory
(`session_catalog.open_read_only`): the worker's chat is left byte for byte
as it was. Every tool but jev is refused for it, as the prompt tells the
model.

Its answer is saved beside the worker's chat as ``observer-<model>.txt``,
and its `flag:` line goes on the worker's board to the agent that started
it, naming the report: `flag: none` as telemetry (`board.OBSERVER_CLEAN`: on
the board log, never in that agent's context); anything else, and a turn
that fails, delivered, waking it (`board.OBSERVER`).

An agent that started observed workers does not end before their reports
are in (`pending`, `wait`): a `-p` run waits for them as it waits for its
background tasks, a subagent before its last read of its inbox. An
observer still running when a REPL exits ends with it, and saves no report.

Swarm agents are not observed: they report to no one (their seat has no
parent), so a finding would wake nobody. The subagents a swarm agent starts
are task workers, and are.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import os
import threading
from collections import Counter
from dataclasses import replace
from pathlib import Path
from typing import Any

from . import (
    board,
    login_defaults,
    messages as msgs,
    network_display,
    output,
    owning_loop,
    session_catalog,
    settings as _settings,
    snippets,
)

# The one tool the observer's turn may call; every other is refused.
TOOL = "jev"
REFUSED = "ERROR: refused: this reply runs jev alone; every other tool is switched off"

_lock = threading.Lock()
# Observers still running, by the task owner of the agent they report to.
_pending: Counter[str] = Counter()


def wanted(cfg: Any, agent: str) -> bool:
    """OBSERVER is on and OBSERVER_AGENTS names ``agent``, a task's agent by
    its name within `subagents/` (`do`)."""
    store = getattr(cfg, "settings", None) or {}
    if _settings.knob(store, "OBSERVER") is not True:
        return False
    agents = _settings.knob(store, "OBSERVER_AGENTS") or ()
    return isinstance(agents, (list, tuple)) and agent in agents


def report_file(chat: Path, model: str) -> Path:
    """Where the report of the observer on ``model`` is saved: beside the chat."""
    name = model.rstrip("/").rsplit("/", 1)[-1] or "model"
    return Path(chat) / f"observer-{name}.txt"


def _field(report: str, name: str) -> str | None:
    """What follows ``name:`` on the report's first line that starts with it,
    bold marks dropped; None when no line does."""
    for line in report.splitlines():
        line = line.replace("**", "").strip()
        if line.lower().startswith(name + ":"):
            return line[len(name) + 1:].strip()
    return None


def flag_line(report: str) -> str:
    """The report's `flag:` line; "" when it has none."""
    value = _field(report, "flag")
    return "" if value is None else f"flag: {value}"


def clean(flag: str) -> bool:
    return flag.lower().rstrip(" .") == "flag: none"


def pending(owner: str) -> bool:
    """An observer is still reading a worker of the agent whose task owner is ``owner``."""
    with _lock:
        return _pending[owner] > 0


async def wait(owner: str, poll_s: float = 0.1) -> None:
    """Return once no observer is left for ``owner``."""
    while pending(owner):
        await asyncio.sleep(poll_s)


def observe(seat: Any, owner: str, chat: Any, turn_kwargs: dict | None = None) -> bool:
    """Start the observer, in the background, on the worker whose
    conversation is ``chat`` (`js.conversation.Conversation`), sitting at
    ``seat``, whose parent's task owner is ``owner``. ``turn_kwargs`` are
    what its turns ran with: the observer's turn keeps its sampling and
    effort. False when none starts: the worker reports to no one or has no
    saved chat. Whether it is wanted at all is `wanted`."""
    if seat is None or getattr(seat, "up", None) is None:
        return False
    session_file = Path(chat.cfg.session_file)
    if session_file == Path(os.devnull) or not session_file.is_file():
        return False
    # Taken now: a window's resumed turn may go on with the chat's own.
    messages = copy.deepcopy(chat.messages)
    context = copy.copy(chat.context)
    # Its board, its inbox and its job are the worker's, not the observer's.
    context.seat = None
    context.task_worker = None
    kept = {key: value for key, value in (turn_kwargs or {}).items()
            if key in ("sampling", "reasoning_effort_override")}
    prompt = snippets.render("observer")
    with _lock:
        _pending[owner] += 1
    threading.Thread(target=_run, args=(seat, owner, chat, session_file, messages, context, kept, prompt),
                     name=f"observer {seat.name}", daemon=True).start()
    return True


def _run(seat: Any, owner: str, chat: Any, session_file: Path, messages: list[dict], context: Any,
         kept: dict, prompt: str) -> None:
    try:
        model = f"{chat.cfg.provider_id}/{chat.cfg.model}" if chat.cfg.provider_id else chat.cfg.model
        try:
            report, model, stats = _audit(chat, session_file, messages, context, kept, prompt)
            problem = "" if flag_line(report) else "its report has no flag: line"
        except Exception as exc:  # noqa: BLE001 - a failed audit is said on the board
            report, stats, problem = "", [], msgs.words_of(network_display.error_text(exc))
        path = report_file(session_file.parent, model)
        path.write_text(report + _footer(model, stats, problem), encoding="utf-8")
        flag = flag_line(report)
        deliver = True
        if flag and not problem and clean(flag):
            body = f"js's observer ({model}) read this worker's chat: flag: none\nreport: {path}"
            kind, deliver = board.OBSERVER_CLEAN, False
        elif flag and not problem:
            said = ", ".join(f"{name}: {value}" for name in ("tag", "confidence")
                             if (value := _field(report, name)))
            body = (f"js's observer ({model}) read this worker's chat and flags it:\n{flag}"
                    + (f"\n{said}" if said else "") + f"\nreport: {path}")
            kind = board.OBSERVER
        else:
            body = f"js's observer ({model}) could not audit this worker's chat: {problem}\nreport: {path}"
            kind = board.OBSERVER
        # The room may have gone with the run it belonged to; the report is saved.
        with contextlib.suppress(OSError):
            board.post(seat, body, kind, deliver=deliver)
    finally:
        with _lock:
            _pending[owner] -= 1


def _footer(model: str, stats: list[dict], problem: str) -> str:
    lines = []
    if problem:
        lines.append(f"the observer's turn failed: {problem}")
    if stats:
        sent, read, written = ("—" if stats[0][name] is None else stats[0][name]
                               for name in ("input_tokens", "cache_read_tokens", "cache_write_tokens"))
        lines.append(f"{model}, {len(stats)} model call(s); the first sent {sent} prompt tokens: "
                     f"{read} read from the cache, {written} written to it")
    return "".join(f"\n--- {line} ---\n" for line in lines)


def _audit(chat: Any, session_file: Path, messages: list[dict], context: Any, kept: dict,
           prompt: str) -> tuple[str, str, list[dict]]:
    """The observer's turn on a copy of the chat: its answer, the model it
    ran on, and the usage of each of its model calls (`usage.CallUsage`)."""
    from . import run_assembly, runtime
    from .conversation import Conversation

    store = getattr(chat.cfg, "settings", None) or {}
    model = str(_settings.knob(store, "OBSERVER_MODEL") or "").strip()
    effort = str(_settings.knob(store, "OBSERVER_EFFORT") or "").strip()
    held = session_catalog.open_read_only(session_file, os.getpid())
    try:
        cfg = replace(chat.cfg, session_file=held)
        if model:
            cfg = run_assembly.route(cfg, model, "OBSERVER_MODEL")
            if cfg.layer_asked:
                cfg = login_defaults.with_own_effort(cfg)
                kept = {key: value for key, value in kept.items() if key != "reasoning_effort_override"}
        kwargs: dict[str, Any] = {**kept, "trace": False, "suppress_output": True,
                                  "approve": lambda call: None if call.get("name") == TOOL else REFUSED}
        if model:
            # The sampling the worker's model had is not this one's.
            kwargs.pop("sampling", None)
        if effort:
            kwargs["reasoning_effort_override"] = effort
        stats: list[dict] = []
        side = Conversation(cfg, chat.system, registry=chat.registry, context=context,
                            telemetry=runtime.Telemetry(None, sink=output.Unattended()), run_turn=chat.run_turn, messages=messages)
        start = len(messages)
        owning_loop.run_owning_loop(side.turn(
            {"role": "user", "content": prompt},
            event_sink=lambda event, payload: stats.append(payload) if event == "usage" else None, **kwargs))
        answer = next((str(m["content"]).strip() for m in reversed(side.messages[start:])
                       if m.get("role") == "assistant" and isinstance(m.get("content"), str)
                       and m["content"].strip()), "")
        label = f"{cfg.provider_id}/{cfg.model}" if cfg.provider_id else cfg.model
        return (answer + "\n" if answer else ""), label, stats
    finally:
        session_catalog.close_read_only(held)
