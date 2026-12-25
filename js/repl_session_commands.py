"""The REPL's session and conversation commands: /say, /new, /stats, /copy, /view,
/session, /name, /rewind, /compact and /quit."""

from __future__ import annotations

import asyncio
import os
import subprocess
import tempfile
from pathlib import Path

from . import (
    chat_title,
    clipboard,
    command_line,
    compaction,
    conversation,
    display,
    events,
    exline,
    history_record,
    jail,
    jsrc_line,
    memory as M,
    messages as msgs,
    model_roles,
    network_display,
    output,
    paths,
    repl_settings_commands,
    resume_view,
    runtime,
    screen,
    session_picker,
    session_store,
    session_summary,
    setcmd,
    skills,
    snippets,
    usage as usage_mod,
    usage_display,
)
from .config import Config
from .repl_state import Outcome, ReplState, disabled_skills
from .session_catalog import append_title, session_title
from .subagent_windows import SubagentWindow
from .toolkit import task_jobs
from .toolkit.terminal import close_terminal_sessions


def cmd_say(arg: str, state: ReplState, cfg: Config, window: SubagentWindow | None = None) -> Outcome:
    """Send ``arg`` as the user's message, to the agent of the window it is
    typed in. What an `on` handler says is the handler's one say until a turn
    ends cleanly (`EventHooks.spend`)."""
    if not arg:
        return msgs.USAGE.said(usage="/say TEXT")
    call = events.current_call()
    if call is not None:
        state.events.spend(call.hook)
    if window is not None:
        try:
            sent = skills.user_message(arg, disabled_skills(state))
        except skills.SkillInvocationError as error:
            return msgs.of_error(error)
        print(display.user_line(arg), end="")
        window.send(arg, sent)
    elif state.turns is None:
        state.to_say.append(arg)
    elif call is not None:
        state.turns.say(arg)
    else:
        print(display.user_line(arg), end="")
        state.turns.send(arg)
    return None


async def _name_auto(state: ReplState, cfg: Config) -> str | None:
    try:
        title = await chat_title.title_now(state.config_for_turn(state.config_now(cfg)), state.messages)
    except Exception as exc:  # noqa: BLE001
        return msgs.SESSION_AUTO_TITLE_FAILED.said(error=msgs.of_error(exc))
    if title is None:
        msgs.say(msgs.SESSION_AUTO_TITLE_NONE)
    else:
        msgs.say(msgs.SESSION_TITLED, title=title)
    return None


def _cmd_name(arg: str, state: ReplState | None, cfg: Config) -> Outcome:
    if cfg.session_file == Path(os.devnull):
        msgs.say(msgs.SESSION_NOT_SAVED_TITLE)
        return None
    title = " ".join(arg.split())
    if title == "auto":
        return msgs.REPL_ONLY.said(command="/name auto") if state is None else _name_auto(state, cfg)
    if title:
        append_title(cfg.session_file, title)
        msgs.say(msgs.SESSION_TITLED, title=title)
        return None
    current = session_title(cfg.session_file)
    if current:
        msgs.say(msgs.SESSION_TITLE, title=current)
    else:
        msgs.say(msgs.SESSION_UNTITLED)
    return None


async def _cmd_session(arg: str, state: ReplState, cfg: Config) -> str | None:
    """Open the session picker. A chosen session other than this one ends the
    REPL, and js starts again in that session's directory, agent and model."""
    try:
        choice = await asyncio.to_thread(session_picker.pick_session, Path.cwd(), query=arg)
    except Exception as exc:  # noqa: BLE001
        return msgs.FAILED.said(error=f"{type(exc).__name__}: {exc}")
    if choice is None:
        return None
    if (choice.action == session_picker.RESUME and cfg.session_file != Path(os.devnull)
            and Path(choice.path) == cfg.session_file.resolve(strict=False)):
        msgs.say(msgs.SESSIONS_ALREADY_HERE)
        return None
    if choice.jailed and choice.cwd and not Path(choice.cwd).is_dir():
        # js would start again with -C on a directory that is not there, and exit.
        return msgs.SESSIONS_JAIL_GONE.said(dir=choice.cwd)
    target = session_picker.session_target(choice)
    state.switch_session = target
    state.running = False
    msgs.say(msgs.SESSIONS_SWITCHING, name=session_store.display_name(target.path), dir=target.cwd or Path.cwd())
    return None


