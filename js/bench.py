"""`js --bench SELECTOR`: run benchmark agents over their cases, one after
another, and print one row per case.

A selector is comma-separated items, each AGENT[:PICK]. AGENT is an agent id
(`codebench3`, `benchmarks/web-art`) or a glob over agent ids, each `/` part
matched on its own (`benchmarks/*`, `benchmarks/web*`): every agent it matches
that has benchmark files, in name order. PICK is NN or NN..MM, inclusive, by
the number a benchmark's file name starts with. `--bench` may be given more
than once; every item runs in the order given, with the same model and flags.

A saved run is a directory of its own in the start directory's project,
`bench-YYYY-MM-DD-HH-MM[-N]`, holding one chat per benchmark and per setup
exchange, named `<agent slug>-<file stem>` (`paths.agent_slug`; `-2`, `-3`
for a benchmark the selector names again). Each chat ends with a
`bench_result:` mark holding its stats row (`memory.record_bench_result`).
`--session RUN` runs the selector in that run again: a benchmark whose last
result is ok is skipped, one that has a chat without an ok result is continued
from its chat in its own directory, and the rest run fresh.
"""

from __future__ import annotations

import argparse
import contextlib
import copy
import fnmatch
import io
import json
import os
import re
import shlex
import sys
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from . import (
    agent_messages,
    command_line,
    config,
    debug_trace,
    headless,
    jail,
    memory,
    messages as msgs,
    output,
    owning_loop,
    paths,
    persona as P,
    run_assembly,
    runtime,
    session_catalog,
    session_store,
    setting_choices,
    setting_values,
    settings,
    snippets,
    stats,
    transcript as transcript_mod,
)
from .config import (
    Config,
    InvocationSources,
    events_log,
    validate_agent_id,
)
from .toolkit.core import ToolContext
from .toolkit.subagents import close_child_tools


class _BenchHalt(Exception):
    """A benchmark body whose expansion ends in %%HALT%%: the case is not sent."""


class _BenchTools:
    """Reserve model call order before parallel tools report their outcomes."""

    outcomes = frozenset({"tool_ok", "tool_error", "tool_exception", "tool_invalid", "tool_call_refused", "tool_unknown"})

    def __init__(self) -> None:
        self.entries: list[list] = []
        self.calls: dict[str, list] = {}

    def event(self, kind: str, fields: dict) -> None:
        call_id = fields.get("call_id")
        if kind == "tool_scheduled":
            entry = [str(fields["tool"]), False]
            self.entries.append(entry)
            self.calls[call_id] = entry
        elif kind in self.outcomes:
            name = ("?" if kind == "tool_unknown" else "") + str(fields["tool"])
            entry = self.calls.get(call_id) if call_id else None
            if entry is None:
                self.entries.append([name, True])
            else:
                entry[:] = [name if not entry[0].startswith("?") else entry[0], True]

    @property
    def names(self) -> list[str]:
        return [name for name, finished in self.entries if finished]


def _bench_row_line(row: dict, label: str) -> msgs.Said:
    if not row.get("ok"):
        return msgs.BENCH_FAILED.said(name=label, error=row.get("error") or "failed")
    ttft = f"{row['ttft_s'] * 1000:.0f}ms" if row.get("ttft_s") is not None else "—"
    return msgs.BENCH_ROW.said(name=label, tokens=row.get("output_tokens", 0),
                               tps=row.get("tok_per_s", 0.0), ttft=ttft, wall=row.get("wall_s") or 0.0)


# --- Selectors -----------------------------------------------------------------

_GLOB = re.compile(r"[*?\[]")
_PICK = re.compile(r"(\d+)(?:\.\.(\d+))?")
_DASH_RANGE = re.compile(r"(\d+)-(\d+)")
_NUMBERED = re.compile(r"(\d+)[-_]")


@dataclass(frozen=True)
class Block:
    """One agent's benchmarks, run one after another after one setup exchange."""
    agent: str
    benchmarks: tuple[P.Benchmark, ...]


def benchmark_number(bench: P.Benchmark) -> int | None:
    """The NN a benchmark's file name starts with (`07` of
    `07-tiny-planetarium-benchmark`), None for a file without one."""
    match = _NUMBERED.match(bench.name)
    return int(match[1]) if match else None


