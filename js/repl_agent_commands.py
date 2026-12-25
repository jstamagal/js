"""The REPL's agent commands: /tools and /skill, the tools and skills a turn
carries, and the main chat's change of agent (`go_on_as`)."""

from __future__ import annotations

import asyncio
import copy
import fnmatch
import json
import os
import shutil
from dataclasses import replace
from pathlib import Path

from . import (
    board,
    cli_options,
    compaction,
    config,
    exline,
    fset,
    login_defaults,
    memory as M,
    messages as msgs,
    paths,
    providers,
    repl_settings_commands,
    repl_state,
    routing,
    run_assembly,
    runtime,
    screen,
    session_catalog,
    session_store,
    skill_picker,
    snippets,
    supervisor,
    tool_calls,
    turn_settings,
)
from .config import Config
from .repl_state import Outcome, ReplState
from .toolkit import discovery, policy as tool_policy
from .toolkit.registry import (
    ToolRegistry,
    TurnToolSurface,
    build_default_registry,
    reload_descriptions,
)
from .turn_surface import SurfaceJournal


def _print_tool_chain(state: ReplState, cfg: Config) -> None:
    """Every tool with its resolved state and the chain entry that decided it."""
    full = run_assembly.registry_for(state.config_for_turn(cfg))
    try:
        config = tool_policy.load_tools_config()
        rules = tool_policy.expand(state.tool_selectors, config, f"agent {cfg.agent_id!r}")
    except tool_policy.ToolPolicyError as exc:
        msgs.say(msgs.FAILED, error=exc)
        return
    for row in tool_policy.render_table(tool_policy.resolve(full.tools, rules), config.bans):
        print(row)


def _next_surface(state: ReplState, cfg: Config) -> tuple[TurnToolSurface, SurfaceJournal, ToolRegistry]:
    """The surface the next turn builds (runtime.run_turn_async): the agent's
    tools on the live model, with the session's loads and `/tools` change
    restored; an MCP tool counts once the host knows it. Also the journal
    it was restored from, and every tool js has."""
    turn_cfg = state.config_for_turn(cfg)
    # What can run is judged as the turn judges it: on the turn's settings
    # (a keyed search tool by its API key, MODEL_POLICY), not on what the
    # last turn left on the shared context.
    context = copy.copy(runtime.T.STOCK_CONTEXT)
    turn_settings.install(context, turn_cfg)
    full = run_assembly.registry_for(turn_cfg)
    base = state.tool_registry if state.tool_registry is not None else full.select(state.tool_selectors, warn=False)
    base = base.with_public_aliases(tool_calls.resolve_alias_profile(
        getattr(turn_cfg, "settings", {}) or {}, turn_cfg.model, turn_cfg.provider_id, base))
    surface = base.runnable(context, turn_cfg.model)[0].lazy_surface(
        context.cwd, mcp_host=state.mcp_host, disabled_skills=turn_cfg.skills_disabled,
        pool=lambda name: full.runnable_tool(name, context, turn_cfg.model))
    journal = SurfaceJournal(turn_cfg.session_file, agent_id=turn_cfg.agent_id, registry=surface)
    surface.restore_known(journal.saved)
    return surface, journal, full


async def connect_eager_mcp(state: ReplState, cfg: Config) -> None:
    """Connect the session's eager MCP servers as the REPL starts, for the
    agent's tools as the next turn has them, under the jail settings that
    turn runs with; `state.mcp_eager_ready` is set when it is done. A server
    that does not start is said by the first turn."""
    try:
        surface = (await asyncio.to_thread(_next_surface, state, cfg))[0]
        context = runtime.T.STOCK_CONTEXT
        turn_settings.install(context, state.config_for_turn(cfg))
        if state.mcp_host is not None:
            state.mcp_host.tool_context = context
        await surface.connect_eager(say=False)
    except Exception:  # noqa: BLE001 - the first turn builds the same surface and says what is wrong
        pass
    finally:
        if state.mcp_eager_ready is not None:
            state.mcp_eager_ready.set()


