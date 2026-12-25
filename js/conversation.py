"""A conversation for programs that assemble js from its parts.

`Conversation` is the session lifecycle the REPL runs around each turn,
without the REPL: replay the session file, run the turn, save what it
added, then the between-turn compaction check. A program gives it a Config,
a system prompt and a tool registry; everything else is optional. The REPL
(`repl.Turns`), `-p` (`cli`), swarm agents (`swarm_run`) and subagents
(`toolkit.subagents`) run their turns through `Conversation.turn`.

    chat = Conversation(cfg, system, registry=tools)
    await chat.ask("what is in this directory?")
    await chat.compact("keep the API decisions")

The functions after the class are the turn bookkeeping `-p` and the REPL
share: the mode- and model-switch notes a user message carries, appending a
message to the session file, and the REPL's between-turn compaction trigger.
"""

from __future__ import annotations

import os
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import (
    allocator,
    attach,
    compaction,
    compaction_settings,
    context_window,
    history_record,
    memory,
    message_times,
    messages as msgs,
    network_display,
    output,
    pastes,
    resume_view,
    runtime,
    session_catalog,
    session_text,
    snippets,
    stream_transport,
)
from .config import Config
from .toolkit import ToolContext, task_jobs, task_records
from .toolkit.registry import ToolRegistry

if TYPE_CHECKING:
    from .repl_state import ReplState