def _parse_pick(item: str, text: str) -> tuple[int, int]:
    match = _PICK.fullmatch(text)
    if match is None:
        dash = _DASH_RANGE.fullmatch(text)
        if dash is not None:
            raise ValueError(msgs.BENCH_PICK_DASH.text(item=item, pick=text, range=f"{dash[1]}..{dash[2]}"))
        raise ValueError(msgs.BENCH_PICK_INVALID.text(item=item, pick=text))
    low = int(match[1])
    high = int(match[2]) if match[2] is not None else low
    if high < low:
        raise ValueError(msgs.BENCH_PICK_BACKWARDS.text(item=item, pick=text))
    return low, high


def _agent_benchmarks(agent: str) -> list[P.Benchmark]:
    return P.load_benchmarks(paths.agent_dirs(agent))


def _matching_agents(pattern: str) -> list[str]:
    """Every agent id `pattern` matches, part by part between the `/`s."""
    parts = pattern.split(paths.AGENT_SEP)
    return [name for name in paths.agent_names()
            if len(names := name.split(paths.AGENT_SEP)) == len(parts)
            and all(fnmatch.fnmatchcase(part, glob) for part, glob in zip(names, parts, strict=True))]


def _picked(item: str, agent: str, benchmarks: list[P.Benchmark],
            pick: tuple[int, int] | None) -> tuple[P.Benchmark, ...]:
    if pick is None:
        return tuple(benchmarks)
    by_number: dict[int, list[str]] = {}
    for bench in benchmarks:
        number = benchmark_number(bench)
        if number is not None:
            by_number.setdefault(number, []).append(bench.name)
    for number, names in sorted(by_number.items()):
        if len(names) > 1:
            raise ValueError(msgs.BENCH_PICK_DUPLICATE.text(item=item, agent=agent, number=f"{number:02d}",
                                                            files=", ".join(names)))
    low, high = pick
    chosen = tuple(bench for bench in benchmarks
                   if (number := benchmark_number(bench)) is not None and low <= number <= high)
    if not chosen:
        numbers = ", ".join(f"{number:02d}" for number in sorted(by_number)) or "none"
        raise ValueError(msgs.BENCH_PICK_NONE.text(item=item, agent=agent, numbers=numbers))
    return chosen


def select(selectors: Iterable[str]) -> list[Block]:
    """The benchmarks `selectors` name, in the order they name them. An item
    after one of the same agent joins its block. ValueError for an item that
    names nothing to run (see the module docstring for the grammar)."""
    blocks: list[Block] = []
    for selector in selectors:
        for raw in selector.split(","):
            item = raw.strip()
            if not item:
                raise ValueError(msgs.BENCH_SELECTOR_EMPTY.text(selector=selector))
            agent, colon, pick_text = item.partition(":")
            pick = _parse_pick(item, pick_text) if colon else None
            if _GLOB.search(agent):
                found = [(name, benchmarks) for name in _matching_agents(agent)
                         if (benchmarks := _agent_benchmarks(name))]
                if not found:
                    raise ValueError(msgs.BENCH_GLOB_NONE.text(item=item, pattern=agent))
            else:
                validate_agent_id(agent)
                benchmarks = _agent_benchmarks(agent)
                if not benchmarks:
                    directories = paths.agent_dirs(agent)
                    if not any(directory.is_dir() for directory in directories):
                        raise ValueError(f"unknown agent {agent!r}; searched " + paths.searched(roots=directories))
                    raise ValueError(msgs.NO_BENCHMARKS.text(agent=agent))
                found = [(agent, benchmarks)]
            for name, benchmarks in found:
                chosen = _picked(item, name, benchmarks, pick)
                if blocks and blocks[-1].agent == name:
                    blocks[-1] = Block(name, blocks[-1].benchmarks + chosen)
                else:
                    blocks.append(Block(name, chosen))
    return blocks


def selected_agents(selectors: Iterable[str]) -> list[str]:
    """Each agent `selectors` run, once, in the order they first run it."""
    return list(dict.fromkeys(block.agent for block in select(selectors)))


