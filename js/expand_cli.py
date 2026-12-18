"""`js expand [FILE...]`: prompt text expanded the way a run expands it, and
printed, with no model called and nothing saved.

The run's setup is the one `js.cli` gives a run (setting sources, .env and the
-C jail, the environment flags, the prompt options), the agent settles through
`run_assembly.settle_for` as the REPL or a -p run settles it, and every text is
expanded by `persona.expand_agent_text`: a file read as its name makes it
(`persona.agent_file_text`), the system prompt as `settle` expands it, message
files through `agent_messages`. --trace and --json keep the directives each
expansion met (`promptexpand.Directive`) and the part of the prompt each stands
in (`persona.PromptPart`)."""
from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path

from . import (
    agent_files,
    agent_messages,
    cli,
    config,
    memory as M,
    messages as msgs,
    paths,
    persona as P,
    promptexpand,
    run_assembly,
    session_store,
)
from .cli_options import invocation

# A traced directive's source is shown on one line, cut to this many characters.
_SOURCE_WIDTH = 60


def parser() -> argparse.ArgumentParser:
    p = msgs.ArgumentParser(prog="js expand", allow_abbrev=False, description=msgs.EXPAND_DESCRIPTION.words())
    p.add_argument("files", nargs="*", metavar="FILE", help=msgs.EXPAND_OPT_FILE.words())
    p.add_argument("-a", "--agent", help=msgs.OPT_AGENT.words())
    p.add_argument("-m", "--model", help=msgs.OPT_MODEL.words())
    p.add_argument("-C", dest="cd", metavar="DIR", help=msgs.OPT_CD.words())
    p.add_argument("-s", "--session", metavar="NAME", help=msgs.EXPAND_OPT_SESSION.words())
    p.add_argument("-p", "--prompt", metavar="TEXT", help=msgs.EXPAND_OPT_PROMPT.words())
    p.add_argument("--mode", choices=(run_assembly.REPL, run_assembly.PROMPT), help=msgs.EXPAND_OPT_MODE.words())
    p.add_argument("--messages", action="store_true", help=msgs.EXPAND_OPT_MESSAGES.words())
    p.add_argument("--trace", action="store_true", help=msgs.EXPAND_OPT_TRACE.words())
    p.add_argument("--json", action="store_true", help=msgs.EXPAND_OPT_JSON.words())
    prompt_group = p.add_mutually_exclusive_group()
    prompt_group.add_argument("--system-prompt-file", metavar="PATH", help=msgs.OPT_SYSTEM_PROMPT_FILE.words())
    prompt_group.add_argument("--system-prompt", metavar="TEXT", help=msgs.OPT_SYSTEM_PROMPT.words())
    prompt_group.add_argument("--you-are", nargs="?", const="", metavar="TEXT", help=msgs.OPT_YOU_ARE.words())
    p.add_argument("--append-system-prompt", action="append", default=[], metavar="TEXT",
                   help=msgs.OPT_APPEND_SYSTEM_PROMPT.words())
    p.add_argument("--no-env", action="store_true", help=msgs.OPT_NO_ENV.words())
    p.add_argument("--chat", action="store_true", help=msgs.OPT_CHAT.words())
    p.add_argument("--no-agents-md", action="store_true", help=msgs.OPT_NO_AGENTS_MD.words())
    p.add_argument("--bare", action="store_true", help=msgs.OPT_BARE.words())
    tools_group = p.add_mutually_exclusive_group()
    tools_group.add_argument("--tools", metavar="LIST", help=msgs.OPT_TOOLS.words())
    tools_group.add_argument("--no-tools", action="store_true", help=msgs.OPT_NO_TOOLS.words())
    p.add_argument("--im-a-pussy", dest="im_a_pussy", action="store_true", help=msgs.OPT_IM_A_PUSSY.words())
    p.add_argument("-i", "--no-shell-history", dest="no_shell_history", action="store_true",
                   help=msgs.OPT_NO_SHELL_HISTORY.words())
    p.add_argument("--extra", dest="extras", action="append", default=[], metavar="KEY=VALUE",
                   help=msgs.OPT_EXTRA.words())
    p.add_argument("--preset", dest="presets", action="append", default=[], metavar="NAME[,NAME...]",
                   help=msgs.OPT_PRESET.words())
    p.add_argument("--no-local-config", action="store_true", help=msgs.OPT_NO_LOCAL_CONFIG.words())
    p.add_argument("--no-global-config", action="store_true", help=msgs.OPT_NO_GLOBAL_CONFIG.words())
    isolate_group = p.add_mutually_exclusive_group()
    isolate_group.add_argument("--isolate", action="store_true", help=msgs.OPT_ISOLATE.words())
    isolate_group.add_argument("--no-isolate", action="store_true", help=msgs.OPT_NO_ISOLATE.words())
    # The run options `cli.run_options` reads that change nothing a prompt says.
    p.set_defaults(no_skills=False, no_mcp=False, pi=False, pi_strict=False)
    return p


