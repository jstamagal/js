"""The `js` command line: a command (`js.commands`) when the first argument
names one; else parse it, settle the run's setup, and run the mode it names:
a listing, --bench, --compact, --commit, a -p run (`js.prompt_run`), or the
REPL (`js.repl`)."""

from __future__ import annotations

import argparse
import contextlib
import os
import re
import sys
from collections.abc import Iterable
from dataclasses import dataclass, replace
from pathlib import Path

from . import (
    agent_lock,
    attach,
    command_line,
    commands,
    compaction,
    display as display_mod,
    dotenv,
    endpoint_uri,
    headless,
    home as _home,
    jail as _jail,
    listings,
    loop_controller,
    memory as M,
    messages as msgs,
    model_metadata,
    network_display,
    paths as _paths,
    persona as P,
    prompt_run,
    run_assembly,
    run_cap,
    runtime,
    sampling as sampling_mod,
    session_catalog,
    session_store,
    session_text,
    setting_values,
    settings,
    snippets,
)
from .cli_options import RunOptions, current, invocation
from .config import (
    InvocationSources,
    _preset_config_paths,
    derive_session_name,
    resolve_agent_id,
    resolve_session_file,
    run_settings,
    set_invocation,
    validate_agent_id,
)
from .home_cli import configure_home
from .loading import load
from .tool_binaries import resolve_binary


def _latest_session_name(agent_id: str, *, named: bool) -> str | None:
    """The most recently started session file for *agent_id*, or None when there is none.
    When that one was opened and left empty, the newest with messages in it.
    A run that is given the agent (``named``) gets only a chat that is still
    with it: any other would go on as that agent.

    A recorded session that no longer exists is treated as absent rather
    than resurrected, so --last never creates an empty session."""
    latest = session_store.read_latest(_paths.agent_cache_dir(agent_id))
    if latest is None:
        return None

    def its(chat: Path) -> bool:
        last = session_catalog.last_agent(chat)
        return last == agent_id or not named and (session_catalog.first_metadata(chat) or {}).get("agent") == agent_id

    theirs = named and not its(latest)
    if session_text.current(latest).count and not theirs:
        return str(latest)
    chats = sorted(_paths.sessions_root().glob("*/*/session.jsonl"), key=lambda chat: chat.stat().st_mtime, reverse=True)
    return next((str(chat) for chat in chats if session_text.current(chat).count and its(chat)),
                None if theirs else str(latest))


def _exchanges_are_the_prompt(args: argparse.Namespace, agent: str | None,
                              sources: InvocationSources) -> bool:
    """Whether a run with no -p runs the agent's NN-user.md / NN-agent.md
    exchanges as a one-shot: the agent has them and the session is fresh,
    so they are what the run sends."""
    try:
        cfg = run_assembly.from_env(None, save_session=False, sources=sources,
                                    agent_id=agent or run_assembly.session_agent(args.session))
        spec = P.load_configured_prompt_spec(cfg, expand=False)
    except (FileNotFoundError, ValueError):
        # The REPL path reports the error.
        return False
    if not spec.exchanges:
        return False
    name = args.session if args.session is not None else os.environ.get("JS_SESSION")
    if name is None:
        return True
    try:
        session_file = resolve_session_file(cfg.sessions_dir, name, start=cfg.project_dir)
    except ValueError:
        # No such session yet: the run starts it.
        return True
    return not M.load_replay_messages(session_file)


def _invocation_agent(args: argparse.Namespace, sources: InvocationSources) -> str:
    """The agent this invocation runs: --agent, --commit, then the `DEFAULT_AGENT`
    setting, resolved as `from_env` resolves it."""
    from . import commit_cli

    return resolve_agent_id(
        args.agent or (commit_cli.AGENT if args.commit else None), sources=sources)


def run_options(args: argparse.Namespace) -> RunOptions:
    """The prompt and tool options the parsed command line gives a run.
    --bare is the slim agent with no env file, skills or MCP, so it sets
    ``args.agent``."""
    if args.bare:
        args.agent = 'slim'
    return RunOptions(
        system_prompt_file=args.system_prompt_file, system_prompt=args.system_prompt,
        append_system_prompt=tuple(args.append_system_prompt), you_are=args.you_are,
        no_env=args.no_env or args.bare, chat=args.chat, agent=args.agent,
        no_agents_md=args.no_agents_md, no_skills=args.no_skills or args.bare,
        no_mcp=args.no_mcp or args.bare, no_tools=args.no_tools, tools=args.tools,
        pi=args.pi, pi_strict=args.pi_strict,
    )


def run_environment(args: argparse.Namespace) -> None:
    """The environment variables the parsed command line sets for what the
    run starts, its prompt's directives included: --im-a-pussy turns inline
    code off through the setting's env var, and -i drops envctx's
    recent_shell block."""
    if args.im_a_pussy:
        os.environ["JS_INLINE_CODE"] = "0"
    if args.no_shell_history:
        os.environ["ENVCTX_HIST"] = "0"