class Conversation:
    """One session's history and the state that persists between its turns.

    The history is ``cfg.session_file``; with the default Config that is
    os.devnull, so nothing is kept. ``messages`` is the history its turns
    continue, the replay of ``cfg.session_file`` when None. ``context`` is
    the ToolContext every turn runs with, a new one in ``cwd`` when None; it
    holds the token counts and the read ledger kept across turns, so one Conversation keeps one. ``run_turn`` runs a turn and takes
    `runtime.run_turn_async`'s arguments; None is `runtime.run_turn_async`.
    Extra keywords to `ask` and `turn` go to it (``approve``, ``steer``,
    ``event_sink``...), over the Conversation's registry, context and
    checkpoint.
    """

    def __init__(
        self,
        cfg: Config,
        system: str,
        *,
        registry: ToolRegistry | None = None,
        cwd: Path | None = None,
        context: ToolContext | None = None,
        telemetry: runtime.Telemetry | None = None,
        on_notice: Callable[[str], None] = print,
        run_turn: Callable[..., Awaitable[None]] | None = None,
        messages: list[dict] | None = None,
    ) -> None:
        self.cfg = cfg
        self.system = system
        self.registry = registry
        self.telemetry = telemetry or runtime.Telemetry(None)
        self.on_notice = on_notice
        self.run_turn = run_turn
        self.context = context if context is not None else ToolContext(cwd=cwd or Path.cwd())
        self.auto = compaction.AutoCompactState()
        if str(cfg.session_file) != os.devnull:
            Path(cfg.session_file).parent.mkdir(parents=True, exist_ok=True)
        self.messages = memory.load_replay_messages(cfg.session_file) if messages is None else messages

    @property
    def messages(self) -> list[dict]:
        """The history its turns continue; while it rests, a copy read from the chat's file each time."""
        return memory.load_replay_messages(self.cfg.session_file) if self._messages is None else self._messages

    @messages.setter
    def messages(self, messages: list[dict]) -> None:
        self._messages = messages

    @property
    def resting(self) -> bool:
        return self._messages is None

    def rest(self) -> None:
        """Hold nothing of the chat that its file has, until `catch_up` takes
        it up again for the next turn. A chat whose file lacks some of it (a
        full disk, or a chat that is not saved) stays held as it is."""
        if str(self.cfg.session_file) == os.devnull:
            return
        try:
            self.save(refresh_text=False)
        except Exception:  # noqa: BLE001 - the turn's own save has said why
            return
        self._messages = None
        self.context.rest()
        session_text.refresh_soon(self.cfg.session_file, keep=False)
        allocator.trim()

    def catch_up(self) -> None:
        """Take up what others wrote to the chat since this Conversation last
        read or saved it. For one kept while the chat was not held: with the
        chat held again, before its next turn."""
        if self.resting or memory.behind(self.cfg.session_file, self._messages):
            self.messages = memory.load_replay_messages(self.cfg.session_file)

    @property
    def stamp(self) -> dict:
        """The stamp each assistant message this Conversation saves carries."""
        return memory.config_stamp(self.cfg)

    async def ask(self, text: str, **kwargs: Any) -> str:
        """Run one turn on ``text``, then the between-turn check; returns the
        model's final answer."""
        await self.turn({"role": "user", "content": text}, **kwargs)
        await self.maybe_compact()
        return self.answer()

    async def turn(self, message: dict, *, started: Callable[[], None] | None = None, **kwargs: Any) -> None:
        """Append ``message`` and run one turn on it.

        ``started`` is called once ``message`` is in the history, before the
        turn runs. The turn is saved after each batch of tool results, and
        when it ends, fails or is cancelled. The runtime compacts mid-turn
        when one turn outgrows the window; between turns, `maybe_compact`
        decides.
        """
        self.messages.append(message_times.note_time(message))
        run = runtime.run_turn_async if self.run_turn is None else self.run_turn
        try:
            if started is not None:
                started()
            await run(self.cfg, self.system, self.messages, self.telemetry, **{
                "tool_registry": self.registry, "tool_context": self.context, "checkpoint": self.checkpoint,
                **kwargs})
        finally:
            self.save()

    def answer(self) -> str:
        """The last assistant reply with text, all of it when the output cap
        cut it short on the way (`history_record.turn_answer`), or ""."""
        for end in range(len(self.messages), 0, -1):
            message = self.messages[end - 1]
            if message.get("role") == "assistant" and history_record.said(message):
                return history_record.turn_answer(self.messages[:end])
        return ""

    async def maybe_compact(self, *, emit: Callable[..., Any] | None = None) -> bool:
        """The between-turn check: compact when the history is full enough,
        as COMPACTION_AUTO says. ``emit`` goes to
        `compaction.compact_now`."""
        if not compaction_settings.get_bool(self.cfg, "COMPACTION_AUTO"):
            return False
        window = lambda: context_window.resolve_context_window(  # noqa: E731
            self.cfg.model, self.cfg.provider_id, self.cfg.provider_base_url)
        outcome = await compaction.maybe_auto_compact_async(
            self.cfg, self.auto, self.context, self.system, self.messages, window, emit=emit)
        for notice in outcome.notices:
            self.on_notice(str(notice))
        if outcome.result is not None:
            self.on_notice(str(outcome.result))
        return outcome.compacted

    async def compact(self, focus: str = "") -> str:
        """Summarize the history before the kept tail now; returns what happened."""
        return await compaction.compact_now(
            self.cfg, self.system, self.messages, focus=focus, forced=True, context=self.context)

    def save(self, *, refresh_text: bool = True) -> None:
        """Append what the session file does not have yet, and go on with the
        model the turn moved to when its role's failed."""
        if self.context.moved_to is not None:
            self.cfg, self.context.moved_to = self.context.moved_to, None
        memory.persist_messages(self.cfg.session_file, self.messages, stamp=self.stamp, refresh_text=refresh_text)

    def checkpoint(self) -> None:
        """`save` in the middle of a turn: the session's `.txt` and index
        catch up when the turn ends."""
        self.save(refresh_text=False)


def rewind(cfg: Config, messages: list[dict], context: ToolContext, back: int | None,
           own: dict | None = None) -> tuple[list[dict], str]:
    """`memory.rewind` of the chat of ``cfg``, whose live history is
    ``messages`` and whose turns run on ``context``: the messages it no longer
    holds, and what the user typed as the first of them (with ``back`` None,
    as any of them), as the input line takes it."""
    removed = memory.rewind(cfg.session_file, messages, back, own)
    context_window.token_state(cfg, context).reset()
    context.last_prompt_tokens = context.last_output_tokens = context.context_tokens = 0
    compaction.history_rewritten(context)
    if started := task_records.started_in(removed):
        task_jobs.forget(context.task_owner, started)
    return removed, "\n".join(attach.typed_line(message, typed) for message in (removed if back is None else removed[:1])
                              if (typed := memory.user_wrote(message)) is not None)