@dataclass
class Section:
    """One piece of what is printed: a part of the system prompt, a file, or a
    turn, expanded, with the directives that stand in it."""
    role: str                   # system, file, user or assistant
    origin: str                 # the file it came from, or the option that gave it
    text: str
    directives: list[promptexpand.Directive] = field(default_factory=list)
    lines: list[int] = field(default_factory=list)  # each directive's line in its file
    note: str = ""
    # A turn whose text reaches the model; a user file ending on a control
    # word sends nothing.
    sent: bool = True


def main(argv: list[str]) -> int:
    p = parser()
    args = p.parse_args(argv)
    if args.bare and args.agent is not None:
        p.error(msgs.BARE_WITH_AGENT.text())
    paths.configure_isolate(True if args.isolate else False if args.no_isolate else None)
    stdin_text = _stdin(args)
    # FILE names the file it does where js started, as -C DIR is entered after.
    args.files = [name if name == "-" else str(Path(name).expanduser().absolute()) for name in args.files]
    sources = cli.invocation_sources(args)
    config.set_invocation(sources)
    if (code := cli.enter_run_directory(args.cd)) is not None:
        return code
    options = cli.run_options(args)
    cli.run_environment(args)
    mode = args.mode or (run_assembly.PROMPT if args.prompt is not None else run_assembly.REPL)
    os.environ["JS_MODE"] = mode
    traced = args.trace or args.json
    try:
        with invocation(options):
            run_assembly.inherit_session_chat(args.session)
            files = [Path(name) for name in args.files if name != "-"]
            for path in files:
                if not path.is_file():
                    raise FileNotFoundError(msgs.EXPAND_NOT_A_FILE.said(path=path))
            agent = args.agent and config.validate_agent_id(args.agent)
            if agent is None and files:
                agent = _agent_of(files[0])
            cfg = run_assembly.from_env(args.session, save_session=False, sources=sources, agent_id=agent)
            resumed = run_assembly.resume(cfg, args.model, None)
            if args.files or stdin_text is not None:
                settled = run_assembly.settle_for(mode, cfg, resumed=resumed, expand_prompt=False)
                sections = _files(args, stdin_text, settled.config, traced)
                system = None
            else:
                trace: list | None = [] if traced else None
                settled = run_assembly.settle_for(mode, cfg, resumed=resumed, trace=trace)
                system = settled.system
                sections = _system(settled, trace)
            if args.messages:
                sections += _turns(args, settled, traced)
    except run_assembly.RunNotSettled as exc:
        msgs.warn(msgs.FAILED, error=P.format_prompt_load_error(cfg, exc.cause) if exc.loading else exc.cause)
        return 2
    except (FileNotFoundError, ValueError, OSError) as exc:
        msgs.warn(msgs.FAILED, error=msgs.of_error(exc))
        return 2
    if args.json:
        _print_json(settled, mode, system, sections)
    elif args.trace:
        _print_trace(sections)
    else:
        _print_plain(settled.config.agent_id, system, sections)
    return 0


def _stdin(args: argparse.Namespace) -> str | None:
    """The text piped in to expand: stdin when FILE is -, or when no FILE is
    named and stdin brings any text; None otherwise."""
    if "-" in args.files:
        return sys.stdin.read()
    if args.files or sys.stdin is None or sys.stdin.isatty():
        return None
    text = sys.stdin.read()
    return text if text.strip() else None


def _agent_of(path: Path) -> str | None:
    """The agent whose prompt directory holds ``path``, in any layer; None
    for a file in no agent's directory."""
    directory = path.resolve().parent
    for root in reversed(paths.agent_roots()):
        try:
            relative = directory.relative_to(root.resolve())
        except (ValueError, OSError):
            continue
        # The deepest directory on the way that is an agent's: a prompt file
        # may sit in a directory of its agent's own.
        for depth in range(len(relative.parts), 0, -1):
            candidate = root.resolve().joinpath(*relative.parts[:depth])
            try:
                if agent_files.has_agent_source(candidate.iterdir()):
                    return config.validate_agent_id("/".join(relative.parts[:depth]))
            except (OSError, ValueError):
                continue
    return None


def _files(args: argparse.Namespace, stdin_text: str | None, cfg, traced: bool) -> list[Section]:
    """Each FILE (and stdin) expanded as the run's agent would expand it."""
    sections = []
    for name in args.files or ["-"]:
        if name == "-":
            text, origin, user = stdin_text or "", msgs.EXPAND_STDIN.text(), False
        else:
            path = Path(name)
            text, origin = P.agent_file_text(path), str(path)
            user = agent_files.is_message_file(path) and agent_files.MESSAGE_FILE.fullmatch(path.stem)[2] == "user"
        # A user file always has PROMPT, empty with no -p; -p gives any file it.
        variables = {"PROMPT": args.prompt or ""} if user or args.prompt is not None else None
        trace: list | None = [] if traced else None
        parts = (P.PromptPart(origin, text),)
        expanded = P.expand_agent_text(text, cfg, variables, trace=trace, parts=parts)
        sections += _sections("file", text, parts, trace, expanded)
    return sections