def enter_run_directory(cd: str | None) -> int | None:
    """The directory a run works in: unset env names filled from .env, the
    run's directory (DIR under -C) upward, then ~/.js/etc/auth/.env, the real
    environment always winning; then under -C the jail, entered and made the
    working directory. Under -C, DIR's own .env fills only the environment of
    the jailed commands (`dotenv.load`). An exit code when the jail cannot
    be entered."""
    # `just run` already loads .env via the justfile's dotenv-load; this gives
    # a bare `js` on PATH the same keys. Every setting source is loaded before
    # the jail below is checked and built.
    dotenv.load(Path(cd).expanduser() if cd else None, jailed=bool(cd))
    loop_controller.clear_session_env()
    if not cd:
        return None
    # -C is the jail: every tool that starts a process runs under
    # bubblewrap, and the file tools stay inside DIR and the bound paths.
    # The self-test builds the jail this run uses: its JAIL_BIND and JAIL_HIDE.
    try:
        jail_settings = run_settings(Path(cd).expanduser())
    except ValueError as exc:
        msgs.warn(msgs.FAILED, error=exc)
        return 2
    try:
        jailed = _jail.enter(Path(cd).expanduser(),
                             setting=settings.knob(jail_settings, "JAIL_BIND") or (),
                             hide=settings.knob(jail_settings, "JAIL_HIDE"))
    except _jail.JailError as exc:
        msgs.warn(msgs.JAIL_REFUSED, error=exc)
        return 2
    os.chdir(jailed.root)
    # STOCK_CONTEXT is built at import (before this chdir), so its cwd is
    # stale; rebind it so -p/REPL turns (which fall back to it) run in DIR.
    runtime.T.STOCK_CONTEXT.cwd = Path.cwd()
    return None


def invocation_sources(args: argparse.Namespace) -> InvocationSources:
    """What the parsed command line adds to settings: --debug as a setting, its
    --extra values, its --preset names split at commas, and its
    --no-*-config switches."""
    return InvocationSources(
        extras=(*(("DEBUG=true",) if args.debug else ()), *args.extras),
        presets=tuple(name for spec in args.presets for name in spec.split(",") if name.strip()),
        ignore_local_config=args.no_local_config,
        ignore_global_config=args.no_global_config,
    )


# What this run read from its stdin, which a repeat of the run reads in turn;
# None when it read nothing from it.
_stdin_read: bytes | None = None


def _read_stdin() -> bytes:
    global _stdin_read
    _stdin_read = sys.stdin.buffer.read()
    return _stdin_read


def _read_stdin_if_piped() -> str:
    """The text piped in, "" from a terminal or a closed stdin. Bytes that are
    not text in stdin's encoding read as U+FFFD."""
    if sys.stdin.isatty():
        return ""
    try:
        return _read_stdin().decode(sys.stdin.encoding, "replace")
    except (OSError, ValueError):
        return ""


def _with_piped(prompt: str) -> str:
    """``prompt`` with the text piped in after it."""
    piped = _read_stdin_if_piped().strip()
    return f"{prompt.rstrip()}\n\n{piped}" if piped else prompt


# The command-line flags that set a setting: (args attribute, setting). Each
# reaches every run path as an --extra, which also records it as a flag value
# that a saved login's defaults never replace (js.login_defaults).
SETTING_FLAGS: tuple[tuple[str, str], ...] = (
    ("reasoning", "EFFORT"),
    ("max_out", "OUTPUT_TOKENS_MAX"),
    ("template_kwargs", "TEMPLATE_KWARGS"),
    *((field, field.upper()) for field in sampling_mod.SAMPLING_FIELDS),
)


def _setting_flag_extras(args: argparse.Namespace) -> tuple[list[str], int | None]:
    """The --extra entries for the `SETTING_FLAGS` ``args`` sets, and an exit
    code when one of them is not a value its setting takes. ``args`` keeps
    each value as checked here, once for every mode."""
    extras: list[str] = []
    for attr, key in SETTING_FLAGS:
        value = getattr(args, attr, None)
        if value is None:
            continue
        checked, error = setting_values.coerce_value(settings.SPEC_BY_KEY[key], str(value))
        if error is not None:
            msgs.warn(msgs.BAD_FLAG_VALUE, flag="--" + attr.replace("_", "-"), value=value, error=error)
            return [], 2
        setattr(args, attr, checked)
        extras.append(f"{key}={value}")
    return extras, None


