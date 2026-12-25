"""The REPL's side of the command table (`js.commands`): the dispatcher every
typed command, rc line, /load line, `on` handler and ex command goes through,
/help, /load, aliases and the startup run of the jsrc files."""

from __future__ import annotations

import contextlib
import contextvars
import copy
import inspect
import io
import itertools
import re
import textwrap
from collections.abc import Callable, Coroutine, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import (
    commands,
    events,
    fset as _fset,
    jsrc_line,
    messages as msgs,
    owning_loop,
    prompt_commands,
    repl_session_commands,
    repl_settings_commands,
    repl_shell_commands,
    repl_state,
    repl_window_commands,
    setcmd,
    setting_choices,
    setting_layers,
    settings,
    settings_file,
    skills,
    text_layout,
)
from .commands import COMMANDS, Command
from .config import Config
from .repl_state import Outcome, ReplState

_MAX_ALIAS_DEPTH = 16


def _cmd_alias(arg: str, state: ReplState, cfg: Config) -> str | None:
    """`alias` lists, `alias name` shows, `alias name command` defines,
    `alias -name` removes. `$*` in the body is the alias's arguments; a body
    without `$*` gets them appended."""
    aliases = state.aliases
    parts = arg.split(maxsplit=1)
    if not parts:
        for name, body in aliases.items():
            msgs.say(msgs.ALIAS_ROW, name=name, body=body)
        if not aliases:
            msgs.say(msgs.NO_ALIASES)
        return None
    name = parts[0].lower().lstrip("/")
    if name.startswith("-") and len(name) > 1:
        if aliases.pop(name[1:], None) is None:
            return msgs.NO_ALIAS.said(name=name[1:])
        return None
    if len(parts) == 1:
        if name not in aliases:
            return msgs.NO_ALIAS.said(name=name)
        msgs.say(msgs.ALIAS_ROW, name=name, body=aliases[name])
        return None
    if name in COMMANDS:
        return msgs.ALIAS_IS_COMMAND.said(name=name)
    aliases[name] = parts[1].strip()
    msgs.say(msgs.ALIAS_ROW, name=name, body=aliases[name])
    return None


def _cmd_load(arg: str, state: ReplState, cfg: Config) -> Outcome:
    """Run each line of a file through the command table, in order. The first
    error stops the file and names the line."""
    stack = state.load_stack
    base = stack[-1].parent if stack else Path(getattr(cfg, "project_dir", None) or Path.cwd())
    path, error = setcmd.load_path(arg, base, stack)
    if error:
        return error
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError) as e:
        return msgs.LOAD_UNREADABLE.said(path=path, error=f"{type(e).__name__}: {e}")
    return _run_loaded((*stack, path), jsrc_line.commands_in(text), state, cfg)


def _run_loaded(stack: tuple[Path, ...], lines: Iterator[tuple[int, str]], state: ReplState, cfg: Config) -> Outcome:
    """Run the numbered ``lines`` of the last file of ``stack``. What follows
    a line with a slow part is run by the coroutine returned, after it."""
    path = stack[-1]
    outer, state.load_stack = state.load_stack, stack
    try:
        for lineno, raw in lines:
            outcome = _run_script_line(raw, state, cfg)
            if inspect.iscoroutine(outcome):
                return _load_after(outcome, lineno, stack, lines, state, cfg)
            if outcome:
                return msgs.SCRIPT_LINE_FAILED.said(path=path, lineno=lineno, error=outcome)
    finally:
        state.load_stack = outer
    msgs.say(msgs.LOADED, path=path)
    return None


async def _load_after(slow: Coroutine, lineno: int, stack: tuple[Path, ...], lines: Iterator[tuple[int, str]],
                      state: ReplState, cfg: Config) -> str | None:
    if error := await slow:
        return msgs.SCRIPT_LINE_FAILED.said(path=stack[-1], lineno=lineno, error=error)
    return await finished(_run_loaded(stack, lines, state, state.config_now(cfg)))