def say_rewound(back: int | None, removed: list[dict], line: str) -> None:
    """Say where `rewind` moved the chat to."""
    if back is None:
        names = [call["function"]["name"] for call in removed[0]["tool_calls"]]
        msgs.say(msgs.REWOUND_TOOL, names=", ".join(names))
    else:
        text = pastes.shown(line) or resume_view.content_text(removed[0]["content"])
        msgs.say(msgs.REWOUND, messages=msgs.plural(back, "message"), text=task_jobs.task_label(text))


_MODE_PLACES = {"repl": 'in interactive chat', "-p": 'as a one-shot run'}


def _mode_switch_notice(started: str, previous: str, now: str) -> str:
    """The reminder for a turn in mode ``now`` after a turn in ``previous``, in
    a session whose first turn ran in ``started``."""
    if started == now:
        course = (f'started {_MODE_PLACES[started]}, moved {_MODE_PLACES[previous]}, and now continues {_MODE_PLACES[now]} again')
    else:
        course = f'started {_MODE_PLACES[started]} and now continues {_MODE_PLACES[now]}'
    return snippets.render("mode-switch", COURSE=course, PRESENCE=snippets.render(
        "mode-presence-chat" if now == "repl" else "mode-presence-prompt"))


def mode_switch_note(cfg: Config, mode: str) -> str | None:
    """The mode-switch reminder a turn in ``mode`` ("repl" or "-p") gets when
    the last turn ran in the other mode, naming the mode of the session's
    first turn; None when it gets none. Records nothing."""
    if str(cfg.session_file) == os.devnull:
        return None
    previous = memory.last_turn_mode(cfg.session_file)
    if previous is None or previous == mode:
        return None
    started = memory.first_turn_mode(cfg.session_file)
    if started not in _MODE_PLACES:
        started = previous
    return _mode_switch_notice(started, previous, mode)


def note_mode_switch(cfg: Config, message: dict, mode: str) -> dict:
    """Record that this turn runs in ``mode``; ``message`` with the
    `mode_switch_note` the turn gets."""
    note = mode_switch_note(cfg, mode)
    if str(cfg.session_file) != os.devnull:
        memory.record_turn_mode(cfg.session_file, mode)
    return message if note is None else attach.with_note(message, note)


def stamp_label(model: str | None, provider: str | None) -> str:
    return f"{provider}/{model}" if provider else str(model)


def model_switch_note(cfg: Config) -> str | None:
    """The model-switch reminder when the session's newest reply came from a
    model other than the one ``cfg`` runs this turn on; None when it did not.
    A stamp without a provider compares on the model id."""
    if str(cfg.session_file) == os.devnull:
        return None
    stamp = memory.last_reply_stamp(cfg.session_file)
    if stamp is None:
        return None
    provider = stamp.get("provider") if isinstance(stamp.get("provider"), str) else None
    if stamp["model"] == cfg.model and (provider is None or provider == cfg.provider_id):
        return None
    return snippets.render("model-changed",
        PREVIOUS=stamp_label(stamp["model"], provider),
        CURRENT=stamp_label(cfg.model, cfg.provider_id),
    )


def agent_switch_note(cfg: Config, messages: list[dict]) -> str | None:
    """The reminder that the chat of ``messages`` goes on as another agent
    than the one its newest reply came from; None when it does not, or when
    one of them is no agent (`session_catalog.NO_AGENT`). Without it a model
    keeps to who its earlier replies say it is."""
    if str(cfg.session_file) == os.devnull:
        reply = history_record.newest_reply(messages)
        previous, now = None if reply is None else history_record.author(messages[reply]), session_catalog.agent_of(cfg)
    else:
        transcript = session_text.current(cfg.session_file)
        previous, now = transcript.replying_agent(), transcript.last_agent
    if previous in (None, now) or session_catalog.NO_AGENT in (previous, now):
        return None
    return snippets.render("agent-changed", PREVIOUS=previous, CURRENT=now)


def switch_notes(cfg: Config, messages: list[dict]) -> list[str]:
    """What a turn on ``cfg`` tells the model of a change since the newest
    reply in ``messages``, the chat's history."""
    return [note for note in (agent_switch_note(cfg, messages), model_switch_note(cfg)) if note]