def _system(settled: run_assembly.SettledRun, trace: list | None) -> list[Section]:
    """The system prompt the settled run sends, one section per part."""
    if settled.recorded_system is not None and settled.system is settled.recorded_system:
        session = session_store.display_name(settled.config.session_file)
        origin = msgs.EXPAND_RECORDED_ORIGIN.text(session=session)
        return [Section("system", origin, settled.system, note=msgs.EXPAND_RECORDED_NOTE.text())]
    text, parts = P.expansion_input(settled.prompt_spec, settled.config)
    return _sections("system", text, parts, trace, settled.system)


def _turns(args: argparse.Namespace, settled: run_assembly.SettledRun, traced: bool) -> list[Section]:
    """The turns a run sends after the system prompt: each message file as
    `agent_messages.initialize` expands it, up to a control word that ends
    the exchanges, then the -p prompt unless a user file took it."""
    cfg, spec = settled.config, settled.prompt_spec
    sections: list[Section] = []
    if spec.exchanges and M.load_replay_messages(cfg.session_file):
        msgs.warn(msgs.EXPAND_HAS_MESSAGES, session=session_store.display_name(cfg.session_file))
        exchanges = ()
    else:
        exchanges = spec.exchanges
    prompt = args.prompt or ""
    took_prompt = prompt_in_history = False
    for exchange in exchanges:
        if exchange.user is not None:
            trace: list | None = [] if traced else None
            variable_spans = {}
            text = agent_messages.expand_user(exchange, cfg, prompt, trace=trace, variable_spans=variable_spans)
            prompt_spans = variable_spans.get("PROMPT", [])
            section = _sections("user", exchange.user, (P.PromptPart(str(exchange.user_file), exchange.user),),
                                trace, text)[0]
            sections.append(section)
            word = agent_messages.control_word(text, prompt_spans)
            if word is not None:
                section.sent = False
            if word == agent_messages.PASS:
                section.note = msgs.EXPAND_TURN_PASS.text()
                continue
            if word is not None:
                section.note = msgs.EXPAND_TURN_ENDS.text(word=word)
                return sections
            prompt_in_history = prompt_in_history or bool(prompt_spans)
            if exchange.agent is None:
                took_prompt = prompt_in_history
                section.note = msgs.EXPAND_TURN_ANSWERED.text()
        if exchange.agent is not None:
            trace = [] if traced else None
            text = agent_messages.expand_agent(exchange, cfg, trace=trace)
            sections += _sections("assistant", exchange.agent,
                                  (P.PromptPart(str(exchange.agent_file), exchange.agent),), trace, text)
    if args.prompt is not None and not took_prompt:
        sections.append(Section("user", msgs.EXPAND_PROMPT_ORIGIN.text(), args.prompt))
    return sections


def _sections(role: str, source: str, parts, directives: list | None, expanded: str) -> list[Section]:
    """``expanded``, the expansion of ``source``, cut into one section per
    part of ``parts`` that stands in ``source``, each with its directives.
    With no ``directives`` traced, where a part's expansion ends is not
    known: the text is one section, named for its first part."""
    if directives is None:
        return [Section(role, parts[0].origin if parts else "", expanded)]
    spans: list[tuple[str, int, int]] = []
    cursor = 0
    for part in parts:
        at = source.find(part.text, cursor)
        if at < 0 or not part.text:
            continue
        spans.append((part.origin, at, at + len(part.text)))
        cursor = at + len(part.text)
    if not spans:
        spans = [("", 0, len(source))]
    sections = []
    for index, (origin, start, end) in enumerate(spans):
        last = index == len(spans) - 1
        mine = [d for d in directives if start <= d.start < end or (last and d.start >= end)]
        out_start, out_end = _out(start, directives), _out(end, directives)
        first_line = _first_line(origin, source[start:end])
        lines = [first_line + source.count("\n", start, d.start) for d in mine]
        sections.append(Section(role, origin, expanded[out_start:out_end], mine, lines))
    return sections


def _out(position: int, directives: list) -> int:
    """Where ``position`` of the expanded text's source stands in the
    expanded text: a position inside a directive maps to the end of its output."""
    shift = 0
    for d in directives:
        if d.end <= position:
            shift = d.out_end - d.end
        elif d.start < position:
            return d.out_end
        else:
            break
    return position + shift