def _cost_text(tally: usage_mod.Tally) -> str:
    if not tally.priced:
        return msgs.COST_UNPRICED.said()
    dollars = usage_display.format_dollars(tally.cost)
    if no_price := tally.unpriced_calls - tally.partly_priced_calls:
        return msgs.COST_PARTLY_PRICED.said(cost=dollars, calls=msgs.plural(no_price, "call"))
    return msgs.SUMMARY_PARTLY_PRICED.words(cost=dollars) if tally.unpriced_calls else dollars


def _tokens(*counts: int | None) -> str:
    known = [count for count in counts if count is not None]
    return f"{sum(known):,}" if known else "—"


def _print_cost(session_file: Path) -> None:
    """The whole chat's calls, tokens and cost, in total and by model."""
    live = usage_mod.totals(session_file)
    if live.calls == 0:
        msgs.say(msgs.COST_NONE)
        return
    msgs.say(msgs.COST_TOTAL, calls=msgs.plural(live.calls, "call"), cost=_cost_text(live))
    msgs.say(msgs.COST_TOKENS, input=_tokens(live.input_tokens), cache_read=_tokens(live.cache_read_tokens),
             cache_write=_tokens(live.cache_write_tokens), output=_tokens(live.output_tokens),
             reasoning=_tokens(live.reasoning_tokens))
    for model, tally in live.by_model.items():
        msgs.say(msgs.COST_MODEL, model=model, calls=msgs.plural(tally.calls, "call"),
                 tokens=_tokens(tally.input_tokens, tally.output_tokens), cost=_cost_text(tally))


def _holds_chat(window) -> bool:
    """Whether ``window`` is one with a conversation other than the main
    one: the demo and a benchmark's have none."""
    return isinstance(window, SubagentWindow) and not window.benchmark


def _cmd_stats(arg: str, state: ReplState | None, cfg: Config, window=None) -> str | None:
    """The box the REPL prints when it ends, for this run so far, then the
    whole chat's cost and the messages in context. Outside the REPL, the cost
    alone: the box and the messages are the REPL's."""
    if state is None:
        _print_cost(cfg.session_file)
        return None
    messages = state.messages
    if _holds_chat(window):
        messages = window.messages
        if window.config is None:
            msgs.say(msgs.COST_NONE)
        else:
            session_summary.print_box(window.config.session_file, state.started)
            _print_cost(window.config.session_file)
    else:
        from . import repl  # repl loads this module's table

        session_summary.print_box(cfg.session_file, state.started, resume=repl.resume_command(cfg, state))
        _print_cost(cfg.session_file)
    msgs.say(msgs.TURNS_COUNT, messages=msgs.plural(len(messages), "message"))
    return None


def _answer(arg: str, state: ReplState, window, usage: msgs.Message,
            missing: msgs.Message) -> tuple[int, str] | None:
    messages = window.messages if _holds_chat(window) else state.messages
    arg = arg.strip() or "1"
    try:
        n = int(arg) if arg.isdecimal() else 0
    except ValueError:
        n = 0
    if n < 1:
        msgs.say(usage)
        return None
    answers = [text for m in messages if m.get("role") == "assistant"
               if (text := resume_view.content_text(history_record.said(m))).strip()]
    if len(answers) < n:
        msgs.say(missing, n=n)
        return None
    return n, answers[-n].strip("\n") + "\n"


def _cmd_copy(arg: str, state: ReplState, cfg: Config, window=None) -> Outcome:
    """Copy the answer as the model wrote it: no wrapping, marks or padding."""
    answer = _answer(arg, state, window, msgs.COPY_USAGE, msgs.COPY_NOTHING)
    return None if answer is None else _copy(*answer)