def noted(message: dict, notes: list[str]) -> dict:
    """``message`` with each of ``notes`` after its text."""
    for note in notes:
        message = attach.with_note(message, note)
    return message


def note_interrupted(chat: Conversation, *, in_tool: bool) -> None:
    """Tell the model that the owner stopped the turn that ends ``chat``,
    while a tool ran (``in_tool``) or not. A call that has no result gets one
    that says so. Saves the chat."""
    chat.messages[:] = memory.balance_orphaned_tool_calls(chat.messages, snippets.render("tool-stopped"))
    chat.messages.append(message_times.note_time(history_record.js_message(
        snippets.render("turn-interrupted", IN_TOOL=" for tool use" if in_tool else ""), steered=True)))
    chat.save()


def append_turn(cfg: Config, message: dict) -> None:
    memory.append_message(cfg.session_file, message)


def _say_compacted(result: msgs.Said) -> None:
    """What a compaction came to. The reason for a skip is not what
    post_compact prints: no `^` handler keeps it back."""
    if compaction.compacted(result):
        output.notice(msgs.COMPACTION_DONE, stderr=False, flush=False, result=result)
    else:
        msgs.say(msgs.COMPACTION_DONE, result=result)


async def compact_and_say(cfg: Config, system: str, messages: list[dict], *, emit: Callable[..., Any],
                          **options: Any) -> None:
    """A `/compact` of any window's chat: compact ``messages`` in place and
    say what came of it, once: ``emit`` has said why a skip was one.
    ``options`` go to `compaction.compact_now`."""
    with stream_transport.net_role(msgs.COMPACTING_ROLE.words()):
        result = await compaction.compact_now(cfg, system, messages, emit=emit, **options)
    if compaction.compacted(result):
        _say_compacted(result)


async def idle_compact_async(cfg: Config, state: ReplState) -> None:
    """The compaction the idle cache keepalive asks for as it stops
    (CACHE_KEEPALIVE_COMPACTION): the history summarized while nobody
    waits on it, so the next turn writes a small prompt to the cache. The
    status bar shows it running; only a failure is said in the chat."""
    active_cfg = state.config_for_turn(cfg)
    context = runtime.T.STOCK_CONTEXT
    turn_status = context.turn_status
    turn_status.compacting = True
    try:
        with stream_transport.net_role(msgs.COMPACTING_ROLE.words()), output.using_sink(output.Unattended()):
            result = await compaction.compact_now(
                active_cfg, state.system, state.messages, context=context,
                trigger={"phase": "idle", "context_tokens": context.last_prompt_tokens + context.last_output_tokens},
                **compaction.compact_hooks(state, active_cfg),
            )
    except snippets.SnippetError:
        raise
    except Exception as exc:  # noqa: BLE001 - a failed summary leaves the history as it was
        msgs.say(msgs.COMPACTION_FAILED, error=network_display.error_text(exc))
        return
    finally:
        turn_status.compacting = False
    if compaction.compacted(result):
        context.last_prompt_tokens = 0
        context.last_output_tokens = 0


async def maybe_auto_compact_async(cfg: Config, state: ReplState) -> None:
    """The REPL's between-turn trigger: the policy lives in compaction, the
    printing lives here. The gate reads the live settings, so a /set made
    during the turn decides whether the turn's end compacts."""
    active_cfg = state.config_for_turn(cfg)
    if not compaction_settings.get_bool(active_cfg, "COMPACTION_AUTO"):
        return
    turn_status = runtime.T.STOCK_CONTEXT.turn_status
    turn_status.compacting = True
    try:
        with output.using_sink(output.sink_of(state.telemetry)), stream_transport.net_role(msgs.COMPACTING_ROLE.words()):
            outcome = await compaction.maybe_auto_compact_async(
                active_cfg,
                state.auto_compact,
                runtime.T.STOCK_CONTEXT,
                state.system,
                state.messages,
                lambda: context_window.resolve_context_window(
                    active_cfg.model, active_cfg.provider_id, active_cfg.provider_base_url
                ),
                **compaction.compact_hooks(state, active_cfg),
            )
            for notice in outcome.notices:
                msgs.say_said(notice)
            if outcome.result is not None:
                _say_compacted(outcome.result)
    finally:
        turn_status.compacting = False