# --- Running -------------------------------------------------------------------

def run_bench_mode(args: argparse.Namespace, sources: InvocationSources) -> int:
    """`js --bench SELECTOR`. It runs the agents it names, so --agent,
    --commit or --compact beside it exits 2."""
    if args.commit or args.compact or args.agent:
        msgs.warn(msgs.BENCH_EXCLUSIVE)
        return 2
    return run_bench(args.bench, model=args.model, reasoning=args.reasoning,
                     maxout=args.max_out, quiet=args.quiet, sources=sources,
                     stats_json=args.stats_json, stats_csv=args.stats_csv,
                     debug=args.debug, save_session=not args.no_save, session=args.session)


def run_agent_bench(agent: str, args: argparse.Namespace, sources: InvocationSources) -> int:
    """Benchmark `agent` with the model, reasoning, output cap, quiet, stats and
    debug flags of the command line."""
    return run_bench(agent, model=args.model, reasoning=args.reasoning,
                     maxout=args.max_out, quiet=args.quiet, sources=sources,
                     stats_json=args.stats_json, stats_csv=args.stats_csv,
                     debug=args.debug, save_session=not args.no_save)


FRESH_DIR_MODES = setting_choices.FRESH_DIR_MODES


class _Place:
    """Create and enter directories for a suite's prompt directives."""

    def __init__(self) -> None:
        self.start = Path.cwd()

    def enter(self, directory: Path, cfg: Config) -> Path:
        candidate, n = directory, 1
        active = jail.active()
        while True:
            target = active.confine(candidate, write=True, setting=cfg.jail_bind, hide=cfg.jail_hide) if active else candidate
            try:
                target.mkdir(parents=True)
                break
            except FileExistsError:
                n += 1
                candidate = directory.with_name(f"{directory.name}-{n}")
        os.chdir(target)
        return Path.cwd()

    def restore(self) -> None:
        os.chdir(self.start)