def _run_compact_offline(session: str, *, agent: str | None = None, focus: str = "",
                         sources: InvocationSources = InvocationSources(),
                         model: str | None = None) -> int:
    """Compact the chat as its own run would, on the model it last ran on;
    ``model`` is the one that writes the summary."""
    from . import run_opening

    try:
        opened = run_opening.open_run(session, sources, run_assembly.COMPACT, save=False, agent_id=agent)
        for notice in opened.notices:
            if notice.message is not msgs.RESUMED_MODEL:
                msgs.say_said(notice, file=sys.stderr, flush=True)
        emit, skipped = compaction.track_compact_skips(compaction.printing())
        result = compaction.compact_now_sync(opened.config, opened.settled.system, opened.messages, focus=focus,
                                             forced=True, model=model, emit=emit)
    except snippets.SnippetError:
        raise
    except run_assembly.RunNotSettled as exc:
        msgs.warn(msgs.FAILED, error=exc.shown)
        return 1
    except Exception as e:  # noqa: BLE001
        msgs.warn(msgs.FAILED, error=network_display.error_text(e))
        return 1
    if result not in skipped:
        msgs.say(msgs.COMPACTION_DONE, result=result)
    return 0


def _compact(args: argparse.Namespace, setup: Setup) -> int:
    """`js --compact SESSION`: -p TEXT is the focus, `-p -` reads it from stdin."""
    focus = _read_stdin_if_piped() if args.prompt == "-" else args.prompt or ""
    return _run_compact_offline(args.compact, agent=setup.agent, focus=focus, sources=setup.sources,
                                model=args.model)


def _commit(args: argparse.Namespace, setup: Setup) -> int:
    """`js --commit [TARGET]`. It runs the commit agent, so --agent beside it
    exits 2. -p TEXT and piped stdin are extra context for the agent."""
    if args.agent:
        msgs.warn(msgs.COMMIT_WITH_AGENT)
        return 2
    extra_context = args.prompt
    if args.prompt is not None:
        extra_context = _read_stdin_if_piped() if args.prompt == "-" else _with_piped(args.prompt)
    session_catalog.session_leases.start["mode"] = "commit"
    from . import commit_cli

    return commit_cli.run_commit(args.target, model=args.model, debug=args.debug, debug_file=args.debug_file,
                       session=args.session, save=not args.no_save,
                       reasoning=args.reasoning, extra_context=extra_context, sources=setup.sources)


def _agent_bench(args: argparse.Namespace, setup: Setup) -> int | None:
    """Launch a benchmark agent's suite when no chat or session is selected."""
    if args.session is not None or os.environ.get("JS_SESSION"):
        return None
    try:
        agent = _invocation_agent(args, setup.sources)
        agent_dir = _paths.agent_dirs(agent)
    except (ValueError, OSError) as exc:
        msgs.warn(msgs.FAILED, error=exc)
        return 2
    if not current().replaces_prompt and not current().chat and P.has_benchmarks(agent_dir):
        from . import bench

        return bench.run_agent_bench(agent, args, setup.sources)
    return None


def _warn_unmatched_presets(sources: InvocationSources) -> None:
    project_dir = Path.cwd()
    for name in sources.presets:
        candidates = _preset_config_paths(replace(sources, presets=(name,)), project_dir)
        if not any(path.exists() for path in candidates):
            if candidates:
                msgs.warn(msgs.PRESET_NOT_FOUND, name=name, looked=" or ".join(str(p) for p in candidates))
            else:
                msgs.warn(msgs.PRESET_NO_CONFIG_DIRS, name=name)


# External binaries js leans on. Each missing one is warned about once at
# startup, so a run without it has an obvious cause, and startup goes on
# without it. `just install` provisions them.
_EXPECTED_BINARIES: tuple[tuple[str, str], ...] = (
    ("rg", "fs_search"),
    ("fd", "file finding"),
    ("bat", "highlighted previews"),
    ("fzf", "the interactive pickers"),
)
_warned_binaries: set[str] = set()


def reset_warnings() -> None:
    """Forget which missing binaries were reported; each is reported again once."""
    _warned_binaries.clear()


def _warn_missing_binaries() -> None:
    for name, why in _EXPECTED_BINARIES:
        if name in _warned_binaries:
            continue
        binary = resolve_binary(name)
        if binary is None:
            _warned_binaries.add(name)
            msgs.warn(msgs.BINARY_MISSING, name=name, user=why)


def main(argv: list[str] | None = None) -> int:
    try:
        try:
            code = _main(argv)
        except snippets.SnippetError as exc:
            msgs.warn(msgs.FAILED, error=exc)
            code = 2
        repl = sys.modules.get(f"{__package__}.repl")
        if repl is not None and repl.pending_switch:
            pending = dict(repl.pending_switch)
            repl.pending_switch.clear()
            repl.exec_session(pending["target"])
        return code
    finally:
        run_cap.end()


