"""The REPL's agent commands: /persona, /tools, /skill and /skills, the
system prompt, tools and skills a turn carries."""

from __future__ import annotations

import copy
import fnmatch
import json
import shutil
import subprocess
from pathlib import Path

from . import (
    exline,
    fset,
    messages as msgs,
    paths,
    repl_settings_commands,
    repl_state,
    run_assembly,
    runtime,
    screen,
    skill_picker,
    skills,
    snippets,
    supervisor,
    tool_calls,
    turn_settings,
)
from .config import Config
from .repl_state import Command, ReplState
from .toolkit import discovery, policy as tool_policy
from .toolkit.registry import (
    ToolRegistry,
    TurnToolSurface,
    build_default_registry,
    reload_descriptions,
)
from .turn_surface import SurfaceJournal


def _cmd_persona(arg: str, state: ReplState, cfg: Config) -> str | None:
    text = state.system
    shown = 2048
    print(text[:shown])
    if len(text) > shown:
        msgs.say(msgs.PERSONA_TRUNCATED, shown=shown, size=len(text))
    return None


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
    restored; an MCP tool counts once the host knows it, so the eager MCP
    servers the REPL connects as it starts are waited for. Also the journal
    it was restored from, and every tool js has."""
    if state.mcp_eager_ready is not None and state.mcp_host is not None:
        state.mcp_eager_ready.wait(timeout=2 * state.mcp_host.request_timeout)
    return _surface_now(state, cfg)


def _surface_now(state: ReplState, cfg: Config) -> tuple[TurnToolSurface, SurfaceJournal, ToolRegistry]:
    """`_next_surface` with what the MCP host knows now."""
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
    pool = full.runnable(context, turn_cfg.model)[0]
    surface = base.runnable(context, turn_cfg.model)[0].lazy_surface(
        context.cwd, mcp_host=state.mcp_host, disabled_skills=turn_cfg.skills_disabled, pool=lambda: pool)
    journal = SurfaceJournal(turn_cfg.session_file, agent_id=turn_cfg.agent_id, registry=surface)
    surface.restore_known(journal.saved)
    return surface, journal, full


async def connect_eager_mcp(state: ReplState, cfg: Config) -> None:
    """Connect the session's eager MCP servers as the REPL starts, for the
    agent's tools as the next turn has them, under the jail settings that
    turn runs with; `state.mcp_eager_ready` is set when it is done. A server
    that does not start is said by the first turn."""
    import asyncio

    try:
        surface = (await asyncio.get_running_loop().run_in_executor(None, _surface_now, state, cfg))[0]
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
    names = dict.fromkeys(tool.name for tool in surface.tools)
    names.update(dict.fromkeys(tool.name for tool in full.tools))
    names.update(dict.fromkeys(item.id.partition(":")[2] for item in surface.catalog()
                               if item.kind in {"native", "mcp"} and item.loadable))
    names[discovery.DISCOVERY_TOOL_NAME] = None
    if surface.host is not None:
        names.update(dict.fromkeys(surface.host.remote_tools))
        names.update(dict.fromkeys(name for name, _ in surface.host.control_tools()))
    return list(names)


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
        tool = surface.tool_for(name) or full.by_name.get(name)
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
        repl_state.queue_note(state, tools_note(names, removed=removed, added=added))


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
        return repl_state.repl_hint(msgs.TURN_RUNNING, state).said(command="/tools")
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
    description js cannot read breaks every turn that follows. The caller
    holds LIVE_STATE_LOCK."""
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


def _description_edited_locked(name: str, target: Path, before: str, state: ReplState, cfg: Config) -> None:
    with repl_state.LIVE_STATE_LOCK:
        _description_edited(name, target, before, state, cfg)


async def _edit_on_screen(argv: list[str], name: str, target: Path, before: str, state: ReplState,
                          cfg: Config) -> None:
    import asyncio

    try:
        await screen.InputEditor.run([*argv, str(target)])
    except OSError as exc:
        msgs.say(msgs.FAILED, error=exc)
        return
    await asyncio.get_running_loop().run_in_executor(None, _description_edited_locked, name, target, before,
                                                     state, cfg)


def _tools_edit(arg: str, state: ReplState, cfg: Config) -> str | None:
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
    if state.schedule_on_screen is not None:
        state.schedule_on_screen(_edit_on_screen(argv, name, target, before, state, cfg))
        return None
    try:
        subprocess.call([*argv, str(target)])
    except OSError as exc:
        return msgs.FAILED.said(error=exc)
    # The command already holds LIVE_STATE_LOCK.
    _description_edited(name, target, before, state, cfg)
    return None


def _cmd_tools(arg: str, state: ReplState, cfg: Config) -> str | None:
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


def _print_skill_catalog(state: ReplState) -> None:
    """`/skill` alone lists every enabled skill; user-only ones are marked."""
    catalog = skills.discover_skills(Path.cwd(), disabled=repl_state.disabled_skills(state))
    if not catalog.skills:
        msgs.say(msgs.NO_SKILLS)
        return
    for skill in catalog.skills:
        entry = msgs.SKILL_ROW_USER_ONLY if not skill.model_invocable else msgs.SKILL_ROW
        msgs.say(entry, name=skill.name, source=skill.source, description=skill.description)
    msgs.say(msgs.SKILL_HINT)


def _cmd_skill(arg: str, state: ReplState, cfg: Config) -> str | None:
    """Bare `/skill` lists the skills. `/skill <name> [request]` typed at the
    input line never reaches the table: it is a turn (see
    repl_commands.handle_command)."""
    if arg:
        return msgs.SKILL_IS_A_TURN.said(name=arg.split(maxsplit=1)[0])
    _print_skill_catalog(state)
    return None


def _cmd_skills(arg: str, state: ReplState, cfg: Config) -> str | None:
    """Open the skill picker. Enter there sets SKILLS_DISABLED to the skills
    left switched off."""
    current = repl_state.disabled_skills(state)
    try:
        chosen = skill_picker.pick_skills(Path.cwd(), current)
    except Exception as exc:  # noqa: BLE001
        return msgs.FAILED.said(error=f"{type(exc).__name__}: {exc}")
    if chosen is None or tuple(chosen) == current:
        return None
    return repl_settings_commands.cmd_set(f"SKILLS_DISABLED {json.dumps(list(chosen))}", state, cfg)


COMMANDS: dict[str, Command] = {
    "persona": Command(_cmd_persona, "persona", msgs.CMD_PERSONA),
    "tools": Command(_cmd_tools, "tools [verb [NAME...]]",
                     msgs.CMD_TOOLS),
    "skill": Command(_cmd_skill, "skill [name [request]]",
                     msgs.CMD_SKILL),
    "skills": Command(_cmd_skills, "skills", msgs.CMD_SKILLS),
}
