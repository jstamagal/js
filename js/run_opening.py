"""How every mode opens a run: `open_run` reads the config, settles the run
on what its session last ran on, holds the session's chat, and reads its
history. `-p`, the REPL, `--compact` and `js --bench` call it, and show the
notices it returns their own way."""

from __future__ import annotations

import os
from dataclasses import dataclass, field, replace
from pathlib import Path

from . import (
    config,
    conversation,
    history_record,
    login_defaults,
    memory as M,
    messages as msgs,
    output,
    repl_workspace_commands,
    run_assembly,
    runtime,
    session_catalog,
    session_store,
    session_text,
    snippets,
)
from .config import Config, InvocationSources
from .toolkit import ToolContext, task_records


@dataclass
class OpenRun:
    # The settled run's config; an unsaved run's names no session file.
    config: Config
    settled: run_assembly.SettledRun
    # The chat's history, and the reminders its next user message carries.
    messages: list[dict] = field(default_factory=list)
    reminders: list[str] = field(default_factory=list)
    # What opening has to tell the owner, in order.
    notices: list[msgs.Said] = field(default_factory=list)
    # Whether what the run adds is kept in a chat it can be resumed from.
    saved: bool = False
    # Whether ``reminders`` tells the model the agent's prompt changed.
    prompt_changed: bool = False

    def told(self) -> None:
        """The model has the ``reminders``. Until then a changed prompt stays
        untold, so the next run of the chat tells it. A chat that went on as
        another agent has that one's prompt."""
        if self.prompt_changed and session_catalog.last_agent(self.config.session_file) == self.config.agent_id:
            M.record_prompt_seen(self.config.session_file, self.settled.prompt_spec.source)
            self.prompt_changed = False


def open_run(session: str | None, sources: InvocationSources, mode: str, *, save: bool,
             agent_id: str | None = None, model: str | None = None, reasoning: str | None = None,
             caller_key: str | None = None, task_owner: ToolContext | None = None,
             prepared: Config | None = None) -> OpenRun:
    """The run ``mode`` (`run_assembly.REPL`...) starts on ``session``.

    ``model`` and ``reasoning`` are the --model and --reasoning it names;
    without them a session comes back on its last stamp. ``save`` False reads
    the session and writes nothing to it. ``task_owner`` takes over the
    subagents the chat's killed process left mid-turn, the main agent when
    None. ``prepared`` is a config to use in place of reading one.

    Nothing is written, and no chat held but one to compact, until the run
    has settled. Raises `RunNotSettled` when it does not."""
    cfg = _config(session, sources, mode, save, agent_id) if prepared is None else prepared
    if mode == run_assembly.BENCH:
        # A benchmark measures the agent as its own files define it: the
        # operator's JS.md and a repo's AGENTS.md are not part of the case.
        cfg = replace(cfg, agents_files=())
    notices: list[msgs.Said] = []
    read_only = session_catalog.read_only(cfg.session_file)
    if read_only is not None:
        notices.append(msgs.CHAT_READ_ONLY.said(pid=read_only.pid, path=session_store.chat_of(read_only.held)))
    if mode != run_assembly.REPL:
        # The REPL runs the jsrc again as it starts, and shows what fails then.
        notices += [msgs.FAILED_WARN.said(error=warning) for warning in cfg.jsrc_warnings]
    # Read before this start records its own.
    resumed = run_assembly.resume(cfg, model, reasoning, explicit_endpoint=sources.explicit_endpoint)
    settled = run_assembly.settle_for(mode, cfg, resumed=resumed, reasoning=reasoning)
    if mode != run_assembly.REPL:
        # The REPL's first prompt says it; until then /model can give it one.
        try:
            config.on_live_entry(settled.config)
        except ValueError as exc:
            raise run_assembly.RunNotSettled(exc) from exc
    cfg, resumed = settled.config, settled.resume
    if mode != run_assembly.COMPACT:
        settled.registry.grok_lookup(cfg, cfg.model)  # beside the rest of the start
    if resumed.from_stamp:
        notices.append(msgs.RESUMED_MODEL.said(model=resumed.model))
    if agent_id is None and resumed.left != session_catalog.NO_AGENT and run_assembly.agent_gone(resumed.left):
        notices.append(msgs.RESUME_AGENT_GONE.said(left=resumed.left, agent=cfg.agent_id))
    if resumed.unreachable is not None:
        notices.append(msgs.RESUME_MODEL_FALLBACK.said(
            stamped=resumed.unreachable, model=conversation.stamp_label(cfg.model, cfg.provider_id)))
    if save:
        session_catalog.activate_saved_session(cfg, caller_key=caller_key, handover=_handover(settled))
    with output.using_sink(_Kept(notices)):
        messages = M.load_replay_messages(cfg.session_file)
    opened = OpenRun(cfg, settled, messages, notices=notices, saved=save and read_only is None)
    if mode == run_assembly.COMPACT:
        return opened
    if M.turn_cut_off(opened.messages):
        opened.reminders.append(snippets.render("turn-cut-off"))
    repl_workspace_commands.restore_workspace(cfg)
    if opened.messages:
        notices.append(msgs.RESUMED.said(messages=msgs.plural(len(opened.messages), "prior message")))
    elif session is not None and not os.path.isabs(session):
        # Asked for a specific session and got nothing. Silence here reads as a
        # successful resume, so an empty one has to say so; not the new chat
        # /new starts js on, by its path.
        notices.append(msgs.EMPTY_SESSION.said(path=cfg.session_file))
    if save:
        if opened.messages and opened.saved:
            _adopt_subagents(opened, task_owner or runtime.T.STOCK_CONTEXT)
        _record_prompt(opened)
    else:
        opened.config = replace(cfg, session_file=Path(os.devnull))
        if resumed.left is not None:
            history_record.drop_signed_reasoning(opened.messages)
        if opened.messages and (wrote := session_text.current(cfg.session_file).replying_agent()):
            history_record.credit_reply(opened.messages, wrote)
    return opened