def _settled_as(state: ReplState, cfg: Config, agent: str) -> run_assembly.SettledRun:
    """The main chat settled as ``agent``'s, as `run_assembly.settle_for` does
    for one reopened with --agent: it stays on its model (`Resume.stamp`) and
    effort. With nothing in it yet, on the model the run or the user named,
    else on ``agent``'s own, as a fresh one."""
    if cli_options.current().chat:
        cli_options.restore_chat(agent)
    now = state.config_for_turn(cfg)
    stamp, effort = M.config_stamp(now), run_assembly.stamped_effort(M.config_stamp(now))
    if not state.messages:
        effort, first = None, now.asks[0]
        if not (any(ask.source == routing.MODEL_FLAG for ask in state.loaded(cfg)[1:])
                or any(ask.model or ask.provider_id or ask.base_url for ask in state.typed)):
            stamp, now = None, config.apply_route(now, routing.resolve((first,)), asks=(first,))
    now = login_defaults.for_turn(run_assembly.as_agent(replace(now, layer_agent={}, layer_agent_default={}), agent))
    return run_assembly.settle_for(run_assembly.REPL, now, resumed=run_assembly.Resume(
        stamp=stamp, layer={"EFFORT": effort} if effort else {}, left=cfg.agent_id))


async def go_on_as(state: ReplState, agent: str) -> str | None:
    """The main conversation is ``agent``'s from its next turn on: refused
    while a turn runs, and nothing is changed when ``agent`` does not settle."""
    turns = state.turns
    while True:
        if turns.sup.turn_active():
            return msgs.TURN_RUNNING.said(command="/agent")
        if agent == turns.cfg.agent_id:
            msgs.say(msgs.AGENT_OF_WINDOW, number=state.windows.windows.main.number, agent=agent)
            return None
        cfg, asked = turns.cfg, (state.asked, state.typed, state.live_resume)
        try:
            settled = await asyncio.to_thread(_settled_as, state, cfg, agent)
        except (run_assembly.RunNotSettled, ValueError) as exc:
            return msgs.COMMAND_REFUSED.said(error=str(exc))
        if (state.asked, state.typed, state.live_resume) == asked and not turns.sup.turn_active():
            break
    spec, resumed = settled.prompt_spec, settled.resume
    now = run_assembly.as_agent(cfg, agent)
    if resumed.stamp is None:
        asks = settled.config.asks
        now, state.asked = config.apply_route(now, routing.resolve(asks), asks=asks), None
    was = state.settings.get("EFFORT")
    state.settings["EFFORT"] = resumed.layer.get("EFFORT") or (
        (cfg.settings or {}).get("EFFORT") if state.live_resume else was)
    state.live_resume = resumed.layer
    repl_settings_commands.mark_brought(state, now, model=resumed.stamp is None, effort=state.settings["EFFORT"] != was)
    turns.cfg = now
    state.system, state.prompt_spec = settled.system, spec
    state.tool_registry, state.tool_selectors = settled.registry, spec.tool_selectors
    changed = snippets.render("prompt-changed")
    state.pending_notes[:] = [note for note in state.pending_notes if note != changed and not _is_tools_note(note)]
    main, live = runtime.T.STOCK_CONTEXT, state.config_for_turn(now)
    file = Path(now.session_file)
    M.hand_over(file, state.messages, cfg.agent_id,
                M.agent_marks(agent, M.config_stamp(live), settled.system, spec.source))
    if file != Path(os.devnull) and session_catalog.read_only(file) is None:
        session_store.write_latest(now.agent_dir, file)
    compaction.history_rewritten(main)
    if main.seat is not None:
        board.write_seat(main.seat, main, agent)
    msgs.say(msgs.CHAT_AGENT_SET, number=state.windows.windows.main.number, agent=agent,
             model=providers.qualified_model_id(live.provider_id, live.model))
    turns.greet()
    return None


def _names(surface: TurnToolSurface) -> list[str]:
    return [surface.public_name(tool.name) for tool in surface.tools]