def _say_help(key: str, doc: str, choices: setting_choices.Choices | None, listing: list[str]) -> None:
    """A /help entry: its name, its help text, then what it takes, read
    from where the choices are defined (`js.setting_choices`)."""
    msgs.say(msgs.HELP_SETTING, key=key)
    for line in textwrap.wrap(doc, 72):
        msgs.say(msgs.HELP_SETTING_LINE, text=line)
    if not listing:
        return
    if choices is not None and choices.source:
        # Each line of the listing names what it lists (`choices:`, `takes:`);
        # a heading says only where the choices come from.
        heading = msgs.HELP_CHOICES_FROM.said(source=choices.source)
        for line in textwrap.wrap(heading.words(), 72, break_on_hyphens=False, break_long_words=False):
            msgs.say(msgs.HELP_SETTING_LINE, text=line)
    for line in listing:
        msgs.say(msgs.HELP_SETTING_LINE, text=line)


def _help_set(name: str) -> str | None:
    """`/help set NAME`: the setting's help text, its `_NAME` comment in
    `defaults/settings.json`, its place there, and what it takes."""
    if not name:
        return msgs.USAGE.said(usage="/help set NAME")
    spec = settings.spec_for(name)
    if spec is None:
        return msgs.UNKNOWN_SETTING.said(key=name)
    _say_help(spec.key.upper(), spec.doc, setting_choices.for_setting(spec.key),
              setting_choices.setting_listing(spec.key, width=72))
    if spec.tab:
        msgs.say(msgs.HELP_SETTING_LINE, text=msgs.HELP_SETTING_PLACE.words(tab=spec.tab, section=spec.section))
    return None


def _help_fset(name: str) -> str | None:
    """`/help fset NAME`: the /fset entry's help text, from `defaults/etc/help/fset.txt`."""
    if not name:
        return msgs.USAGE.said(usage="/help fset NAME")
    key = _fset.name_for(name) or name.upper()
    doc = settings.read_help(settings.FSET_HELP_FILE).get(key)
    if doc is None:
        return msgs.FSET_UNKNOWN.said(name=name)
    _say_help(key, doc, setting_choices.for_fset(key), setting_choices.fset_listing(key, width=72))
    return None


def _help_on() -> None:
    """`/help on`: the command's help text, and what `on ^EVENT` keeps back."""
    command, printed = COMMANDS["on"], msgs.ON_KEEPS_BACK
    _say_help(f"/{command.usage}", command.doc.words(), None, [
        *(line for said in (msgs.HELP_ON_PATTERN, msgs.HELP_ON_BLOCK, msgs.HELP_ON)
          for line in textwrap.wrap(said.words(), 72)),
        *(msgs.HELP_ON_EVENT.words(event=event, output=words) for event, words in printed.items()),
        *textwrap.wrap(msgs.HELP_ON_NOTHING.words(
            events=", ".join(event for event in events.CANONICAL_EVENT_NAMES if event not in printed)), 72)])


def help_topic(arg: str, state: ReplState) -> tuple[bool, str | None]:
    """/help's topics that are more than one command's help: whether ``arg``
    is one, and what it was refused with."""
    topic, _, rest = arg.strip().partition(" ")
    if topic.lower() == "set":
        return True, _help_set(rest.strip())
    if topic.lower() == "fset":
        return True, _help_fset(rest.strip())
    if topic.lower() == "on":
        return True, _help_on()
    if topic.lower() == "window":
        repl_window_commands.say_lines(repl_window_commands.key_lines(repl_window_commands.keymap_of(state)))
        return True, None
    return False, None