class _Kept:
    """A sink that keeps each notice for the run to show: the REPL's screen
    covers what is printed before it."""

    def __init__(self, notices: list[msgs.Said]) -> None:
        self.notices = notices

    def emit(self, event: output.OutputEvent) -> None:
        if event.name == "notice":
            self.notices.append(event.fields["message"].said(**event.fields["fields"]))


def _config(session: str | None, sources: InvocationSources, mode: str, save: bool, agent_id: str | None) -> Config:
    try:
        if mode == run_assembly.BENCH:
            cfg = config.from_env(save_session=False, inherit_session=False, sources=sources, agent_id=agent_id)
        else:
            cfg = run_assembly.from_env(session, save_session=save, sources=sources, agent_id=agent_id,
                                        copy_held=mode != run_assembly.COMPACT)
    except ValueError as exc:
        raise run_assembly.RunNotSettled(exc) from exc
    if mode == run_assembly.COMPACT and not cfg.session_file.is_file():
        raise run_assembly.RunNotSettled(ValueError(
            msgs.CONFIG_SESSION_MUST_IDENTIFY_AN_EXISTING_JSONL_FILE.format(session=session)))
    if mode == run_assembly.COMPACT:
        session_catalog.session_leases.items.append(session_catalog.acquire_session(cfg.session_file))
    return cfg


def _adopt_subagents(opened: OpenRun, owner: ToolContext) -> None:
    """The chat is held alone now, so the subagents its records leave
    unfinished were cut off. Those of a chat another process holds may still
    be running there."""
    interrupted = task_records.adopt(opened.config.session_file, owner)
    if interrupted:
        opened.notices += task_records.owner_notices(interrupted)
        opened.notices.append(msgs.SUBAGENTS_INTERRUPTED_HINT.said())
        opened.reminders.append(task_records.reminder(interrupted))


def _handover(settled: run_assembly.SettledRun) -> list[dict]:
    """The marks that make the chat the agent's of ``settled``, on the model
    and effort its turns run with; none when it is that already."""
    if settled.resume.left is None:
        return []
    cfg, spec = settled.config, settled.prompt_spec
    stamp = M.config_stamp(login_defaults.for_turn(replace(
        login_defaults.with_agent(cfg, spec, reasoning=settled.resume.stamp is None),
        layer_resume=settled.resume.layer)))
    if settled.effort:
        stamp["reasoning"] = settled.effort
    return M.agent_marks(session_catalog.agent_of(cfg), stamp, settled.system, spec.source)


def _record_prompt(opened: OpenRun) -> None:
    """A session sends the system prompt its agent started with, byte for byte,
    as long as it is that agent's. Rebuilding it per launch puts a fresh clock
    and load average in front of an append-only history and breaks the shared
    prefix at byte zero. The model is told once that the prompt files changed on disk.
    The change is judged on the files before directive expansion, since
    expanded output such as a clock differs on every launch."""
    file, settled = opened.config.session_file, opened.settled
    if settled.resume.left is not None:
        return
    seen = M.last_prompt_seen(file)
    if settled.recorded_system is None:
        M.append_system_prompt(file, settled.system)
    elif seen is not None and seen != M.prompt_fingerprint(settled.prompt_spec.source):
        opened.prompt_changed = True
        opened.reminders.append(snippets.render("prompt-changed"))
        opened.notices.append(msgs.PROMPT_CHANGED.said())
        return
    if seen != M.prompt_fingerprint(settled.prompt_spec.source):
        M.record_prompt_seen(file, settled.prompt_spec.source)