def _print_tools_now(surface: TurnToolSurface) -> None:
    names = _names(surface)
    if names:
        msgs.say(msgs.TOOLS_NOW, names=", ".join(names))
    else:
        msgs.say(msgs.TOOLS_NONE)
    loads = surface.mcp_server_loads()
    if loads:
        msgs.say(msgs.TOOLS_MCP_SERVERS, servers=", ".join(
            (msgs.TOOLS_MCP_SERVER_DOWN if error else msgs.TOOLS_MCP_SERVER).said(name=name, load=load)
            for name, load, error in loads))


def _known(surface: TurnToolSurface, full: ToolRegistry) -> list[str]:
    """Every tool name a /tools pattern can match: the model's, js's, and
    the MCP host's."""
    names = [tool.name for tool in (*surface.tools, *full.tools)]
    names += [item.id.partition(":")[2] for item in surface.catalog()
              if item.kind in {"native", "mcp"} and item.loadable]
    names.append(discovery.DISCOVERY_TOOL_NAME)
    if surface.host is not None:
        names += [*surface.host.remote_tools, *(name for name, _ in surface.host.control_tools())]
    return list(dict.fromkeys(names))


def _matches(pattern: str, known: list[str], surface: TurnToolSurface) -> list[str]:
    return [name for name in known
            if fnmatch.fnmatchcase(name, pattern) or fnmatch.fnmatchcase(surface.public_name(name), pattern)]


def _entry_names(rule: tool_policy.Rule, known: list[str], surface: TurnToolSurface,
                 full: ToolRegistry) -> list[str]:
    """The known tools one expanded entry names, matched as the agent's tool
    policy matches them (`Rule.matches`): its NAME or glob, ignoring case,
    over each tool's name and aliases and also the name the model sees; for
    an intrinsic tag, the tools that carry it; for `mcp` or an MCP server's
    name, the tools of it the host knows."""
    host = surface.host
    if (host is not None and rule.entry.noun != "tag" and not rule.entry.is_glob
            and rule.entry.noun not in full.by_name):
        servers = {server.name: server.normalized_name for server in host.config.servers}
        named = [name for name, remote in host.remote_tools.items()
                 if rule.entry.noun in (tool_policy.MCP, servers.get(remote[0]))]
        if rule.entry.noun == tool_policy.MCP:
            named += [name for name, _ in host.control_tools()]
        if named:
            return named
    named = []
    for name in known:
        tool = full.by_name.get(name) or surface.tool_for(name)
        public = surface.public_name(name)
        if rule.matches(tool, also=(public,)) if tool is not None else rule.matches_name(name, public):
            named.append(name)
    return named


def _turn_running() -> bool:
    return (sup := supervisor.get_current()) is not None and sup.turn_active()


def _decide(surface: TurnToolSurface, name: str, modifier: str, exact: bool) -> bool:
    """Set ``name`` to ``modifier`` on the surface's operator change, over
    whatever an earlier entry decided for it. True when it was taken off the
    loaded set. An entry that names one tool says why it changes nothing."""
    if modifier != "ban" and surface.tool_for(name) is None:
        if exact:
            msgs.say(msgs.TOOLS_CANNOT_RUN, name=name)
        return False
    if modifier == "lazy" and name == discovery.DISCOVERY_TOOL_NAME:
        if exact:
            msgs.say(msgs.TOOLS_DISCOVERY_NOT_LAZY, name=surface.public_name(name))
        return False
    # Back to the agent's own for this name, then the entry's modifier.
    add = [kept for kept in surface.operator_add if kept != name]
    lazy, remove = surface.operator_lazy - {name}, surface.operator_remove - {name}
    surface.set_operator(add, remove, lazy)
    unloaded = False
    if modifier == "eager":
        if name not in {tool.name for tool in surface.tools}:
            add.append(name)
    elif modifier == "lazy":
        # A lazy tool is loaded through tool_discovery, so it comes back too.
        lazy |= {name}
        remove -= {discovery.DISCOVERY_TOOL_NAME}
        unloaded = surface.unload(name)
    else:
        removable = {tool.name for tool in surface.tools} | {item.id.partition(":")[2] for item in surface.catalog()}
        if surface.host is not None:
            removable |= set(surface.host.remote_tools)
        if name in removable:
            remove |= {name}
    surface.set_operator(add, remove, lazy)
    return unloaded