def _cmd_help(arg: str, state: ReplState, cfg: Config) -> Outcome:
    known, refused = help_topic(arg, state)
    if known:
        return refused
    if name := arg.strip().lower().lstrip("/"):
        return (run_command(f"{name} --help", state, cfg)[1] if name in COMMANDS
                else msgs.UNKNOWN_COMMAND.said(verb=name))
    groups: dict[msgs.Message, list[tuple[str, msgs.Said]]] = {}
    for command in COMMANDS.values():
        if command.in_repl:
            groups.setdefault(command.group, []).append((f"/{command.usage}", command.doc.said()))
    sections = list(groups.items())
    sections.append((msgs.HELP_GROUP_ALIASES, [(f"/{name}", msgs.HELP_ALIAS.said(body=body))
                                               for name, body in sorted(state.aliases.items())]))
    sections.append((msgs.HELP_GROUP_COMMAND_FILES, [
        (f"/{name}", msgs.HELP_PROMPT_COMMAND.said(path=command.path, description=command.description))
        for name, command in sorted(prompt_commands.discover(Path.cwd()).items())
        if name not in COMMANDS and name not in state.aliases]))
    sections.append((msgs.HELP_GROUP_PROMPT, [("@path/to/file", msgs.HELP_ATTACH.said()),
                                              ("exit", msgs.HELP_EXIT.said())]))
    sections = [(heading, rows) for heading, rows in sections if rows]
    columns = max(9, text_layout.terminal_width() - 1)
    # Two columns, two spaces apart: the row's own one and one more here, so
    # the longest usage does not run into its text.
    width = min(max(text_layout.cells(usage) for _heading, rows in sections for usage, _doc in rows),
                (columns - 4) // 2)
    for number, (heading, rows) in enumerate(sections):
        if number:
            msgs.say(msgs.HELP_GROUP_LINE, text="")
        for line in text_layout.wrap_words(heading.words(), columns).splitlines():
            msgs.say(msgs.HELP_GROUP_LINE, text=line)
        for usage, doc in rows:
            usages = text_layout.wrap_words(usage, width).splitlines()
            docs = text_layout.wrap_words(msgs.words_of(doc), columns - width - 4).splitlines()
            for label, text in itertools.zip_longest(usages, docs, fillvalue=""):
                msgs.say(msgs.HELP_ROW, usage=label + " " * (width + 1 - text_layout.cells(label)), doc=text)
    return None


def standalone(line: str) -> Command | None:
    """The command ``line`` runs when it stands alone (`Command.stands_alone`);
    None for any other line."""
    parsed = jsrc_line.split_command(line)
    command = COMMANDS.get(parsed[0]) if parsed is not None else None
    return command if command is not None and command.stands_alone else None


def waits_for_turn(command: Command, arg: str) -> bool:
    """Whether ``command`` with ``arg`` is refused while a turn runs: a
    `turn_state` command, but for `/compact auto on|off`, which sets a setting,
    and /sessions with no picker."""
    if command is COMMANDS["compact"]:
        return not repl_session_commands.sets_auto(arg)
    if command is COMMANDS["sessions"]:
        return repl_session_commands.opens_picker(arg)
    return command.turn_state


async def finished(outcome: Outcome) -> str | None:
    """What a command returned, its slow part waited for."""
    return await outcome if inspect.iscoroutine(outcome) else outcome


def finished_here(outcome: Outcome) -> str | None:
    """`finished` for a caller that cannot await: a jsrc line, an `on` handler.
    The slow part runs on a loop of its own while this thread waits."""
    if not inspect.iscoroutine(outcome):
        return outcome
    with ThreadPoolExecutor(max_workers=1) as thread:
        return thread.submit(contextvars.copy_context().run, owning_loop.run_owning_loop, outcome).result()


def _turn_running(state: ReplState) -> bool:
    return state.turns is not None and state.turns.holds_chat()


async def _unless_a_turn_runs(verb: str, slow: Coroutine, state: ReplState) -> str | None:
    """``slow``, the slow part of a `turn_state` command, refused when a turn
    started while it waited for the command before it."""
    if _turn_running(state):
        slow.close()
        return msgs.TURN_RUNNING.said(command=f"/{verb}")
    return await slow


async def _later(run: Callable[..., Outcome], arg: str, state: ReplState, cfg: Config) -> str | None:
    return await finished(run(arg, state, state.config_now(cfg)))


async def _after_the_turns(slow: Coroutine, state: ReplState) -> str | None:
    """``slow``, of a handler's `turn_state` command, once no turn runs."""
    try:
        await state.turns.sup.ended("turn")
        return await slow if state.running else None
    finally:
        slow.close()


def run_command(line: str, state: ReplState, cfg: Config, depth: int = 0, *,
                window=None) -> tuple[bool, Outcome]:
    """Dispatch one command line (leading `/` optional) through COMMANDS and
    aliases. Returns ``(handled, outcome)``; ``handled`` is False for a verb that
    is neither."""
    parsed = jsrc_line.split_command(line)
    if parsed is None:
        return True, None
    verb, arg = parsed
    command = COMMANDS.get(verb)
    if command is None:
        body = state.aliases.get(verb)
        if body is None:
            return False, None
        if depth >= _MAX_ALIAS_DEPTH:
            return True, msgs.ALIAS_TOO_DEEP.said(name=verb, max=_MAX_ALIAS_DEPTH)
        # The body's $NAMEs expand once; the typed arguments never do.
        body = setcmd.expand_line(body, state.settings)
        expanded = body.replace("$*", arg) if "$*" in body else f"{body} {arg}".strip()
        handled, outcome = run_command(expanded, state, cfg, depth + 1, window=window)
        return True, outcome if handled else msgs.ALIAS_UNKNOWN_COMMAND.said(name=verb, verb=expanded.split()[0])
    if not command.in_repl:
        return True, command.why.said(name=verb)
    if commands.asks_help(arg.split()) and not command.in_shell:
        for text in commands.help_lines(verb):
            msgs.say(msgs.HELP_GROUP_LINE, text=text)
        return True, None
    words = arg.split()
    if command.repl is None or (command.in_shell and (
            commands.asks_help(words) if command.takes_text else any(word.startswith("-") for word in words))):
        # The shell's words, so the shell's code.
        return True, repl_shell_commands.run(verb, arg, state, cfg, window)
    run = command.handler()
    if window is not None and command.in_window:
        return True, run(arg, state, cfg, window)
    if not waits_for_turn(command, arg):
        return True, run(arg, state, cfg)
    running, handler = _turn_running(state), state.turns is not None and events.current_call() is not None
    if running and not handler:
        return True, msgs.TURN_RUNNING.said(command=f"/{verb}")
    outcome = _later(run, arg, state, cfg) if running else run(arg, state, cfg)
    if not inspect.iscoroutine(outcome):
        return True, outcome
    if not handler:
        return True, _unless_a_turn_runs(verb, outcome, state)
    # The turn whose event it answers and the lines sent before it have the chat
    # first; what is sent after it waits for it.
    state.turns.run_command(say_when_finished(_after_the_turns(outcome, state)), main=True)
    return True, None


def _run_script_line(line: str, state: ReplState, cfg: Config) -> Outcome:
    """One line from a file of commands, its $NAMEs expanded once: an
    unknown verb is an error. In the startup run of the jsrc files a
    setting's short name is that setting, as config load read it: `model X`
    is `set MODEL X`, not the /model command, except `model list` and
    `model refresh`, which are."""
    line = setcmd.expand_line(line, state.settings)
    parsed = jsrc_line.split_command(line)
    if (state.rc_replay and parsed is not None and settings.alias_spec(parsed[0]) is not None
            and not setcmd.model_subcommand(*parsed)):
        line = f"set {parsed[0]} {parsed[1]}"
    handled, outcome = run_command(line, state, cfg)
    if not handled:
        return msgs.UNKNOWN_COMMAND.said(verb=jsrc_line.split_command(line)[0])
    return outcome


def _say_error(error: str | None) -> None:
    if isinstance(error, msgs.Said):
        msgs.say_said(error)
    elif error:
        msgs.say(msgs.COMMAND_REFUSED, error=error)


async def say_when_finished(slow: Coroutine) -> None:
    _say_error(await slow)


def handle_command(line: str, state: ReplState, cfg: Config, *, window=None) -> bool | Coroutine:
    """Run ``line`` if it is a command: False when it is none, True once it
    has run, or the coroutine that ends it when it has a slow part."""
    if line in repl_state.QUIT_WORDS:
        state.running = False
        return True
    if not line.startswith("/") or is_skill_invocation(line):
        return False
    handled, outcome = run_command(line, state, cfg, window=window)
    if inspect.iscoroutine(outcome):
        return say_when_finished(outcome)
    if not handled and is_unknown_command(line):
        handled, outcome = True, msgs.UNKNOWN_SLASH_COMMAND.said(verb=line.split(maxsplit=1)[0])
    _say_error(outcome)
    return handled


# A slash word shaped like a command name. Anything else after the `/`
# (`/usr/bin/python is broken`, `/README.md`, `//text`) is prose for the model.
_COMMAND_WORD = re.compile(r"/[A-Za-z][A-Za-z0-9_-]*")


def is_unknown_command(line: str) -> bool:
    """`line` names a command that is not in the table, not an alias and not
    a markdown command."""
    word = line.split(maxsplit=1)[0]
    return (_COMMAND_WORD.fullmatch(word) is not None
            and prompt_commands.expand(line, prompt_commands.discover(Path.cwd())) is None)


def is_skill_invocation(line: str) -> bool:
    """An invocation with a skill name is a turn carrying that skill."""
    match = skills.match_user_invocation(line)
    return match is not None and match.group(1) is not None


def run_rc_commands(state: ReplState, cfg: Config, paths: list[Path]) -> list[str]:
    """Lay each settings file among ``paths`` over the settings, and run each
    jsrc file a line at a time, in order, through the same line
    runner `/load` uses (`_run_script_line`), its settings and its commands
    together: a `load` in it is `/load`, so a loaded file stops at its first
    error and so does every loaded file containing it; the jsrc itself goes
    on past an error. A relative `load` resolves against the jsrc's
    directory. The run starts from the stock settings and no /fset entries,
    as config load did; each setting it leaves different from what config
    load found takes its value in the live settings, under the env and CLI
    layers, and what the session put on top of the jsrc layer stays. Output
    is dropped; the errors come back for the banner."""

    errors: list[str] = []
    live = state.settings
    found = setting_layers.collect_again(paths)
    layer = settings.seed_defaults()
    _fset.reset()
    state.settings = layer
    state.rc_replay = True
    try:
        for path in paths:
            if not path.exists():
                continue
            if settings_file.is_settings_file(path):
                # A settings file holds no commands: its settings lie under the jsrc beside it.
                with setting_layers.one_layer(layer):
                    settings_file.apply_file(path, layer, errors)
                continue
            try:
                text = path.read_text(encoding="utf-8-sig")
            except (OSError, UnicodeError):
                continue
            state.load_stack = (path.resolve(strict=False),)
            state.rc_baseline = copy.deepcopy(state.settings)
            try:
                with setting_layers.one_layer(layer):
                    for lineno, raw in jsrc_line.commands_in(text):
                        with contextlib.redirect_stdout(io.StringIO()):
                            error = finished_here(_run_script_line(raw, state, cfg))
                        if error:
                            errors.append(msgs.SCRIPT_LINE_FAILED.said(path=path, lineno=lineno, error=error))
            finally:
                state.load_stack = ()
    finally:
        state.settings = live
        state.rc_replay = False
        state.rc_baseline = None
    if isinstance(live, dict):
        ran = setting_layers.over_jsrc_layer(paths, layer)
        changed: list[str] = []
        for spec in settings.REGISTRY:
            value = ran.get(spec.key)
            if found.get(spec.key) != value:
                live[spec.key] = copy.deepcopy(value)
                changed.append(spec.key)
        # The model, provider and the rest of the state follow only what the
        # run changed: the flags and the resumed session stay over the jsrc.
        repl_settings_commands.apply_reloaded(
            setcmd.CommandResult(handled=True, changed=bool(changed), changed_keys=changed), state, cfg)
        msgs.set_banner(str(settings.knob(live, "BANNER")))
    return errors