def _run_dir_name(agent_id: str, model: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", f"{agent_id}-{model}").strip("-")
    return f"{time.strftime('%Y-%m-%dT%H%M%S')}-{slug}"


def _has_record(session_file: Path | None) -> bool:
    """Whether an earlier run left `session_file` with anything in it."""
    return session_file is not None and session_file.is_file() and session_file.stat().st_size > 0


def _recorded_cwd(session_file: Path) -> Path | None:
    """The directory a saved bench chat worked in: its last workspace mark's,
    else its start record's."""
    mark = memory.last_workspace(session_file) or {}
    cwd = mark.get("cwd") or session_store.started_in(session_file)
    return Path(cwd) if cwd else None


def run_bench(selectors: str | Sequence[str], *, model: str | None, reasoning: str | None,
              maxout: int | None, quiet: bool, sources: InvocationSources,
              stats_json: str | None, stats_csv: str | None,
              debug: bool = False, save_session: bool = True, prepared: Config | None = None,
              session: str | None = None) -> int:
    """Run the NN-benchmark.md turns `selectors` name (module docstring), each
    on a clean slate (fresh context), measuring TTFT / tok-s / turn time. The
    persona (NN-prompt.md + agent.yaml) is rebuilt into each benchmark's
    head; benchmarks never see each other. An agent's setup exchange and each
    benchmark are saved as chats of their own by default, in the run's
    directory, kind `bench`, filed in the start directory's project: each
    one's session, screen log and request trace are in its directory.
    `session` names an earlier run to finish.

    `BENCH_FRESH_DIR run` works in a new directory under the run's directory,
    `benchmark` gives every benchmark a new directory of its own inside that
    one; the system prompt is expanded in each new directory. The run's directory
    stays the jail under `-C`, so what it holds is shared by all of them.

    `prepared` is the config of a REPL window's agent: that agent's
    benchmarks from its own directories, `selectors` its id."""
    selectors = [selectors] if isinstance(selectors, str) else list(selectors)
    reasoning_override = None
    if reasoning is not None:
        reasoning_override, effort_error = setting_values.validate_cli_reasoning(reasoning)
        if effort_error is not None:
            msgs.warn(msgs.BAD_REASONING, value=reasoning, error=effort_error)
            return 2
    place = _Place()
    try:
        if prepared is None:
            plan = select(selectors)
        else:
            agent_id = validate_agent_id(selectors[0])
            plan = [Block(agent_id, tuple(P.load_benchmarks(prepared.prompts_dir)))]
            if not plan[0].benchmarks:
                raise ValueError(msgs.NO_BENCHMARKS.text(agent=agent_id))
        sessions = prepared.sessions_dir if prepared is not None else session_store.project_folder(place.start)
        directory = None
        if session is not None:
            directory = session_store.find_run(session, sessions, place.start)
            if directory is None:
                raise ValueError(msgs.BENCH_RUN_NOT_FOUND.text(session=session))
    except (FileNotFoundError, ValueError, OSError) as e:
        msgs.warn(msgs.FAILED, error=e)
        return 2
    run = _Run(selectors, plan, model=model, reasoning=reasoning_override, maxout=maxout, quiet=quiet,
               sources=sources, stats_json=stats_json, stats_csv=stats_csv, save_session=save_session,
               place=place, prepared=prepared, sessions=sessions, directory=directory)
    try:
        return run.run()
    finally:
        place.restore()


def _member_names(plan: list[Block]) -> list[tuple[str, list[str]]]:
    """Each block's setup chat name and its benchmarks' chat names: the
    agent's slug and the file stem, `-2`, `-3` for one named again."""
    seen: dict[str, int] = {}

    def name(base: str) -> str:
        seen[base] = seen.get(base, 0) + 1
        return base if seen[base] == 1 else f"{base}-{seen[base]}"

    members = []
    for block in plan:
        slug = paths.agent_slug(block.agent)
        members.append((name(f"{slug}-setup"), [name(f"{slug}-{bench.name}") for bench in block.benchmarks]))
    return members


class _Run:
    """One `js --bench` invocation: its blocks one after another, the rows
    they make, and the run directory its chats are filed in."""

    def __init__(self, selectors: list[str], plan: list[Block], *, model: str | None, reasoning: str | None,
                 maxout: int | None, quiet: bool, sources: InvocationSources, stats_json: str | None,
                 stats_csv: str | None, save_session: bool, place: _Place, prepared: Config | None,
                 sessions: Path, directory: Path | None) -> None:
        self.selectors, self.plan = selectors, plan
        self.model, self.reasoning, self.maxout, self.quiet = model, reasoning, maxout, quiet
        self.sources, self.stats_json, self.stats_csv = sources, stats_json, stats_csv
        self.save_session, self.place, self.prepared = save_session, place, prepared
        self.sessions, self.directory = sessions, directory
        self.events = headless.active
        self.members = _member_names(plan)
        self.multi = len({block.agent for block in plan}) > 1
        self.rows: list[dict] = []
        self.setups: list[dict] = []
        self.ran_model = self.ran_provider = None
        self.started = False
        self.interrupted = False
        # Whether a benchmark of the plan did not finish ok: the run has more to do.
        self.unfinished = False

    def member_file(self, member: str) -> Path | None:
        """Where the run keeps chat `member`, None before it has a directory."""
        return None if self.directory is None else self.directory / member / session_store.SESSION_FILE

    def claim_member(self, member: str) -> Path:
        """Chat `member`'s session file, the run's directory claimed first."""
        if self.directory is None:
            self.directory = session_store.claim_dir(self.sessions, "bench")
        return session_store.named(self.directory, member)

    def label(self, agent: str, name: str, *, resumed: bool = False) -> str:
        label = f"{agent} {name}" if self.multi else name
        return msgs.BENCH_RESUMED.text(name=label) if resumed else label

    def run(self) -> int:
        code = None
        for block, (setup_member, bench_members) in zip(self.plan, self.members, strict=True):
            code = self._block(block, setup_member, bench_members)
            if code is not None or self.interrupted:
                break
        return self._finish(code)

    def _finish(self, code: int | None) -> int:
        stats_ok = True
        if self.rows or self.setups:
            payload = {"agent": ",".join(self.selectors), "model": self.ran_model, "provider": self.ran_provider,
                       "session": self.directory.name if self.directory is not None and self.save_session else None,
                       "benchmarks": self.rows}
            if len(self.setups) == 1:
                payload["setup"] = self.setups[0]
            elif self.setups:
                payload["setups"] = self.setups
            start = self.place.start
            stats_ok = stats.write_requested(start / self.stats_json if self.stats_json else None,
                                             start / self.stats_csv if self.stats_csv else None,
                                             payload, self.rows, announce=True, fields=stats.BENCH_ROW_FIELDS)
            if self.events is not None:
                self.events.result = payload
            elif not self.stats_json and not self.stats_csv:
                print(json.dumps(payload, indent=2, default=str))
        if self.save_session and self.directory is not None and (self.unfinished or self.interrupted):
            msgs.warn(msgs.RESUME_HINT, command=shlex.join(self._resume_words()))
        if self.interrupted:
            return 130
        if code is not None:
            return code
        return 1 if not stats_ok or any(not row["ok"] for row in self.rows) else 0

    # The options a resume command leaves out of this run's command line:
    # what names the benchmarks and the run, and what is no benchmark input.
    _NOT_RESUMED = frozenset({"bench", "agent", "session", "session_key", "last", "prompt", "last_prompt",
                              "files", "loop", None})

    def _resume_words(self) -> list[str]:
        words = ["js"]
        for selector in self.selectors:
            words += ["--bench", selector]
        for arg in command_line.read(command_line.INVOKED):
            if arg.dest not in self._NOT_RESUMED:
                words += arg.words
        if paths.custom_home():
            words += ["--home", str(paths.home())]
        return [*words, "--session", self.directory.name]

    def _block(self, block: Block, setup_member: str, bench_members: list[str]) -> int | None:
        """Run one agent's setup and benchmarks. An exit code when the run
        stops here: the agent does not settle, or its setup fails."""
        agent_id, place, prepared, quiet = block.agent, self.place, self.prepared, self.quiet
        save_session, maxout = self.save_session, self.maxout
        os.chdir(place.start)
        try:
            if prepared is None:
                cfg = config.from_env(save_session=False, inherit_session=False, sources=self.sources,
                                      agent_id=agent_id)
            else:
                cfg = replace(prepared, session_file=Path(os.devnull), project_dir=place.start)
        except ValueError as e:
            msgs.warn(msgs.FAILED, error=e)
            self.unfinished = True
            return 2
        # A benchmark measures the agent as its own files define it: the
        # operator's JS.md and a repo's AGENTS.md are not part of the case.
        cfg = replace(cfg, agents_files=())
        fresh = str(settings.knob(getattr(cfg, "settings", None), "BENCH_FRESH_DIR") or "off").strip().lower()
        if fresh not in FRESH_DIR_MODES:
            msgs.warn(msgs.FAILED, error=msgs.BENCH_FRESH_DIR_VALUES.said(value=fresh, values=", ".join(FRESH_DIR_MODES)))
            return 2
        try:
            settled = run_assembly.settle(cfg, model=self.model, reasoning=self.reasoning, config_pins=True,
                                          expand_prompt=False)
        except run_assembly.RunNotSettled as e:
            msgs.warn(msgs.FAILED, error=P.format_prompt_load_error(cfg, e.cause) if e.loading else e.cause)
            self.unfinished = True
            return 2
        except (FileNotFoundError, ValueError) as e:
            msgs.warn(msgs.FAILED, error=e)
            self.unfinished = True
            return 2

        cfg = replace(settled.config, settings={**settled.config.settings, "REASONING_DISPLAY": 3,
                                                "TOOLS_DISPLAY": 3, "TOOLS_QUIET": [], "SHELL_QUIET": [],
                                                "MARKDOWN": False})
        prompt_spec = settled.prompt_spec
        events = self.events
        if events is not None and not self.started:
            events.emit("start", version=headless.SCHEMA_VERSION, agent=agent_id,
                        model=cfg.model, provider=cfg.provider_id)
        self.started = True
        if self.ran_model is None:
            self.ran_model, self.ran_provider = cfg.model, cfg.provider_id
        # The resolved OUTPUT_TOKENS_MAX: agent.yaml's max_tokens is one of its layers.
        agent_default_max = cfg.max_output_tokens
        run_dir = None
        if fresh != "off":
            run_dir = self._earlier_run_dir(fresh, setup_member, bench_members)
            try:
                if run_dir is None:
                    run_dir = place.enter(place.start / _run_dir_name(agent_id, cfg.model), cfg)
                else:
                    os.chdir(run_dir)
                cfg = replace(cfg, project_dir=run_dir)
            except (OSError, jail.JailError) as e:
                msgs.warn(msgs.FAILED, error=e)
                self.unfinished = True
                return 2
            if not quiet:
                msgs.warn(msgs.BENCH_DIRECTORY, name="run", directory=run_dir)

        live = getattr(cfg, "settings", {}) or {}
        run = self

        class _Chat:
            """One setup or case, with its own tools and optional saved chat.
            `resumed` is a chat an earlier run of this run left: its history
            is read back, and its start record is not written again."""

            def __init__(self, turn_cfg: Config, member: str, resumed: bool) -> None:
                self.context = ToolContext(cwd=Path.cwd())
                self.cfg = turn_cfg
                self.lease = self.trace = self.screen = None
                self.earlier = run.member_file(member) if resumed else None
                if save_session:
                    session = run.claim_member(member)
                    self.cfg = replace(turn_cfg, session_file=session)
                    self.lease = session_catalog.acquire_session(session)
                    if not resumed:
                        start = getattr(session_catalog.session_leases, "start", None) or {}
                        active = jail.active() if prepared is not None else None
                        session_catalog.record_session_start(session, cwd=active.root if active else self.context.cwd,
                                                             agent=agent_id, model=cfg.model,
                                                             provider=cfg.provider_id, mode="bench",
                                                             command=start.get("command"))
                    autolog = debug_trace.debug_autolog_path(self.cfg, live)
                    self.trace = debug_trace.open_debug_trace_sink([autolog] if autolog is not None else [])
                # What an earlier run saved of this chat's conversation.
                self.history = memory.load_replay_messages(self.earlier) if self.earlier is not None else []

            def record_workspace(self) -> None:
                if prepared is None or not save_session:
                    return
                active = jail.active()
                memory.append_workspace_mark(
                    self.cfg.session_file, root=str(active.root) if active else None,
                    cwd=str(Path.cwd()), binds=[bind.spec() for bind in active.added] if active else [],
                )

            def telemetry(self, tools: _BenchTools):
                telemetry = runtime.Telemetry(
                    debug_log=events_log(self.cfg.session_file, agent_id) if save_session and cfg.debug_log else None)
                telemetry.trace_sink = self.trace
                telemetry.event_observer = tools.event
                if save_session:
                    transcript_mod.sync_transcript_sink(self.cfg, live, telemetry)
                    self.screen = transcript_mod.transcript_sink(telemetry)
                if events is not None:
                    telemetry.sink = output.Fanout(output.sink_of(telemetry), headless.OutputEvents(events))
                return telemetry

            def expand(self) -> P.PromptSpec:
                spec = run_assembly.expand(prompt_spec, self.cfg)
                if save_session:
                    memory.record_prompt_seen(self.cfg.session_file, spec.source)
                    memory.append_system_prompt(self.cfg.session_file, spec.system)
                return spec

            def system(self) -> str:
                """The system prompt the chat was saved with, else one expanded now."""
                recorded = memory.load_system_prompt(self.earlier) if self.earlier is not None else None
                return recorded if recorded is not None else self.expand().system

            def finish(self, pending: list[dict] | None = None, result: dict | None = None) -> None:
                try:
                    if save_session and pending is not None:
                        memory.persist_messages(self.cfg.session_file, pending, stamp=memory.config_stamp(self.cfg))
                    if save_session and result is not None:
                        memory.record_bench_result(self.cfg.session_file, result)
                finally:
                    try:
                        close_child_tools(self.context)
                    finally:
                        if self.screen is not None:
                            self.screen.close()
                        if self.trace is not None:
                            self.trace.close()
                        if self.lease is not None:
                            self.lease.release()

            @property
            def name(self) -> str | None:
                return session_store.display_name(self.cfg.session_file) if save_session else None

        def turn_options(chat: _Chat, cap, calls):
            options = settled.turn_kwargs(max_output_override=cap, call_stats=calls)
            options["tool_context"] = chat.context
            if events is not None:
                options["event_sink"] = events.runtime_event
            return options

        @contextlib.contextmanager
        def redirect(chat: _Chat, telemetry):
            """stdout for one chat's turn: muted under -q, else on the terminal and
            teed into the chat's request trace and screen log."""
            if quiet:
                with contextlib.redirect_stdout(io.StringIO()):
                    yield
                return
            with transcript_mod.transcript_stdio(telemetry):
                if chat.trace is not None:
                    with contextlib.redirect_stdout(debug_trace.StdoutTee(sys.stdout, chat.trace)):
                        yield
                else:
                    yield

        # A benchmark no earlier run saved a message of starts from the setup.
        setup_messages: list[dict] = []
        setup_file = self.member_file(setup_member)
        earlier_setup = memory.bench_result(setup_file) if _has_record(setup_file) else None
        needs_setup = bool(prompt_spec.exchanges) and any(map(self._starts_over, bench_members))
        if needs_setup and earlier_setup is not None and earlier_setup.get("ok"):
            setup_messages = list(memory.load_replay_messages(setup_file))
            self.setups.append(earlier_setup)
        elif needs_setup:
            setup_stats: list[dict] = []
            setup_tools = _BenchTools()
            started = time.time()
            setup_chat = _Chat(cfg, setup_member, _has_record(setup_file))
            setup_row = None
            try:
                setup_chat.record_workspace()
                if setup_chat.earlier is not None and save_session:
                    # An earlier run's setup that did not finish is run again from the start.
                    memory.append_mark(setup_chat.cfg.session_file, "session_reset")
                telemetry = setup_chat.telemetry(setup_tools)
                with redirect(setup_chat, telemetry):
                    setup_spec = setup_chat.expand()
                    owning_loop.run_owning_loop(agent_messages.initialize(
                        setup_chat.cfg, setup_spec, setup_messages, telemetry, save=save_session,
                        trace_override=True,
                        **turn_options(setup_chat, maxout if maxout is not None else agent_default_max, setup_stats),
                    ))
                setup_row = {"name": "setup", "agent": agent_id, "ok": True, "tools": setup_tools.names,
                             **stats.summarize_calls(setup_stats, wall_s=time.time() - started),
                             "session": setup_chat.name}
            except (KeyboardInterrupt, Exception) as e:
                self.unfinished = True
                if isinstance(e, KeyboardInterrupt):
                    self.interrupted = True
                    return 130
                if isinstance(e, snippets.SnippetError):
                    raise
                msgs.warn(msgs.FAILED, error=f"{type(e).__name__}: {e}")
                return 1
            finally:
                setup_chat.finish(result=setup_row)
            self.setups.append(setup_row)
            if setup_stats:
                msgs.say_said(_bench_row_line(setup_row, self.label(agent_id, "setup")), file=sys.stderr)

        for bench, member in zip(block.benchmarks, bench_members, strict=True):
            earlier_file = self.member_file(member)
            resumed = _has_record(earlier_file)
            earlier = memory.bench_result(earlier_file) if resumed else None
            if earlier is not None and earlier.get("ok"):
                self.rows.append(earlier)
                msgs.warn(msgs.BENCH_SKIPPED, name=self.label(agent_id, bench.name), session=earlier.get("session"))
                continue
            label = self.label(agent_id, bench.name, resumed=resumed)
            # max_tokens: --max-out wins; else per-benchmark frontmatter (already
            # -1 -> None=uncapped); else the agent default from agent.yaml.
            if maxout is not None:
                eff_max = maxout
            elif bench.max_tokens_set:
                eff_max = bench.max_tokens
            else:
                eff_max = agent_default_max
            prompt_text = (earlier or {}).get("prompt") or bench.prompt
            bench_cfg, directory = cfg, run_dir
            messages = copy.deepcopy(setup_messages)
            call_stats: list[dict] = []
            tool_names = _BenchTools()
            ok, err = True, None
            t_wall = time.time()
            chat = None
            row = None
            try:
                if resumed:
                    # It works on in the directory its chat worked in.
                    recorded = _recorded_cwd(earlier_file)
                    if recorded is not None:
                        os.chdir(recorded)
                    if fresh == "benchmark":
                        directory = Path.cwd()
                        bench_cfg = replace(cfg, project_dir=directory)
                elif fresh == "benchmark":
                    directory = place.enter(run_dir / bench.name, cfg)
                    bench_cfg = replace(cfg, project_dir=directory)
                else:
                    os.chdir(run_dir or place.start)
                chat = _Chat(bench_cfg, member, resumed)
                telemetry = chat.telemetry(tool_names)
                with redirect(chat, telemetry):
                    chat.record_workspace()
                    if chat.history:
                        messages = chat.history
                        bench_system = chat.system()

                        async def run_benchmark():
                            if not quiet:
                                msgs.warn(msgs.BENCH_CONTINUE, name=label, session=chat.name or chat.earlier)
                            if messages[-1].get("role") not in ("user", "tool"):
                                note = snippets.render("bench-resume")
                                messages.append({"role": "user", "content": note})
                                sink = transcript_mod.transcript_sink(telemetry)
                                if sink is not None:
                                    sink.write_user(note)
                            await runtime.run_turn_async(
                                chat.cfg, bench_system, messages, telemetry, trace_override=True,
                                **turn_options(chat, eff_max, call_stats),
                            )
                    else:
                        bench_system = chat.expand().system

                        async def run_benchmark():
                            nonlocal prompt_text
                            prompt_text = P.expand_agent_text(
                                bench.prompt, chat.cfg,
                                parts=(P.PromptPart(str(bench.file), bench.prompt),) if bench.file else ())
                            if agent_messages.control_word(prompt_text) == agent_messages.HALT:
                                raise _BenchHalt
                            if not quiet:
                                first = (prompt_text.splitlines() or [""])[0][:80]
                                msgs.warn(msgs.BENCH_START, name=label, prompt=first)
                            messages.append({"role": "user", "content": prompt_text})
                            sink = transcript_mod.transcript_sink(telemetry)
                            if sink is not None:
                                sink.write_user(prompt_text)
                            await runtime.run_turn_async(
                                chat.cfg, bench_system, messages, telemetry, trace_override=True,
                                **turn_options(chat, eff_max, call_stats),
                            )

                    owning_loop.run_owning_loop(run_benchmark())
            except KeyboardInterrupt:
                self.interrupted, ok, err = True, False, "interrupted"
            except _BenchHalt:
                ok, err = False, "halted: the body ended in %%HALT%%; nothing was sent"
            except snippets.SnippetError:
                raise
            except Exception as e:  # noqa: BLE001
                ok, err = False, f"{type(e).__name__}: {e}"
            finally:
                row = {
                    "name": bench.name, "agent": agent_id, "prompt": prompt_text, "max_tokens": eff_max,
                    "ok": ok, "error": err, "tools": tool_names.names, "resumed": resumed,
                    "session": chat.name if chat is not None else None,
                    **stats.summarize_calls(call_stats, wall_s=time.time() - t_wall),
                }
                if directory is not None:
                    row["directory"] = str(directory)
                if chat is not None:
                    chat.finish(messages, row)
            self.rows.append(row)
            self.unfinished = self.unfinished or not ok
            msgs.say_said(_bench_row_line(row, label), file=sys.stderr)
            if self.interrupted:
                break
        return None

    def _starts_over(self, member: str) -> bool:
        """Whether benchmark chat `member` starts from the setup: no earlier
        run of this run saved a message of it."""
        file = self.member_file(member)
        return not _has_record(file) or not memory.load_replay_messages(file)

    def _earlier_run_dir(self, fresh: str, setup_member: str, bench_members: list[str]) -> Path | None:
        """The BENCH_FRESH_DIR directory an earlier run of this run made for
        this block: the one its setup or a benchmark of it worked in."""
        setup_file = self.member_file(setup_member)
        if _has_record(setup_file) and (cwd := _recorded_cwd(setup_file)) is not None:
            return cwd
        for member in bench_members:
            file = self.member_file(member)
            if _has_record(file) and (cwd := _recorded_cwd(file)) is not None:
                return cwd if fresh == "run" else cwd.parent
        return None