def _apply_entries(rules: tuple[tool_policy.Rule, ...], surface: TurnToolSurface, known: list[str],
                   full: ToolRegistry) -> list[str]:
    """Each entry in turn onto the surface's operator change, a later entry
    winning over an earlier one; the tools taken off the loaded set."""
    unloaded = []
    for rule in rules:
        matched = _entry_names(rule, known, surface, full)
        if not matched:
            msgs.say(msgs.TOOLS_UNKNOWN, name=rule.label)
            continue
        exact = rule.entry.noun != "tag" and not rule.entry.is_glob and len(matched) == 1
        for name in matched:
            if _decide(surface, name, rule.entry.modifier, exact):
                unloaded.append(name)
    return unloaded


def _loadable(surface: TurnToolSurface) -> list[str]:
    """The tools the model can load through tool_discovery and has not, by
    the name it sees; none when it has no tool_discovery."""
    present = {tool.name for tool in surface.tools}
    if discovery.DISCOVERY_TOOL_NAME not in present:
        return []
    names = [item.name for item in surface.catalog()
             if item.kind in {"native", "mcp"} and item.loadable and item.id.partition(":")[2] not in present]
    return [*names, *(surface.public_name(name) for name in surface.mcp_loadable() if name not in names)]


def _changed(state: ReplState, journal: SurfaceJournal, surface: TurnToolSurface,
             before: tuple[list[str], list[str]], operator_before: dict | None, unloaded: list[str] = ()) -> None:
    """Say what changed, journal the change, and queue the model's note.
    ``before`` is the model's tools and the loadable ones before the change."""
    (sent, loadable), after, loadable_after = before, _names(surface), _loadable(surface)
    removed = [name for name in sent if name not in after and name not in loadable_after]
    added = [name for name in after if name not in sent]
    lazy = [name for name in loadable_after if name not in loadable]
    unoffered = [name for name in loadable if name not in loadable_after and name not in after]
    for message, names in ((msgs.TOOLS_REMOVED, removed), (msgs.TOOLS_ADDED, added),
                           (msgs.TOOLS_LAZY, lazy), (msgs.TOOLS_NOT_LOADABLE, unoffered)):
        if names:
            msgs.say(message, names=", ".join(names))
    operator = surface.snapshot().get("operator")
    if operator != operator_before or unloaded:
        journal.record_operator(operator or {}, unloaded)
    if after == sent:
        if not (removed or added or lazy or unoffered):
            msgs.say(msgs.TOOLS_UNCHANGED)
        return
    _queue_tools_note(state, sent, after)


def tools_note(names: list[str], removed: list[str] = (), added: list[str] = ()) -> str:
    """The note the model gets at its next user message: the tools it has
    now, and the ones removed and added since it last saw its tools."""
    changes = "".join(" " + snippets.render(snippet, TOOLS=", ".join(part))
                      for snippet, part in (("tools-removed", removed), ("tools-added", added)) if part)
    if names:
        return snippets.render("tools-now", TOOLS=", ".join(names), CHANGES=changes)
    return snippets.render("tools-none", CHANGES=changes)


def _is_tools_note(note: str) -> bool:
    lead = snippets.render("tools-now", TOOLS="\0", CHANGES="").partition("\0")[0]
    none = snippets.render("tools-none", CHANGES="\0").partition("\0")[0]
    return note.startswith(lead) or note.startswith(none)