async def _copy(n: int, text: str) -> None:
    try:
        await clipboard.copy(text)
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        msgs.say(msgs.FAILED, error=e)
        return
    msgs.say(msgs.COPY_DONE, n=n, chars=f"{len(text):,}")


async def _view_answer(argv: list[str], text: str) -> None:
    try:
        with tempfile.NamedTemporaryFile(
            "w", suffix=".md", delete_on_close=False, encoding="utf-8", dir=paths.tmp_dir(),
        ) as fh:
            fh.write(text)
            fh.close()
            await screen.InputEditor.run([*argv, fh.name])
    except (OSError, ValueError) as e:
        msgs.say(msgs.FAILED, error=e)


def _cmd_view(arg: str, state: ReplState | None, cfg: Config, window=None) -> Outcome:
    if state is None or state.windows is None:
        msgs.say(msgs.VIEW_NEEDS_SCREEN)
        return None
    answer = _answer(arg, state, window, msgs.VIEW_USAGE, msgs.VIEW_NOTHING)
    if answer is None:
        return None
    try:
        argv = exline.editor_argv()
    except (OSError, ValueError) as e:
        msgs.say(msgs.FAILED, error=e)
        return None
    return _view_answer(argv, answer[1])


def _cmd_new(arg: str, state: ReplState, cfg: Config) -> str | None:
    """Start over in a new chat: the one this was is left as it is, whole,
    and js starts again in a new chat of its kind in the same project. A
    session_start handler's would do so without end."""
    if (call := events.current_call()) is not None and call.emission.event == "session_start":
        return msgs.EVENT_HANDLER_COMMAND_UNSUPPORTED.said(value="new")
    state.messages, state.left_out = [], None
    task_jobs.forget(runtime.T.STOCK_CONTEXT.task_owner)
    compaction.history_rewritten(runtime.T.STOCK_CONTEXT)
    close_terminal_sessions(runtime.T.STOCK_CONTEXT)
    if cfg.session_file == Path(os.devnull):
        runtime.T.STOCK_CONTEXT.unsaved_surfaces.clear()
        msgs.say(msgs.WIPE_NOTHING)
        return None
    left, fresh = start_new_chat(state, cfg)
    session_store.write_latest(cfg.agent_dir, fresh)
    msgs.say(msgs.WIPE_DONE, left=session_store.display_name(left), fresh=session_store.display_name(fresh))
    return None


def start_new_chat(state: ReplState, cfg: Config) -> tuple[Path, Path]:
    """Leave this saved chat as it is and end the REPL, js starting again in
    a new chat of its kind in the same project, on its agent, with this run's
    options (-m, --extra, --preset, ...: `command_line.run_option_words`);
    the chat left and the new one."""
    left = Path(cfg.session_file)
    kind = session_store.chat_kind(session_store.chat_label(left)) if not session_store.is_subagent(left) else None
    fresh = session_store.claim(session_store.folder_for_chat(left), kind or "repl")
    active = jail.active()
    state.switch_session = session_picker.SessionTarget(
        path=fresh, cwd=str(active.root) if active is not None else os.getcwd(), agent=cfg.agent_id,
        jailed=active is not None, options=tuple(command_line.run_option_words(command_line.INVOKED)))
    state.running = False
    return left, fresh


def _cmd_rewind(arg: str, state: ReplState, cfg: Config, window=None) -> str | None:
    """Move the chat back before the user's Nth-last message, or before the
    last tool call. An `on` handler's waits for the turn it runs in."""
    word = arg.strip().lower() or "1"
    if word != "tool" and not (word.isdecimal() and int(word)):
        return msgs.USAGE.said(usage="/rewind [N | tool]")
    back = None if word == "tool" else int(word)
    if window is not None:
        return window.rewind(back) if isinstance(window, SubagentWindow) else msgs.REWIND_NO_CHAT.said()
    if state.turns is not None:
        state.turns.rewind(back, typed=events.current_call() is None)
        return None
    try:
        removed, line = conversation.rewind(cfg, state.messages, runtime.T.STOCK_CONTEXT, back)
    except (OSError, ValueError) as exc:
        return msgs.of_error(exc)
    conversation.say_rewound(back, removed, line)
    return None