@session_catalog.session_scope
def _main(argv: list[str] | None = None) -> int:
    try:
        dispatch_argv = configure_home(list(argv if argv is not None else sys.argv[1:]))
    except ValueError as exc:
        msgs.warn(msgs.FAILED, error=exc)
        return 2
    loop_controller.claim_child()
    global _stdin_read
    _stdin_read = None
    command = commands.named(dispatch_argv)
    options_end = dispatch_argv.index("--") if "--" in dispatch_argv else len(dispatch_argv)
    if command is None and "--acp" in dispatch_argv[:options_end]:
        return _run_acp(dispatch_argv)
    if (error := _startup(command)) is not None:
        return error
    if command is not None:
        # In a home of the layout before etc/ and var/ (only `js init` runs
        # there) the jsrc and the .env are not read.
        if not _home.previous_layout():
            dotenv.load()
        return commands.entry(command)(dispatch_argv[1:])
    # --login, --logout and --models-edit are `js auth login/logout/models`
    # (`auth_cli`); the words after one are that command's own. First on the
    # line they run before argparse, so they need no valid agent or config;
    # none of them takes -C, so the cwd is already final and .env loads here.
    auth = _auth_short_name(dispatch_argv)
    if auth is not None and auth[0] == 0:
        dotenv.load()
        from . import auth_cli
        return auth_cli.short_name(auth[1], auth[2])
    if auth is not None:
        # js options before it (--extra, --preset, ...) go through argparse
        # and setup; the command gets its own words, and a --json among the
        # options before it.
        prefix = dispatch_argv[:auth[0]]
        auth_argv = auth[2] + (["--json"] if "--json" in prefix else [])
        dispatch_argv = [word for word in prefix if word != "--json"] + [f"--{auth[1]}="]

    parser = command_line.parser()
    try:
        parse_argv, pieces = command_line.take_pieces(dispatch_argv)
    except ValueError as exc:
        parser.error(str(exc))
    _refuse_glued_short_options(parser, parse_argv)
    _validate_output_argv(parser, parse_argv)
    args = parser.parse_args(parse_argv)
    args.pieces = pieces
    args.auth_argv = [] if auth is None else auth_argv
    if pieces and (args.prompt is not None or args.files or args.last_prompt is not None):
        parser.error(msgs.PIECES_MIXED.text())
    if sum(piece.value == "-" for piece in pieces) > 1:
        parser.error(msgs.STDIN_TWICE.text())
    _validate_output_flags(parser, args)
    _paths.configure_isolate(True if args.isolate else False if args.no_isolate else None)
    if args.last_prompt is not None:
        if args.prompt is not None:
            parser.error(msgs.LAST_PROMPT_WITH_PROMPT.text())
        args.last, args.prompt = True, args.last_prompt
    if args.target is not None and not args.commit:
        parser.error(msgs.UNEXPECTED_ARGUMENT.text(word=args.target))
    if args.bare and args.agent is not None:
        parser.error(msgs.BARE_WITH_AGENT.text())
    if args.cap:
        _start_cap(parser, args)
    if args.loop is not None:
        try:
            loop_controller.parse_limit(args.loop)
        except ValueError as exc:
            parser.error(str(exc))

        def run_loop() -> int:
            try:
                loop_settings = run_settings(Path(args.cd).expanduser() if args.cd else None,
                                             sources=invocation_sources(args))
                return loop_controller.run(
                    dispatch_argv, args.loop, bench=args.bench, prompt=args.prompt, settings=loop_settings,
                    relay=None if headless.active is None else headless.active.relay,
                )
            except (ValueError, OSError) as exc:
                msgs.warn(msgs.FAILED, error=exc)
                return 2

        if _json_run_requested(args):
            return headless.json_run(run_loop, stream=args.json_stream)
        return run_loop()
    options = run_options(args)

    def run() -> int:
        # The control word a run ended on is settled before a --json result
        # is printed, so the result is that of the whole run.
        code = _run_args(args, dispatch_argv)
        return loop_controller.after_run(
            code, dispatch_argv, bench=args.bench, prompt=args.prompt, settings=run_settings,
            stdin=_stdin_read, relay=None if headless.active is None else headless.active.relay)

    try:
        options.selectors(())
        with invocation(options):
            if _json_run_requested(args):
                return headless.json_run(run, stream=args.json_stream)
            return run()
    except (ValueError, OSError) as exc:
        msgs.warn(msgs.FAILED, error=exc)
        return 2


def _first_given(args: argparse.Namespace, dests: Iterable[str]) -> str | None:
    """The first of ``dests`` the command line gave a value, or None."""
    return next((dest for dest in dests if getattr(args, dest) not in (None, False, [])), None)


