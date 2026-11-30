"""`js --bench AGENT`: run an agent over its benchmark cases and print one row per case."""

from __future__ import annotations

import argparse
import contextlib
import copy
import io
import json
import os
import re
import sys
import time
from dataclasses import replace
from pathlib import Path

from . import (
    agent_messages,
    config,
    debug_trace,
    headless,
    jail,
    memory,
    messages as msgs,
    output,
    owning_loop,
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


def _bench_row_line(row: dict) -> msgs.Said:
    if not row.get("ok"):
        return msgs.BENCH_FAILED.said(name=row["name"], error=row.get("error") or "failed")
    ttft = f"{row['ttft_s'] * 1000:.0f}ms" if row.get("ttft_s") is not None else "—"
    return msgs.BENCH_ROW.said(name=row["name"], tokens=row.get("output_tokens", 0),
                               tps=row.get("tok_per_s", 0.0), ttft=ttft, wall=row.get("wall_s") or 0.0)


def run_bench_mode(args: argparse.Namespace, sources: InvocationSources) -> int:
    """`js --bench AGENT`. It runs AGENT, so --agent, --commit or --compact
    beside it exits 2."""
    if args.commit or args.compact or args.agent:
        msgs.warn(msgs.BENCH_EXCLUSIVE)
        return 2
    return run_agent_bench(args.bench, args, sources)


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


def run_bench(bench_agent: str, *, model: str | None, reasoning: str | None,
               maxout: int | None, quiet: bool, sources: InvocationSources,
               stats_json: str | None, stats_csv: str | None,
               debug: bool = False, save_session: bool = True, prepared: Config | None = None) -> int:
    """Run an agent's NN-benchmark.md turns, each on a clean slate (fresh
    context), measuring TTFT / tok-s / turn time. The persona (NN-prompt.md +
    agent.yaml) is rebuilt into each benchmark's head; benchmarks never see
    each other. The setup exchange and each benchmark are saved as chats of
    their own by default, kind `bench`, filed in the start directory's project: each
    one's session, screen log and request trace are in its directory.

    `BENCH_FRESH_DIR run` works in a new directory under the run's directory,
    `benchmark` gives every benchmark a new directory of its own inside that
    one; the system prompt is expanded in each new directory. The run's directory
    stays the jail under `-C`, so what it holds is shared by all of them."""
    place = _Place()
    try:
        return _run_bench(bench_agent, model=model, reasoning=reasoning, maxout=maxout, quiet=quiet,
                          sources=sources, stats_json=stats_json, stats_csv=stats_csv, debug=debug,
                          save_session=save_session, place=place, prepared=prepared)
    finally:
        place.restore()


def _run_bench(bench_agent: str, *, model: str | None, reasoning: str | None,
               maxout: int | None, quiet: bool, sources: InvocationSources,
               stats_json: str | None, stats_csv: str | None,
               debug: bool, save_session: bool, place: _Place, prepared: Config | None) -> int:
    try:
        agent_id = validate_agent_id(bench_agent)
    except (ValueError, OSError) as e:
        msgs.warn(msgs.FAILED, error=e)
        return 2
    reasoning_override = None
    if reasoning is not None:
        reasoning_override, effort_error = setting_values.validate_cli_reasoning(reasoning)
        if effort_error is not None:
            msgs.warn(msgs.BAD_REASONING, value=reasoning, error=effort_error)
            return 2
    try:
        if prepared is None:
            cfg = config.from_env(save_session=False, inherit_session=False, sources=sources, agent_id=agent_id)
        else:
            cfg = replace(prepared, session_file=Path(os.devnull), project_dir=place.start)
    except ValueError as e:
        msgs.warn(msgs.FAILED, error=e)
        return 2
    fresh = str(settings.knob(getattr(cfg, "settings", None), "BENCH_FRESH_DIR") or "off").strip().lower()
    if fresh not in FRESH_DIR_MODES:
        msgs.warn(msgs.FAILED, error=msgs.BENCH_FRESH_DIR_VALUES.said(value=fresh, values=", ".join(FRESH_DIR_MODES)))
        return 2
    try:
        settled = run_assembly.settle(cfg, model=model, reasoning=reasoning_override, config_pins=True,
                                      expand_prompt=False)
    except run_assembly.RunNotSettled as e:
        msgs.warn(msgs.FAILED, error=P.format_prompt_load_error(cfg, e.cause) if e.loading else e.cause)
        return 2
    except (FileNotFoundError, ValueError) as e:
        msgs.warn(msgs.FAILED, error=e)
        return 2
    try:
        benchmarks = P.load_benchmarks(cfg.prompts_dir)
    except (FileNotFoundError, ValueError) as e:
        msgs.warn(msgs.FAILED, error=P.format_prompt_load_error(cfg, e))
        return 2

    if not benchmarks:
        msgs.warn(msgs.NO_BENCHMARKS, agent=agent_id)
        return 2

    cfg = replace(settled.config, settings={**settled.config.settings, "REASONING_DISPLAY": 3,
                                            "TOOLS_DISPLAY": 3, "TOOLS_QUIET": [], "SHELL_QUIET": [],
                                            "MARKDOWN": False})
    prompt_spec = settled.prompt_spec
    events = headless.active
    if events is not None:
        events.emit("start", version=headless.SCHEMA_VERSION, agent=agent_id,
                    model=cfg.model, provider=cfg.provider_id)
    # The resolved OUTPUT_TOKENS_MAX: agent.yaml's max_tokens is one of its layers.
    agent_default_max = cfg.max_output_tokens
    run_dir = None
    if fresh != "off":
        try:
            run_dir = place.enter(place.start / _run_dir_name(agent_id, cfg.model), cfg)
            cfg = replace(cfg, project_dir=run_dir)
        except (OSError, jail.JailError) as e:
            msgs.warn(msgs.FAILED, error=e)
            return 2
        if not quiet:
            msgs.warn(msgs.BENCH_DIRECTORY, name="run", directory=run_dir)

    live = getattr(cfg, "settings", {}) or {}

    class _Chat:
        """One setup or case, with its own tools and optional saved chat."""

        def __init__(self, turn_cfg: Config) -> None:
            self.context = ToolContext(cwd=Path.cwd())
            self.cfg = turn_cfg
            self.lease = self.trace = self.screen = None
            if save_session:
                session = session_store.claim(cfg.sessions_dir, "bench")
                self.cfg = replace(turn_cfg, session_file=session)
                self.lease = session_catalog.acquire_session(session)
                start = getattr(session_catalog.session_leases, "start", None) or {}
                active = jail.active() if prepared is not None else None
                session_catalog.record_session_start(session, cwd=active.root if active else self.context.cwd,
                                                     agent=agent_id, model=cfg.model,
                                                     provider=cfg.provider_id, mode="bench",
                                                     command=start.get("command"))
                autolog = debug_trace.debug_autolog_path(self.cfg, live)
                self.trace = debug_trace.open_debug_trace_sink([autolog] if autolog is not None else [])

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

        def finish(self, pending: list[dict] | None = None) -> None:
            try:
                if save_session and pending is not None:
                    memory.persist_messages(self.cfg.session_file, pending, stamp=memory.config_stamp(self.cfg))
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

    rows: list[dict] = []
    setup_messages: list[dict] = []
    setup_stats: list[dict] = []
    setup_tools = _BenchTools()
    started = time.time()
    setup_chat = None
    if prompt_spec.exchanges:
        setup_chat = _Chat(cfg)
        try:
            setup_chat.record_workspace()
            telemetry = setup_chat.telemetry(setup_tools)
            with redirect(setup_chat, telemetry):
                setup_spec = setup_chat.expand()
                owning_loop.run_owning_loop(agent_messages.initialize(
                    setup_chat.cfg, setup_spec, setup_messages, telemetry, save=save_session, trace_override=True,
                    **turn_options(setup_chat, maxout if maxout is not None else agent_default_max, setup_stats),
                ))
        except (KeyboardInterrupt, Exception) as e:
            if isinstance(e, KeyboardInterrupt):
                return 130
            if isinstance(e, snippets.SnippetError):
                raise
            msgs.warn(msgs.FAILED, error=f"{type(e).__name__}: {e}")
            return 1
        finally:
            setup_chat.finish()

    setup_row = None
    if setup_chat is not None:
        setup_row = {"name": "setup", "ok": True, "tools": setup_tools.names,
                     **stats.summarize_calls(setup_stats, wall_s=time.time() - started), "session": setup_chat.name}
        if setup_stats:
            msgs.say_said(_bench_row_line(setup_row), file=sys.stderr)

    interrupted = False
    for bench in benchmarks:
        # max_tokens: --max-out wins; else per-benchmark frontmatter (already
        # -1 -> None=uncapped); else the agent default from agent.yaml.
        if maxout is not None:
            eff_max = maxout
        elif bench.max_tokens_set:
            eff_max = bench.max_tokens
        else:
            eff_max = agent_default_max
        prompt_text = bench.prompt
        bench_cfg, directory = cfg, run_dir
        messages = copy.deepcopy(setup_messages)
        call_stats: list[dict] = []
        tool_names = _BenchTools()
        ok, err = True, None
        t_wall = time.time()
        chat = None
        try:
            if fresh == "benchmark":
                directory = place.enter(run_dir / bench.name, cfg)
                bench_cfg = replace(cfg, project_dir=directory)
            chat = _Chat(bench_cfg)
            telemetry = chat.telemetry(tool_names)
            with redirect(chat, telemetry):
                chat.record_workspace()
                bench_system = chat.expand().system

                async def run_benchmark():
                    nonlocal prompt_text
                    prompt_text = P.expand_agent_text(bench.prompt, chat.cfg)
                    if not quiet:
                        first = (prompt_text.splitlines() or [""])[0][:80]
                        msgs.warn(msgs.BENCH_START, name=bench.name, prompt=first)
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
            interrupted, ok, err = True, False, "interrupted"
        except snippets.SnippetError:
            raise
        except Exception as e:  # noqa: BLE001
            ok, err = False, f"{type(e).__name__}: {e}"
        finally:
            if chat is not None:
                chat.finish(messages)
        row = {
            "name": bench.name, "prompt": prompt_text, "max_tokens": eff_max,
            "ok": ok, "error": err, "tools": tool_names.names, "session": chat.name if chat is not None else None,
            **stats.summarize_calls(call_stats, wall_s=time.time() - t_wall),
        }
        if directory is not None:
            row["directory"] = str(directory)
        rows.append(row)
        msgs.say_said(_bench_row_line(row), file=sys.stderr)
        if interrupted:
            break

    payload = {"agent": agent_id, "model": cfg.model, "provider": cfg.provider_id, "benchmarks": rows}
    if setup_row is not None:
        payload["setup"] = setup_row
    stats_ok = stats.write_requested(place.start / stats_json if stats_json else None,
                                     place.start / stats_csv if stats_csv else None,
                                     payload, rows, announce=True)
    if events is not None:
        events.result = payload
    elif not stats_json and not stats_csv:
        print(json.dumps(payload, indent=2, default=str))
    return 130 if interrupted else 1 if not stats_ok or any(not row["ok"] for row in rows) else 0