def _queue_tools_note(state: ReplState, before: list[str], names: list[str]) -> None:
    """Queue the tools note in place of an earlier one the model has not
    seen; its changes count from the tools the model last saw. A change
    back to those tools queues no note."""
    if not any(_is_tools_note(note) for note in state.pending_notes):
        state.tools_seen = list(before)
    state.pending_notes[:] = [note for note in state.pending_notes if not _is_tools_note(note)]
    seen = state.tools_seen
    removed = [name for name in seen if name not in names]
    added = [name for name in names if name not in seen]
    if removed or added:
        state.pending_notes.append(tools_note(names, removed=removed, added=added))


def _tools_session(arg: str, state: ReplState, cfg: Config, *, reset: bool = False) -> str | None:
    """`/tools session ENTRIES`: the tool policy's entries, applied in order
    over the chat's tools now; `reset` drops the whole change."""
    rules: tuple[tool_policy.Rule, ...] = ()
    if not reset:
        try:
            entries = tool_policy.parse_text(arg, "/tools session")
            if not entries:
                return msgs.TOOLS_NEEDS_NAME.said(verb="session")
            rules = tool_policy.expand(entries, tool_policy.load_tools_config(), "/tools session")
        except tool_policy.ToolPolicyError as exc:
            return msgs.of_error(exc)
    if _turn_running():
        return msgs.TURN_RUNNING.said(command="/tools")
    surface, journal, full = _next_surface(state, cfg)
    before = (_names(surface), _loadable(surface))
    operator_before = surface.snapshot().get("operator")
    unloaded = []
    if reset:
        surface.set_operator()
    else:
        unloaded = _apply_entries(rules, surface, _known(surface, full), full)
    _changed(state, journal, surface, before, operator_before, unloaded)
    return None


def _tools_show(arg: str, state: ReplState, cfg: Config) -> str | None:
    """What the model is sent for each tool ``arg`` names, as it would be
    sent on this surface."""
    if not arg.split():
        return msgs.TOOLS_NEEDS_NAME.said(verb="show")
    surface, _journal, full = _next_surface(state, cfg)
    known = _known(surface, full)
    present = surface.tools
    for pattern in arg.split():
        matched = _matches(pattern, known, surface)
        if not matched:
            msgs.say(msgs.TOOLS_UNKNOWN, name=pattern)
        for name in matched:
            tool = surface.tool_for(name) or full.by_name.get(name)
            if tool is None:
                continue
            shown = present if any(have.name == tool.name for have in present) else (*present, tool)
            spec = next(spec for spec in ToolRegistry(tools=shown, aliases={}).openai_specs()
                        if spec["function"]["name"] == tool.name)["function"]
            print(msgs.for_stream(fset.strong("COLOR_ACCENT", surface.public_name(name))))
            print(spec["description"])
            print(json.dumps(spec["parameters"], indent=2, ensure_ascii=False))
    return None


def _description_edited(name: str, target: Path, before: str, state: ReplState, cfg: Config) -> None:
    """The live registry reads ``name``'s description again from ``target``.
    An edit js cannot build the tool from is moved aside to
    ``<target>.rejected`` and ``before``, the text it replaced, put back: a
    description js cannot read breaks every turn that follows."""
    reload_descriptions()
    try:
        build_default_registry()
    except (ValueError, OSError) as exc:
        rejected = target.with_name(f"{target.name}.rejected")
        try:
            shutil.copyfile(target, rejected)
            target.write_text(before, encoding="utf-8")
        except OSError as failed:
            msgs.say(msgs.FAILED, error=failed)
        reload_descriptions()
        msgs.say(msgs.TOOLS_DESCRIPTION_REJECTED, name=name, error=str(exc).replace(f" in {target}", ""),
                 path=rejected)
        return
    repl_state.sync_tool_registry_from_live_settings(cfg, state)
    msgs.say(msgs.TOOLS_DESCRIPTION_EDITED, name=name, path=target)


async def _edit_description(argv: list[str], name: str, target: Path, before: str, state: ReplState,
                            cfg: Config) -> str | None:
    try:
        await screen.InputEditor.run([*argv, str(target)])
    except OSError as exc:
        return msgs.FAILED.said(error=exc)
    _description_edited(name, target, before, state, cfg)
    return None