def _start_cap(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    """Start the run's --cap; exit 2 on a value it does not take or with a
    mode that is neither the REPL nor a -p run."""
    try:
        caps = run_cap.parse(args.cap)
    except ValueError as exc:
        parser.error(str(exc))
    if mode := _first_given(args, ("loop", "bench", "commit", "compact", "verify")):
        parser.error(msgs.CAP_MODE.text(option=command_line.flag(mode)))
    run_cap.start(caps)


# The options that are `js auth`'s commands, by dest: the command each one is.
_AUTH_DESTS = {"login": "login", "logout": "logout", "models_edit": "models-edit"}


def _auth_short_name(argv: list[str]) -> tuple[int, str, list[str]] | None:
    """Where `argv` names --login, --logout or --models-edit (or, first on
    the line, login, logout or models-edit): (the index of its first word,
    the command, the words that are that command's own), else None."""
    if argv and argv[0] in _AUTH_DESTS.values():
        return 0, argv[0], argv[1:]
    try:
        read = command_line.read(argv)
    except ValueError:
        return None
    at = 0
    for arg in read:
        if arg.option is None and arg.value == "--":
            return None
        if arg.dest in _AUTH_DESTS:
            own = [arg.value] if arg.value is not None else []
            return at, _AUTH_DESTS[arg.dest], own + argv[at + len(arg.words):]
        at += len(arg.words)
    return None


def _startup(command: str | None = None) -> int | None:
    """Lay out the home and sweep its scratch before a run. A home in the
    layout before etc/ and var/ is neither laid out nor swept, and only
    `js init` runs in it."""
    display_mod.blocking_stdio()
    previous = _home.previous_layout()
    if previous:
        _home.note_old_layout()
        if command == "init":
            return None
        msgs.warn(msgs.HOME_PREVIOUS_LAYOUT_STOP, home=_paths.home())
        return 2
    # An old-layout directory back in a home of the current layout: gone when
    # empty, named when it holds files.
    strays: list[str] = []
    with contextlib.suppress(OSError):
        strays = _home.settle_strays()
    # Before anything reads or writes ~/.js: the skeleton of the layout is there.
    with contextlib.suppress(OSError):
        _paths.ensure_home()
    _home.note_old_layout(strays)
    try:
        _home.sweep_tmp()
    except (OSError, ValueError) as exc:
        msgs.warn(msgs.FAILED, error=exc)
        return 2
    return None


def _run_acp(dispatch_argv: list[str]) -> int:
    try:
        with contextlib.redirect_stdout(sys.stderr):
            parser = command_line.parser()
            _refuse_glued_short_options(parser, dispatch_argv)
            try:
                args = parser.parse_args(dispatch_argv)
            except SystemExit as exc:
                if exc.code == 0:
                    parser.error(msgs.ACP_HELP_UNSUPPORTED.text())
                raise
            if name := _first_given(args, (
                "cd", "prompt", "last_prompt", "files", "session", "session_key", "last", "no_save",
                "json", "json_stream", "quiet", "debug", "debug_file", "stats_json", "stats_csv",
                "verify", "bench", "loop", "lock", "commit", "compact",
                "login", "logout", "refresh_model_catalog", "list_sessions", "list_agents",
                "list_models", "list_providers", "list_logins", "target", "cap",
            )):
                option = command_line.flag(name) if name != "target" else args.target
                parser.error(msgs.ACP_UNSUPPORTED.text(option=option))
            if args.bare and args.agent is not None:
                parser.error(msgs.BARE_WITH_AGENT.text())
            if (error := _startup()) is not None:
                return error
            from . import acp_agent

        options = command_line.words([arg for arg in command_line.read(dispatch_argv)
                                      if arg.dest != "acp" and arg.words != ("--",)])
        return acp_agent.run(options)
    except (ValueError, OSError) as exc:
        msgs.warn(msgs.FAILED, error=exc)
        return 2


_NEGATIVE_NUMBER = re.compile(r"-\d+|-\d*\.\d+")


def _refuse_glued_short_options(parser: argparse.ArgumentParser, argv: list[str]) -> None:
    """Exit 2 on a single-dash word that is not a defined option. argparse reads
    one as the short option its first letters name, with the rest glued on as
    the value: `-sysf FILE` is `-s ysf`, a session. Boolean short flags may
    cluster (`-qn`); a word with a value-taking letter in it is refused."""
    known = parser._option_string_actions
    for token in argv:
        if token == "--":
            break
        name = token.partition("=")[0]
        if (not token.startswith("-") or token.startswith("--") or len(token) < 2
                or " " in token or name in known or _NEGATIVE_NUMBER.fullmatch(token)):
            continue
        letters = [known.get("-" + letter) for letter in name[1:]]
        if letters and all(action is not None and action.nargs == 0 for action in letters):
            continue
        parser.error(msgs.UNKNOWN_OPTION.text(option=token))


def _validate_output_argv(parser: argparse.ArgumentParser, argv: list[str]) -> None:
    flags = {word.partition("=")[0] for word in argv[:argv.index("--") if "--" in argv else len(argv)]}
    if {"--json", "--json-stream"} <= flags:
        parser.error(msgs.JSON_FLAGS_EXCLUSIVE.words())
    if flags & {"--json", "--json-stream"}:
        for command in ("--help", "-h", "--help-full"):
            if command in flags:
                error = msgs.JSON_UNSUPPORTED.words(mode="--json/--json-stream", command=command)
                parser.error(error)


# The modes that print one JSON object or a listing under --json, and refuse
# --json-stream; and the modes that refuse both.
_LISTINGS = ("list_sessions", "list_providers", "list_logins", "list_agents", "list_models", "verify")
_PLAIN_MODES = ("commit", "compact", "login", "logout", "refresh_model_catalog")
# The modes that resume no chat --last, --session-key or JS_SESSION names.
_NO_CHAT = (*_LISTINGS, "compact", "login", "logout", "models_edit", "refresh_model_catalog", "bench")


def _validate_output_flags(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    if not args.json and (name := _first_given(args, ("list_sessions", "list_providers", "list_logins"))):
        parser.error(msgs.LIST_REQUIRES_JSON.words(command=command_line.flag(name)))
    mode = "--json-stream" if args.json_stream else "--json" if args.json else None
    if mode and (name := _first_given(args, (*(_LISTINGS if args.json_stream else ()), *_PLAIN_MODES))):
        parser.error(msgs.JSON_UNSUPPORTED.words(mode=mode, command=command_line.flag(name)))


def _json_run_requested(args: argparse.Namespace) -> bool:
    return (args.json or args.json_stream) and _first_given(args, _LISTINGS) is None


@dataclass(frozen=True)
class Setup:
    """What the command line settles before a mode runs: the setting sources
    the run reads, and the --agent it names once that is validated."""
    sources: InvocationSources
    agent: str | None = None


def _recorded_command(argv: list[str]) -> list[str]:
    """Invocation metadata keeps provider options with credential values removed."""
    command = ["js"]
    for arg in command_line.read(argv):
        value = arg.value
        if arg.dest == "url" and value is not None:
            command.extend(arg.given(endpoint_uri.shown(value)))
        elif arg.dest == "extras" and value is not None:
            key, separator, raw = value.partition("=")
            spec = settings.spec_for(key.strip()) or settings.parent_spec(key.strip())
            if spec is not None and spec.secret:
                continue
            if spec is not None and spec.key == "BASE_URL":
                value = f"{key}{separator}{endpoint_uri.shown(raw)}"
            command.extend(arg.given(value))
        else:
            command.extend(arg.words)
    return command


def _restore_unnamed_jail(args: argparse.Namespace, sources: InvocationSources) -> bool:
    """`_restore_jail` for the chat that --last, --session-key or JS_SESSION
    names, when one does and `_settle_session` takes the options."""
    if not args.last and args.session_key is None:
        return _restore_jail(args, os.environ.get("JS_SESSION"))
    if args.last and args.session_key is not None:
        return False
    try:
        agent = _invocation_agent(args, sources)
    except ValueError:
        return False
    if not _restore_jail(args, _latest_session_name(agent, named=bool(args.agent)) if args.last
                         else derive_session_name(agent, Path.cwd(), args.session_key)):
        return False
    args.last = False  # ``args`` name the chat now
    return True


def _restore_jail(args: argparse.Namespace, session: str | None) -> bool:
    """Whether the chat ``session`` was started under -C. ``args`` then
    resume it by its path, under -C with the same directory."""
    if not session:
        return False
    try:
        path = resolve_session_file(session_store.project_folder(Path.cwd()), session)
    except ValueError:
        return False  # A new session or an invalid name is settled later.
    start = session_catalog.first_metadata(path) or {}
    if not start.get("cwd") or all(arg.dest != "cd" for arg in command_line.read(start.get("command") or [])):
        return False
    args.cd, args.session = start["cwd"], str(path)
    return True


def _setup(args: argparse.Namespace, dispatch_argv: list[str]) -> Setup | int:
    """Before any mode: the setting sources with the setting flags in them,
    the session a bare --session picks, .env, the -C jail, and -u. An exit
    code when one of them stops the run."""
    session_catalog.session_leases.start = {"mode": None, "command": _recorded_command(dispatch_argv),
                                             "terminal": sys.stdin.isatty()}
    command_line.INVOKED[:] = dispatch_argv
    sources = invocation_sources(args)
    flag_extras, flag_error = _setting_flag_extras(args)
    if flag_error is not None:
        return flag_error
    # After --extra, so a flag beats an --extra naming the same setting.
    sources = replace(sources, extras=(*sources.extras, *flag_extras))
    set_invocation(sources)
    if args.session == "":
        # A bare --session opens the picker; the chosen session is resumed in
        # its own directory and agent, jailed there when it started under -C.
        if not (sys.stdin.isatty() and sys.stdout.isatty()):
            msgs.warn(msgs.SESSIONS_NEEDS_TERMINAL)
            return 2
        try:
            from . import session_picker

            choice = session_picker.pick_session(Path.cwd())
            target = session_picker.session_target(choice) if choice is not None else None
        except Exception as exc:  # noqa: BLE001
            msgs.warn(msgs.FAILED, error=f"{type(exc).__name__}: {exc}")
            return 1
        if target is None:
            return 0
        session_picker.enter_session_dir(target)
        args.session = str(target.path)
        if target.agent:
            args.agent = target.agent
        if target.jailed and target.cwd and not args.cd:
            args.cd = target.cwd
    elif args.session and not args.cd:
        _restore_jail(args, args.session)
    launched = set(os.environ)
    if (code := enter_run_directory(args.cd)) is not None:
        return code
    if (not args.cd and args.session is None and _first_given(args, _NO_CHAT) is None
            and _restore_unnamed_jail(args, sources)):
        # This is a `js -C DIR` run after all: what the .env files here filled
        # goes, as one inside DIR may not configure it (`dotenv.load`).
        for name in os.environ.keys() - launched:
            del os.environ[name]
        if (code := enter_run_directory(args.cd)) is not None:
            return code
    # The environment has the names .env fills now.
    if args.url:
        # Prepended, not appended, so an explicit --extra on the same command
        # line still overrides a field the spec filled in.
        try:
            endpoint = endpoint_uri.parse(args.url, settings=run_settings(sources=sources), env=os.environ)
        except endpoint_uri.EndpointSpecError as exc:
            msgs.warn(msgs.BAD_URL_SPEC, error=exc)
            return 2
        sources = replace(sources, extras=(*endpoint.as_settings(), *sources.extras), explicit_endpoint=True)
        set_invocation(sources)
    else:
        # The env layer reads a JS_BASE_URL in the -u form; one it cannot
        # read, or one another JS_ variable contradicts, stops the run here.
        try:
            endpoint_uri.from_env(os.environ)
        except endpoint_uri.EndpointSpecError as exc:
            msgs.warn(msgs.BAD_BASE_URL, error=exc)
            return 2
    for marker in _paths.tracked_markers():
        msgs.warn(msgs.ISOLATE_TRACKED, marker=marker)
    return Setup(sources)


def _settle_session(args: argparse.Namespace, setup: Setup) -> int | None:
    """--last and --session-key name the session; the run takes the chat mode
    a session was saved with and warns about a --preset nothing matches. An
    exit code when the session cannot be named."""
    sources = setup.sources
    if args.last and (name := _first_given(args, ("session", "session_key"))):
        msgs.warn(msgs.LAST_WITH_SESSION, option=command_line.flag(name))
        return 2
    if args.last or args.session_key is not None:
        try:
            agent = _invocation_agent(args, sources)
        except ValueError as e:
            msgs.warn(msgs.FAILED, error=e)
            return 2
        if args.last:
            args.session = _latest_session_name(agent, named=bool(args.agent))
            if args.session is None:
                msgs.warn(msgs.NO_PREVIOUS_SESSION, agent=agent)
                return 2
        else:
            args.session = derive_session_name(agent, Path.cwd(), args.session_key)
    session_catalog.session_leases.caller_key = args.session_key
    if not args.bench:
        run_assembly.inherit_session_chat(args.session)
    if sources.presets:
        # Resolve against the now-final cwd (after any -C). A name that matches no
        # file anywhere is almost certainly a typo — say so rather than no-op.
        _warn_unmatched_presets(sources)
    return None


def _prepare_run(args: argparse.Namespace, setup: Setup) -> Setup | int:
    """Past the listings, for a run: the flags that cannot go together, the
    environment the run's tools read, the missing helper binaries, --agent
    validated into the setup, and --lock. An exit code when one refuses."""
    sources = setup.sources
    if args.debug and args.debug_file:
        msgs.warn(msgs.DEBUG_FLAGS_EXCLUSIVE)
        return 2
    run_environment(args)
    # Past the machine-consumed introspection early-exits: this is a real run, so
    # surface any missing helper binary once (never crash, never block startup).
    _warn_missing_binaries()
    cli_agent = None
    if args.agent:
        try:
            cli_agent = validate_agent_id(args.agent)
        except ValueError as e:
            msgs.warn(msgs.FAILED, error=e)
            return 2

    if args.lock:
        try:
            if args.bench:
                from . import bench

                locked = bench.selected_agents(args.bench)
            else:
                of_chat = None if args.agent or args.commit else run_assembly.session_agent(args.session)
                locked = [of_chat or _invocation_agent(args, sources)]
            for agent in locked:
                agent_lock.acquire(agent)
        except (ValueError, agent_lock.Busy, OSError) as e:
            msgs.warn(msgs.FAILED, error=e)
            return 2

    if args.commit and args.compact:
        msgs.warn(msgs.MODES_EXCLUSIVE)
        return 2
    if (args.files or args.pieces) and (args.commit or args.compact):
        msgs.warn(msgs.FILE_NEEDS_PROMPT_MODE)
        return 2
    return replace(setup, agent=cli_agent)


def _run_args(args: argparse.Namespace, dispatch_argv: list[str]) -> int:
    """The mode picker: setup, then each mode in turn, the first named on the
    command line running, then a -p run or the REPL."""
    setup = _setup(args, dispatch_argv)
    if isinstance(setup, int):
        return setup
    if args.verify is not None:
        from . import verify

        return verify.run_verify(args)
    if args.list_sessions:
        return listings.run_list_sessions(args)
    if (code := _settle_session(args, setup)) is not None:
        return code
    if auth := _first_given(args, _AUTH_DESTS):
        from . import auth_cli

        return auth_cli.short_name(_AUTH_DESTS[auth], args.auth_argv)
    if args.list_agents is not None:
        return listings.run_list_agents(args, lambda: run_assembly.from_env(
            args.session, save_session=False, sources=setup.sources, agent_id=args.agent))
    if args.list_providers:
        return listings.print_json(listings.providers_json())
    if args.list_logins:
        return listings.print_json(listings.logins_json())
    if args.list_models is not None:
        return listings.run_list_models(args, lambda: run_assembly.from_env(
            args.session, save_session=False, sources=setup.sources, agent_id=args.agent))
    if args.refresh_model_catalog and (code := model_metadata.run_refresh_model_catalog(args)) is not None:
        return code
    setup = _prepare_run(args, setup)
    if isinstance(setup, int):
        return setup
    if args.bench:
        from . import bench

        return bench.run_bench_mode(args, setup.sources)
    if args.compact:
        return _compact(args, setup)
    if args.commit:
        return _commit(args, setup)
    if (code := _agent_bench(args, setup)) is not None:
        return code
    exchanges_only = (args.prompt is None and not args.files and not args.pieces and sys.stdin.isatty()
                      and _exchanges_are_the_prompt(args, setup.agent, setup.sources))
    if args.prompt is not None or args.files or args.pieces or not sys.stdin.isatty() or exchanges_only:
        return _run_headless(args, setup, exchanges_only=exchanges_only)
    if args.json or args.json_stream:
        msgs.warn(msgs.FAILED, error="--json/--json-stream requires -p, -f, a pipe, an agent run, or --bench")
        return 2
    return load("js.repl").start_repl(args, setup.sources, setup.agent)


def _run_headless(args: argparse.Namespace, setup: Setup, *, exchanges_only: bool) -> int:
    """One turn with no REPL: -p PROMPT, piped stdin as the prompt or beside it,
    `-f -` attaching stdin, -f files alone as the prompt, or the agent's own
    exchanges when they are the prompt: no -p and nothing piped."""
    os.environ["JS_MODE"] = "headless"
    stdin_attachment = None
    files: list = args.files
    if pieces := args.pieces:
        files, prompt = [], ""
        for piece in pieces:
            if piece.kind == "p":
                files.append(attach.Text(_read_stdin_if_piped() if piece.value == "-" else piece.value))
                continue
            if piece.value == "-":
                if sys.stdin.isatty():
                    msgs.warn(msgs.STDIN_ATTACHMENT_NOT_PIPED)
                    return 2
                stdin_attachment = _read_stdin()
            files.append(piece.value)
        # Piped text no piece took goes last, as it follows a -p TEXT.
        if all(piece.value != "-" for piece in pieces) and (stdin_text := _read_stdin_if_piped()).strip():
            files.append(attach.Text(stdin_text.strip()))
    elif "-" in args.files:
        if args.prompt in {None, "-"}:
            msgs.warn(msgs.STDIN_TWICE)
            return 2
        if sys.stdin.isatty():
            msgs.warn(msgs.STDIN_ATTACHMENT_NOT_PIPED)
            return 2
        stdin_attachment = _read_stdin()
        prompt = args.prompt or ""
        if not stdin_attachment and not prompt.strip():
            # Nothing was piped: it is no message.
            files = [name for name in files if name != "-"]
    elif exchanges_only:
        prompt = None
    elif args.prompt in {None, "-"}:
        prompt = _read_stdin_if_piped()
        if (args.prompt is None and not prompt.strip() and not args.files
                and _exchanges_are_the_prompt(args, setup.agent, setup.sources)):
            # Nothing was piped (cron, nohup, </dev/null): the exchanges are the prompt.
            exchanges_only, prompt = True, None
    else:
        prompt = _with_piped(args.prompt)
    session_catalog.session_leases.start["mode"] = "-p" if args.prompt is not None or pieces or exchanges_only else "pipe"
    result = prompt_run.run(prompt, model=args.model, debug=args.debug, debug_file=args.debug_file,
                            agent=args.agent, session=args.session, save=not args.no_save,
                            caller_key=args.session_key,
                            reasoning=args.reasoning,
                            show_continue=not args.quiet,
                            sources=setup.sources,
                            files=files,
                            stdin_attachment=stdin_attachment,
                            stats_json=args.stats_json, stats_csv=args.stats_csv,
                            events=headless.active, plain=True)
    if args.no_save:
        msgs.warn(msgs.NOT_SAVED_NO_RESUME)
    return result


if __name__ == "__main__":
    sys.exit(main())