def _first_line(origin: str, text: str) -> int:
    """The line of its file that ``text`` starts on: 1 unless the file reads
    with more ahead of it, as a benchmark's frontmatter is."""
    path = Path(origin)
    try:
        raw = path.read_text(encoding="utf-8-sig") if path.is_absolute() and path.is_file() else ""
    except (OSError, ValueError):
        return 1
    at = raw.find(text) if text else -1
    return raw.count("\n", 0, at) + 1 if at > 0 else 1


def _shown(origin: str) -> str:
    home = str(Path.home())
    return "~" + origin[len(home):] if origin.startswith(home + os.sep) else origin


def _seconds(value: float) -> str:
    return f"{value * 1000:.1f}ms" if value < 1 else f"{value:.2f}s"


def _one_line(source: str) -> str:
    first, _sep, rest = source.partition("\n")
    text = first + (" …" if rest else "")
    return text if len(text) <= _SOURCE_WIDTH else text[:_SOURCE_WIDTH - 1] + "…"


def _detail(d: promptexpand.Directive) -> str:
    if d.exit_code not in (None, 0):
        detail = (msgs.EXPAND_DETAIL_EXIT.text(code=d.exit_code, stderr=_one_line(d.stderr)) if d.stderr
                  else msgs.EXPAND_DETAIL_EXIT_SILENT.text(code=d.exit_code))
        if d.output:
            detail += msgs.EXPAND_DETAIL_BYTES.text(bytes=len(d.output.encode("utf-8")))
    elif d.status == promptexpand.OK:
        detail = msgs.EXPAND_DETAIL_BYTES.text(bytes=len(d.output.encode("utf-8")))
    elif d.reason:
        detail = msgs.EXPAND_DETAIL_REASON.text(reason=d.reason)
    else:
        detail = ""
    if d.unknown:
        detail += msgs.EXPAND_DETAIL_UNKNOWN.text(names=", ".join(d.unknown))
    return detail


def _print_plain(agent: str, system: str | None, sections: list[Section]) -> None:
    """The expanded text as it is sent: the system prompt whole, or the one
    file. With turns or more than one file, each piece is under a line naming
    its role and origin."""
    out = sys.stdout
    pieces = [("system", agent, system)] if system is not None else []
    pieces += [(section.role, _shown(section.origin), section.text)
               for section in sections if section.role != "system" and section.sent]
    if len(pieces) == 1:
        text = pieces[0][2]
        out.write(text)
        if out.isatty() and not text.endswith("\n"):
            out.write("\n")
        return
    for role, origin, text in pieces:
        out.write(msgs.EXPAND_SECTION.text(role=role, origin=origin) + "\n")
        out.write(text if text.endswith("\n") else text + "\n")


def _print_trace(sections: list[Section]) -> None:
    out = sys.stdout
    count, seconds = 0, 0.0
    for section in sections:
        out.write(msgs.EXPAND_SECTION.text(role=section.role, origin=_shown(section.origin)) + "\n")
        text = section.text
        out.write(text if text.endswith("\n") or not text else text + "\n")
        if section.directives:
            out.write("\n")
        for d, line in zip(section.directives, section.lines, strict=True):
            out.write(msgs.EXPAND_DIRECTIVE.text(line=line, status=d.status, seconds=_seconds(d.seconds),
                                                 source=_one_line(d.source), detail=_detail(d)) + "\n")
            count += 1
            seconds += d.seconds
        if section.note:
            out.write("  " + section.note + "\n")
        out.write("\n")
    out.write(msgs.EXPAND_TRACE_TOTAL.text(count=count, seconds=_seconds(seconds)) + "\n")


def _print_json(settled: run_assembly.SettledRun, mode: str, system: str | None, sections: list[Section]) -> None:
    cfg = settled.config
    record = {
        "mode": mode,
        "agent": cfg.agent_id,
        "model": cfg.model,
        "provider": cfg.provider_id,
        "cwd": str(Path.cwd()),
        "inline_code": bool(getattr(cfg, "allow_inline_code", False)),
        "sections": [
            {
                "role": section.role,
                "origin": section.origin,
                "text": section.text,
                "note": section.note,
                "sent": section.sent,
                "directives": [
                    {
                        "line": line, "source": d.source, "kind": d.kind, "name": d.name, "status": d.status,
                        "output": d.output, "reason": d.reason, "exit_code": d.exit_code, "stderr": d.stderr,
                        "seconds": round(d.seconds, 6), "unknown": list(d.unknown),
                    }
                    for d, line in zip(section.directives, section.lines, strict=True)
                ],
            }
            for section in sections
        ],
    }
    if system is not None:
        record["system"] = system
    turns = [section for section in sections if section.role in ("user", "assistant") and section.sent]
    if turns:
        record["messages"] = [{"role": section.role, "content": section.text} for section in turns]
    print(json.dumps(record, indent=2, ensure_ascii=False))