def _tools_edit(arg: str, state: ReplState, cfg: Config) -> Outcome:
    """Edit a tool's description in the home's copy, seeded from the one js
    reads now; the live surface reads it from the next model call."""
    if not arg.split():
        return msgs.TOOLS_NEEDS_NAME.said(verb="edit")
    surface, _journal, full = _next_surface(state, cfg)
    matched = _matches(arg.strip(), _known(surface, full), surface)
    if not matched:
        return msgs.TOOLS_UNKNOWN.said(name=arg.strip())
    if len(matched) > 1:
        return msgs.TOOLS_EDIT_ONE.said(name=arg.strip(), count=len(matched))
    name = matched[0]
    relative = Path("tool_descriptions") / f"{name}.md"
    source = paths.find(relative)
    if source is None:
        return msgs.TOOLS_NO_DESCRIPTION_FILE.said(name=name)
    if not paths.uses_home():
        return msgs.TOOLS_EDIT_NO_HOME.said()
    try:
        argv = exline.editor_argv()
    except ValueError as exc:
        return msgs.of_error(exc)
    target = paths.etc_dir() / relative
    try:
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
        before = target.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        return msgs.FAILED.said(error=exc)
    return _edit_description(argv, name, target, before, state, cfg)


def _cmd_tools(arg: str, state: ReplState, cfg: Config) -> Outcome:
    """`/tools [VERB [NAME...]]`. The eager MCP servers the REPL connects as
    it starts are waited for: their tools count. So is the look for a Grok,
    which a change of the role `grok` starts again."""
    ready, host, turn = state.mcp_eager_ready, state.mcp_host, state.config_for_turn(cfg)
    registry = run_assembly.registry_for(turn) if "grok" in arg else state.tool_registry
    lookup = registry.grok_lookup(turn, turn.model) if registry is not None else None
    waits = [(lookup.done, None)] if lookup is not None and not lookup.done.is_set() else []
    if ready is not None and host is not None and not ready.is_set():
        waits.append((ready, 2 * host.request_timeout))
    if not waits:
        return _tools(arg, state, cfg)

    async def once_ready() -> str | None:
        for event, seconds in waits:
            await asyncio.to_thread(event.wait, seconds)
        outcome = _tools(arg, state, cfg)
        return await outcome if asyncio.iscoroutine(outcome) else outcome

    return once_ready()


def _tools(arg: str, state: ReplState, cfg: Config) -> Outcome:
    verb, _, rest = arg.strip().partition(" ")
    if not verb:
        msgs.say(msgs.TOOLS_VERBS)
        _print_tools_now(_next_surface(state, cfg)[0])
        return None
    if verb == "session":
        return _tools_session(rest, state, cfg)
    if verb == "reset" and not rest.strip():
        return _tools_session("", state, cfg, reset=True)
    if verb == "show":
        return _tools_show(rest, state, cfg)
    if verb == "edit":
        return _tools_edit(rest, state, cfg)
    if verb == "rules" and not rest.strip():
        _print_tool_chain(state, cfg)
        return None
    return msgs.TOOLS_UNKNOWN_VERB.said(verb=arg.strip())


async def _cmd_skill(arg: str, state: ReplState, cfg: Config) -> str | None:
    """Bare `/skill` opens the skill picker; Enter there sets SKILLS_DISABLED
    to the skills left switched off. `/skill <name> [request]` typed at the
    input line never reaches the table: it is a turn (see
    repl_commands.handle_command)."""
    if arg:
        return msgs.SKILL_IS_A_TURN.said(name=arg.split(maxsplit=1)[0])
    current = repl_state.disabled_skills(state)
    try:
        chosen = await asyncio.to_thread(skill_picker.pick_skills, Path.cwd(), current)
    except Exception as exc:  # noqa: BLE001
        return msgs.FAILED.said(error=f"{type(exc).__name__}: {exc}")
    if chosen is None or tuple(chosen) == current:
        return None
    return repl_settings_commands.cmd_set(f"SKILLS_DISABLED {json.dumps(list(chosen))}", state, cfg)