def _compact_options(arg: str, state: ReplState) -> tuple[str | None, str, bool] | None:
    """Model, focus and force. The model flag goes first because focus is free text."""
    model, focus = None, arg.strip()
    tokens = arg.split(maxsplit=2)
    if tokens and tokens[0] in ("-m", "--model"):
        if len(tokens) < 2:
            return None
        model, focus = tokens[1], tokens[2].strip() if len(tokens) > 2 else ""
    forced = focus == "up to here"
    return model, "" if forced else focus, forced


def sets_auto(arg: str) -> bool:
    """Whether /compact's ``arg`` is `auto` and what follows it: a setting,
    not a compaction, so it runs in any window and while a turn runs."""
    return jsrc_line.first_word(arg)[0] == "auto"


def _compact_auto(value: str, state: ReplState, cfg: Config) -> str | None:
    """`/compact auto on|off` sets COMPACTION_AUTO."""
    value = value.lower()
    if value not in ("on", "off"):
        return msgs.USAGE.said(usage="/compact auto on|off")
    return repl_settings_commands.apply_settings_result(
        setcmd.apply_set(state.settings, "COMPACTION_AUTO", value), state, cfg)


def _cmd_compact(arg: str, state: ReplState, cfg: Config, window=None) -> Outcome:
    if sets_auto(arg):
        return _compact_auto(jsrc_line.first_word(arg)[1], state, cfg)
    options = _compact_options(arg, state)
    if options is None:
        return msgs.USAGE.said(usage="/compact [-m model] [focus] | auto on|off")
    if events.current_call() is None:  # typed: a handler asks a limited login nothing
        model_roles.limited.clear()
    if window is None:
        return _compact(state, cfg, *options)
    if not isinstance(window, SubagentWindow):
        return msgs.WINDOW_COMPACT_NO_CHAT.said()
    return window.compact(*options)


async def _compact(state: ReplState, cfg: Config, model: str | None, focus: str, forced: bool) -> str | None:
    try:
        compact_cfg = state.config_for_turn(state.config_now(cfg))
        with output.using_sink(output.sink_of(state.telemetry)):
            await conversation.compact_and_say(compact_cfg, state.system, state.messages, model=model, focus=focus,
                                               forced=forced, **compaction.compact_hooks(state, compact_cfg))
    except snippets.SnippetError:
        raise
    except Exception as e:  # noqa: BLE001
        return msgs.COMPACTION_FAILED.said(error=network_display.error_text(e))
    return None


def _append_closing_note(cfg: Config, state: ReplState, reminder: str) -> None:
    """Fold a closing note into the conversation without breaking role alternation.

    After a completed turn the note is simply the next user message. When the last
    message is already a user turn it is rewritten to carry the note instead, since
    two user messages in a row are rejected outright by some providers and silently
    mangled by chat templates that assume alternation."""
    messages = state.messages
    if not messages or messages[-1].get("role") != "user":
        message = history_record.js_message(reminder)
        messages.append(message)
        M.append_message(cfg.session_file, message)
        return

    content = messages[-1].get("content")
    if isinstance(content, str):
        content = f"{content}\n\n{reminder}"
    elif isinstance(content, list):
        content = [*content, {"type": "text", "text": reminder}]
    else:
        content = reminder
    messages[-1] = {**messages[-1], "content": content}
    M.replace_last_message(cfg.session_file, messages)


def _cmd_quit(arg: str, state: ReplState, cfg: Config) -> str | None:
    if arg:
        # Recorded as a user message so the next turn actually sees it. It is
        # appended to the previous user message rather than added as a second
        # one: providers with strict role alternation reject back-to-back user
        # turns, and chat templates that tolerate it silently degrade.
        reminder = f'<js-reminder>User closed the client with the message: {arg}</js-reminder>'
        _append_closing_note(cfg, state, reminder)
    state.running = False
    return None
