"""ACP v1 stdio entry point and session adapter."""

from __future__ import annotations

import asyncio
import fcntl
import json
import mimetypes
import os
import signal
import sys
from base64 import b64decode
from collections.abc import Coroutine
from contextlib import ExitStack, chdir, contextmanager, redirect_stdout, suppress
from dataclasses import dataclass, field, replace
from importlib.metadata import version
from pathlib import Path
from typing import Any
from uuid import uuid4

from . import (
    acp_commands,
    acp_sessions,
    agent_catalog,
    atomic,
    cli,
    cli_options,
    command_line,
    config,
    dotenv,
    endpoint_uri,
    logins,
    messages as msgs,
    model_metadata,
    paths,
    reasoning,
    run_assembly,
    session_catalog,
    session_store,
    setting_layers,
    settings,
)
from .acp_library import Connection, RequestError, build_agent_router, schema as acp, stdio_streams
from .acp_turn import BESIDE, TurnInput
from .acp_updates import EVERY_TOOL, TurnUpdates, update
from .config import run_settings
from .conversation import stamp_label
from .mcp_config import MCPConfigError, parse_servers

ERROR_CHARS = 8_192
MESSAGE_LIMIT = 4 * 1024 * 1024
# Longest wait for a cancelled turn to stand still. One still starting up
# answers once it has the prompt in the chat.
HOLD_SECONDS = 5
MODEL_CONFIG_ID = "model"
EFFORT_CONFIG_ID = "effort"
AGENT_CONFIG_ID = "agent"
APPROVAL_CONFIG_ID = "approval"
# The value of an option left as js itself would have it.
MODEL_VALUE = "configured"
# How long after its answer a new session is told its commands: the client
# knows a session's id from the answer.
COMMANDS_AFTER_S = 0.1


@dataclass
class Session:
    cwd: Path
    mcp_servers: dict
    # The options the client was last told.
    options: list[acp.SessionConfigOptionSelect] = field(default_factory=list)
    # The command line of the next turn, as of then.
    flags: list[str] = field(default_factory=list)
    turn: asyncio.Task | None = None
    cancelled: bool = False
    updates: TurnUpdates | None = None
    steers: TurnInput | None = None
    # The tools the user allowed until the session ends.
    allowed: set[str] = field(default_factory=set)
    told: set[str] = field(default_factory=set)
    # After a cancel: ends the turn unless a prompt steers it first.
    stop: asyncio.TimerHandle | None = None
    # How many cancels came: one that comes while a prompt waits for the turn
    # before it is that prompt's.
    cancels: int = 0


def _servers(definitions: list) -> dict:
    servers = {}
    for server in definitions:
        if server.name in servers:
            raise RequestError.invalid_params({"message": f"Duplicate MCP server {server.name!r}"})
        if isinstance(server, acp.McpServerStdio):
            definition = {
                "command": server.command,
                "args": server.args,
                "env": {var.name: var.value for var in server.env},
            }
        elif isinstance(server, acp.HttpMcpServer):
            definition = {
                "url": server.url,
                "headers": {header.name: header.value for header in server.headers},
            }
        else:
            raise RequestError.invalid_params({"message": f"Unsupported MCP transport: {server.type}"})
        servers[server.name] = definition
    try:
        parse_servers(servers)
    except MCPConfigError as exc:
        raise RequestError.invalid_params({"message": str(exc)}) from exc
    return servers


def _prompt_parts(blocks: list, marker: Path) -> tuple[str, list[str], str]:
    """The text of a prompt, the files it attaches, and what of the text the
    user typed. An image is written under the session's ``marker`` directory,
    where the worker reads it."""
    parts, files = [], []
    for block in blocks:
        if isinstance(block, acp.TextContentBlock):
            parts.append(block.text)
        elif isinstance(block, acp.ImageContentBlock):
            try:
                data = b64decode(block.data, validate=True)
            except ValueError as exc:
                raise RequestError.invalid_params({"message": "Image data is not base64"}) from exc
            suffix = mimetypes.guess_extension(block.mime_type or "") or ".png"
            path = marker / "attachments" / f"{uuid4().hex}{suffix}"
            path.parent.mkdir(exist_ok=True)
            atomic.write(path, data)
            files.append(str(path))
        elif isinstance(block, acp.EmbeddedResourceContentBlock) and isinstance(
            block.resource, acp.TextResourceContents
        ):
            parts.append(f"Resource {block.resource.uri}\n{block.resource.text}")
        elif isinstance(block, acp.ResourceContentBlock):
            parts.append(f"Resource {block.title or block.name} ({block.uri})")
        else:
            raise RequestError.invalid_params({"message": f"Unsupported prompt content: {block.type}"})
    if not files and not any(part.strip() for part in parts):
        raise RequestError.invalid_params({"message": "Prompt must contain text, an image or a resource reference"})
    # A command is the first block alone; what is beside it is not its argument.
    command = BESIDE if isinstance(blocks[0], acp.TextContentBlock) and parts[0].lstrip().startswith("/") else "\n\n"
    typed = "\n\n".join(block.text for block in blocks if isinstance(block, acp.TextContentBlock))
    return command.join([parts[0], "\n\n".join(parts[1:])]) if len(parts) > 1 else "".join(parts), files, typed


def _cwd(value: str) -> Path:
    path = Path(value)
    if not path.is_absolute() or not path.is_dir():
        raise RequestError.invalid_params({"message": "cwd must be an existing absolute directory"})
    return path.resolve()


def _restored(marker: Path) -> Path:
    """``marker``, its rotated files put back first (`js rotate`), so what is
    read from it is what the session saved."""
    session_store.restore_rotated(marker / session_store.SESSION_FILE)
    return marker


def _chosen(marker: Path) -> dict[str, str]:
    """The options the client chose for a session, by id. A file from before
    there were more holds the model alone."""
    try:
        text = (marker / "model").read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    if not text.startswith("{"):
        return {MODEL_CONFIG_ID: text} if text else {}
    return {str(key): str(value) for key, value in json.loads(text).items()}


@contextmanager
def _session_lock(marker: Path):
    """Hold the session's `model` file alone: one prompt or option change at a
    time per session, over every ACP process. Yields its descriptor, which an
    option change writes in place, so the lock is never on a replaced inode.
    The chat's directory is the worker's, which holds it while it runs."""
    fd = os.open(marker / "model", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RequestError.invalid_request(
                {"message": "A prompt or model change is already running for this session"}
            ) from exc
        yield fd
    finally:
        os.close(fd)


class TurnFailed(RequestError):
    """A turn's failure, told in its message alone: the library sends
    `"data": null`, which Zed shows as ": null" behind the message."""

    def to_error_obj(self) -> dict[str, Any]:
        return {"code": self.code, "message": str(self)} | ({} if self.data is None else {"data": self.data})


class Agent:
    def __init__(self, options: list[str]):
        self.options = options
        self.sessions: dict[str, Session] = {}
        # What the client can show, from its `initialize` (`TurnUpdates.shows`).
        self.shows: frozenset[str] = frozenset()
        self.prices: dict[str, list[float] | None] = {}
        self.args = args = command_line.parser().parse_args(options)
        self.run_options = cli.run_options(args)
        self.pinned = {key: value for key, value in (
            (MODEL_CONFIG_ID, args.model), (EFFORT_CONFIG_ID, args.reasoning), (AGENT_CONFIG_ID, args.agent),
        ) if value is not None}
        self._telling: set[asyncio.Task] = set()
        self.isolate = True if args.isolate else False if args.no_isolate else None

    @contextmanager
    def _as_a_turn(self, cwd: Path):
        """What a turn in ``cwd`` finds: its directory, its `.env` files and js's options."""
        previous, environ, given = paths.isolate_override(), dict(os.environ), setting_layers.FROM_DOTENV
        paths.configure_isolate(self.isolate)
        try:
            with chdir(cwd), cli_options.invocation(self.run_options):
                dotenv.load()
                yield
        finally:
            for name in os.environ.keys() - environ.keys():
                del os.environ[name]
            setting_layers.FROM_DOTENV = given
            paths.configure_isolate(previous)

    def _runs(self, chat: Path | None, picks: dict[str, str]) -> dict[str, str]:
        """The agent, model and effort js runs ``chat`` on, None being a new
        one, with ``picks`` on its command line. Of a run js would refuse, the
        ones it names. Inside `_as_a_turn`."""
        named = self.pinned | picks
        agent, model, effort = (named.get(key) for key in (AGENT_CONFIG_ID, MODEL_CONFIG_ID, EFFORT_CONFIG_ID))
        sources = cli.invocation_sources(self.args)
        try:
            if self.args.url:
                extras = endpoint_uri.as_extras(self.args.url, os.environ, sources.extras)
                sources = replace(sources, extras=extras, explicit_endpoint=True)
            with cli_options.invocation(replace(self.run_options, agent=agent)):
                cfg = (config.from_env(save_session=False, inherit_session=False, sources=sources, agent_id=agent)
                       if chat is None else
                       run_assembly.from_env(str(session_store.session_file_of(chat)), save_session=False,
                                             sources=sources, agent_id=agent))
                run = run_assembly.settle_for(
                    run_assembly.PROMPT, cfg, reasoning=effort, expand_prompt=False,
                    resumed=run_assembly.resume(cfg, model, effort, explicit_endpoint=sources.explicit_endpoint))
                agent, cfg = session_catalog.agent_of(run.config), run.config
        except (run_assembly.RunNotSettled, ValueError, OSError):
            return {MODEL_CONFIG_ID: "", EFFORT_CONFIG_ID: "", AGENT_CONFIG_ID: ""} | named
        model = stamp_label(cfg.model, cfg.provider_id) if cfg.model else ""
        effort = reasoning.snap_effort(run.effort or cfg.reasoning_effort, reasoning.supported_efforts(model))
        return {MODEL_CONFIG_ID: model, EFFORT_CONFIG_ID: effort or "", AGENT_CONFIG_ID: agent}

    def _settled(self, chat: Path) -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
        """What the command line of ``chat``'s next turn names, what that turn
        runs on, and what the defaults are. The chat goes on with what it ran
        on last, so a default the client went back to is named. Inside `_as_a_turn`."""
        picks = {key: value for key, value in _chosen(chat).items() if key not in self.pinned}
        back = {key for key, value in picks.items() if value == MODEL_VALUE}
        if AGENT_CONFIG_ID not in back and run_assembly.agent_gone(picks.get(AGENT_CONFIG_ID)):
            del picks[AGENT_CONFIG_ID]
        for key in back:
            del picks[key]
        record = chat if session_store.session_file_of(chat).is_file() else None
        default_agent = self._runs(None, {})[AGENT_CONFIG_ID]
        if AGENT_CONFIG_ID in back and default_agent:
            picks[AGENT_CONFIG_ID] = default_agent
        now = self._runs(record, picks)
        # The default model is the agent's, and the default effort the model's.
        agent = {AGENT_CONFIG_ID: now[AGENT_CONFIG_ID]} if now[AGENT_CONFIG_ID] not in ("", session_catalog.NO_AGENT) else {}
        default = self._runs(None, agent)
        if MODEL_CONFIG_ID in back and default[MODEL_CONFIG_ID]:
            picks[MODEL_CONFIG_ID] = default[MODEL_CONFIG_ID]
            now = self._runs(record, picks)
        if now[MODEL_CONFIG_ID] not in ("", default[MODEL_CONFIG_ID]):
            default[EFFORT_CONFIG_ID] = self._runs(None, agent | {MODEL_CONFIG_ID: now[MODEL_CONFIG_ID]})[EFFORT_CONFIG_ID]
        if EFFORT_CONFIG_ID in back and default[EFFORT_CONFIG_ID]:
            picks[EFFORT_CONFIG_ID] = default[EFFORT_CONFIG_ID]
            now = self._runs(record, picks)
        return picks, now, default | {AGENT_CONFIG_ID: default_agent}

    def _options(self, session: Session, chat: Path) -> list[acp.SessionConfigOptionSelect]:
        """The options of ``chat``, for the client: each on what the next turn
        runs with. One that `js --acp` was started with is not the client's to change."""
        cwd = session.cwd
        with self._as_a_turn(cwd):
            picks, now, default = self._settled(chat)
            models = [f"{provider}/{name}" for provider, names in logins.load_model_cache().items()
                      if provider for name in names if name] if paths.uses_home(cwd) else []
            roots = paths.agent_roots(cwd)
            kinds = {name: agent_catalog.about(found)[1] for root in roots for name, found in paths.walk_agent_dirs(root)}
            agents = [entry.name for entry in agent_catalog.entries(
                roots, names=[name for name, kind in kinds.items() if kind == "chat"]) if entry.healthy]
        chosen = _chosen(chat)

        def select(key: str, name: str, category: str | None, unset: str, choices: dict[str, str]) -> None:
            choices = {MODEL_VALUE: f"{default[key]} (default)" if default[key] else unset, **choices}
            if chosen.get(key) == picks.get(key) in choices:
                current = picks[key]
            else:
                current = now[key] if now[key] not in ("", default[key]) else MODEL_VALUE
            choices.setdefault(current, current)
            options.append(acp.SessionConfigOptionSelect(
                id=key, name=name, category=category, current_value=current,
                options=[acp.SessionConfigSelectOption(
                    value=value, name=label,
                    field_meta=self._price(value if value != MODEL_VALUE else default[key]) if key == MODEL_CONFIG_ID else None,
                ) for value, label in choices.items()]))

        options: list[acp.SessionConfigOptionSelect] = []
        if (pinned := self.pinned.get(MODEL_CONFIG_ID)) is not None:
            options.append(acp.SessionConfigOptionSelect(
                id=MODEL_CONFIG_ID, name="Model", category="model", current_value=pinned,
                options=[acp.SessionConfigSelectOption(value=pinned, name=pinned)]))
        else:
            select(MODEL_CONFIG_ID, "Model", "model", "none set (default)", {each: each for each in sorted(set(models))})
        if EFFORT_CONFIG_ID not in self.pinned:
            served = reasoning.supported_efforts(now[MODEL_CONFIG_ID])
            select(EFFORT_CONFIG_ID, "Effort", "thought_level", "default", {
                stop: "off" if stop == "none" else stop for stop in reasoning.EFFORT_LADDER if served is None or stop in served})
        if AGENT_CONFIG_ID not in self.pinned and len(agents) > 1:
            select(AGENT_CONFIG_ID, "Agent", None, "default", {
                name: name for name in agents if name != default[AGENT_CONFIG_ID]})
        if "js" in self.shows:
            options.append(acp.SessionConfigOptionSelect(
                id=APPROVAL_CONFIG_ID, name="Permission", current_value="all" if EVERY_TOOL in session.allowed else "ask",
                options=[acp.SessionConfigSelectOption(value=value, name=label) for value, label in (
                    ("ask", "ask me"), ("all", "allow everything"))]))
        flags = {MODEL_CONFIG_ID: "--model", EFFORT_CONFIG_ID: "--reasoning", AGENT_CONFIG_ID: "--agent"}
        session.flags = [*self.options, *(f"{flag}={picks[key]}" for key, flag in flags.items() if key in picks)]
        session.options = options
        return options

    def _price(self, model: str) -> dict | None:
        """What ``model`` costs, for a client that asked for js's `_meta`: dollars
        per million tokens in and out."""
        if "js" not in self.shows:
            return None
        if model not in self.prices:
            provider, _, name = model.partition("/")
            tiers = model_metadata.model_prices(name, provider)
            self.prices[model] = [tiers[0].input, tiers[0].output] if tiers else None
        price = self.prices[model]
        return None if price is None else {"js": {"price": price}}

    def _tell_commands(self, session_id: str, cwd: Path) -> None:
        """Tell the client, after the answer it waits for, what the session's commands are."""
        async def tell() -> None:
            found = await asyncio.to_thread(self._commands, cwd)
            await asyncio.sleep(COMMANDS_AFTER_S)
            with suppress(ConnectionError, OSError):
                await self.connection.session_update(session_id=session_id, update=update(
                    "available_commands_update", availableCommands=[
                        {"name": each["name"], "description": each["description"],
                         **({"input": {"hint": each["hint"]}} if each["hint"] else {})} for each in found]))

        self._beside(tell())

    def _beside(self, work: Coroutine) -> None:
        """Run ``work`` with nobody waiting for it, held here so it is not collected."""
        task = asyncio.create_task(work)
        self._telling.add(task)
        task.add_done_callback(self._telling.discard)

    def _commands(self, cwd: Path) -> list[dict[str, str]]:
        previous = paths.isolate_override()
        paths.configure_isolate(self.isolate)
        try:
            return acp_commands.available(cwd, run_settings(cwd))
        finally:
            paths.configure_isolate(previous)

    def on_connect(self, connection) -> None:
        self.connection = connection

    async def initialize(self, protocol_version: int, client_capabilities: acp.ClientCapabilities | None = None,
                         **kwargs: Any) -> dict:
        session = getattr(client_capabilities, "session", None)
        self.shows = frozenset(name for name, held in (
            ("subagents", client_capabilities), ("compaction", session), ("notices", session),
        ) if getattr(held, name, None) is not None)
        meta = getattr(client_capabilities, "field_meta", None) or {}
        self.shows |= {name for name in ("terminal_output", "js") if meta.get(name) is True}
        return {
            "protocolVersion": 1,
            "agentCapabilities": {
                "loadSession": True,
                "promptCapabilities": {"image": True, "embeddedContext": True},
                "mcpCapabilities": {"http": True},
                "sessionCapabilities": {"list": {}, "delete": {}, "fork": {}, "resume": {}, "close": {}},
            },
            "agentInfo": {"name": "js", "version": version("js")},
        }

    async def new_session(
        self, cwd: str, mcp_servers: list | None = None, **kwargs: Any,
    ) -> acp.NewSessionResponse:
        path = _cwd(cwd)
        servers = _servers(mcp_servers or [])
        session_id = uuid4().hex
        chat = acp_sessions.marker(path, session_id)
        try:
            chat.mkdir(parents=True)
        except OSError as exc:
            raise RequestError.internal_error({"message": f"Could not save ACP session: {exc}"}) from exc
        session = self.sessions[session_id] = Session(path, servers)
        self._tell_commands(session_id, path)
        return acp.NewSessionResponse(session_id=session_id, config_options=self._options(session, chat))

    async def resume_session(
        self, session_id: str, cwd: str, mcp_servers: list | None = None, **kwargs: Any,
    ) -> acp.ResumeSessionResponse:
        path = _cwd(cwd)
        options = self._reopen(session_id, path, mcp_servers)
        self._tell_commands(session_id, path)
        return acp.ResumeSessionResponse(config_options=options)

    async def load_session(
        self, session_id: str, cwd: str, mcp_servers: list | None = None, **kwargs: Any,
    ) -> acp.LoadSessionResponse:
        path = _cwd(cwd)
        options = self._reopen(session_id, path, mcp_servers)
        await acp_sessions.replay(acp_sessions.marker(path, session_id),
                                  TurnUpdates(self.connection, session_id, path, shows=self.shows))
        self._tell_commands(session_id, path)
        return acp.LoadSessionResponse(config_options=options)

    async def fork_session(
        self, session_id: str, cwd: str, cursor_id: str | None = None, mcp_servers: list | None = None, **kwargs: Any,
    ) -> acp.ForkSessionResponse:
        if cursor_id is not None:
            raise RequestError.invalid_params({"message": "js forks a session at its end"})
        path, servers = _cwd(cwd), _servers(mcp_servers or [])
        source = self.sessions.get(session_id)
        chat = acp_sessions.marker(source.cwd if source is not None else path, session_id)
        if not chat.is_dir():
            raise RequestError.resource_not_found(session_id)
        forked = uuid4().hex
        copy = acp_sessions.marker(path, forked)
        await asyncio.to_thread(acp_sessions.fork, _restored(chat), copy, path)
        session = self.sessions[forked] = Session(path, servers)
        self._tell_commands(forked, path)
        return acp.ForkSessionResponse(session_id=forked, config_options=self._options(session, copy))

    async def list_sessions(self, cwd: str | None = None, cursor: str | None = None,
                            **kwargs: Any) -> acp.ListSessionsResponse:
        """The saved chats. A client that asked for js's `_meta` is told which
        are open in a js elsewhere, and can search them (`_meta.js.query`)."""
        js = "js" in self.shows
        return await asyncio.to_thread(acp_sessions.listed, cwd, cursor, js and (kwargs.get("js") or {}).get("query"), js)

    async def close_session(self, session_id: str, **kwargs: Any) -> acp.CloseSessionResponse:
        """Stop the session's turn and forget the session: it can be resumed."""
        session = self.sessions.pop(session_id, None)
        if session is not None and (turn := session.turn) is not None and not turn.done():
            if session.stop is not None:
                session.stop.cancel()
            self._stop(session)
            await asyncio.wait({turn})
        return acp.CloseSessionResponse()

    async def delete_session(self, session_id: str, **kwargs: Any) -> acp.DeleteSessionResponse:
        """Take a session off `session/list`. js keeps the chat, unless it is empty."""
        session = self.sessions.get(session_id)
        await self.close_session(session_id)
        chat = acp_sessions.find(session_id) if session is None else acp_sessions.marker(session.cwd, session_id)
        if chat is not None:
            acp_sessions.hide(chat)
        return acp.DeleteSessionResponse()

    def _reopen(self, session_id: str, path: Path, mcp_servers: list | None) -> list[acp.SessionConfigOptionSelect]:
        """Take up a saved chat: its options."""
        chat = acp_sessions.marker(path, session_id)
        # A chat runs in the project of its folder, or where a js took it since.
        if not chat.is_dir() or not (chat.parent == session_store.project_folder(path) or acp_sessions.last_in(chat, path)):
            raise RequestError.resource_not_found(session_id)
        _restored(chat)
        session = self.sessions.get(session_id)
        if session and session.turn is not None and not session.turn.done():
            raise RequestError.invalid_request({"message": "A prompt is already running for this session"})
        session = self.sessions[session_id] = Session(path, _servers(mcp_servers or []))
        return self._options(session, chat)

    async def set_config_option(
        self, config_id: str, session_id: str, value: str | bool, **kwargs: Any,
    ) -> acp.SetSessionConfigOptionResponse:
        session = self.sessions.get(session_id)
        if session is None or not isinstance(value, str):
            raise RequestError.invalid_params({"message": "Unknown session or value"})
        marker = _restored(acp_sessions.marker(session.cwd, session_id))
        if config_id == APPROVAL_CONFIG_ID and "js" in self.shows:
            # It holds from the next question on, in a running turn too.
            session.allowed.clear()
            if value == "all":
                session.allowed.add(EVERY_TOOL)
            return acp.SetSessionConfigOptionResponse(config_options=self._options(session, marker))
        with _session_lock(marker) as fd:
            options = self._options(session, marker)
            option = next((each for each in options if each.id == config_id), None)
            if option is None or not any(each.value == value for each in option.options):
                raise RequestError.invalid_params({"message": f"Unknown {config_id}: {value}"})
            if option.current_value != value:
                # A chat that ran keeps what it ran on: going back to a default is a choice.
                ran = session_store.session_file_of(marker).is_file()
                chosen = _chosen(marker)
                if ran and config_id == AGENT_CONFIG_ID:
                    # The defaults it went back to were the old agent's: it stays on them by name.
                    with self._as_a_turn(session.cwd):
                        picks = self._settled(marker)[0]
                    chosen = {key: picks.get(key, each) for key, each in chosen.items()}
                chosen = {key: each for key, each in (chosen | {config_id: value}).items()
                          if ran or each != MODEL_VALUE}
                data = json.dumps(chosen).encode("utf-8") if chosen else b""
                os.ftruncate(fd, 0)
                os.pwrite(fd, data, 0)
                os.fsync(fd)
                options = self._options(session, marker)
        return acp.SetSessionConfigOptionResponse(config_options=options)

    async def prompt(self, session_id: str, prompt: list, **kwargs: Any) -> acp.PromptResponse:
        """Run a prompt. One that comes after a cancel steers the turn the
        cancel was for, and for a client that asked for js's `_meta` each one
        that comes while a turn runs."""
        session = self.sessions.get(session_id)
        if session is None:
            raise RequestError.invalid_params({"message": "Unknown session"})
        marker = _restored(acp_sessions.marker(session.cwd, session_id))
        text, files, typed = _prompt_parts(prompt, marker)
        cancels = session.cancels
        if session.stop is not None:
            # A cancel and then a prompt is the client steering the turn: it
            # goes on with the prompt, unless it was idle and has ended.
            await self._at_rest(session)
        if session.cancelled and session.turn is not None:
            # Too late to steer it: it is being stopped.
            await asyncio.wait({session.turn})
        running = session.turn is not None and not session.turn.done()
        if running and session.stop is None and "js" not in self.shows:
            raise RequestError.invalid_request({"message": "A prompt is already running for this session"})
        if session.stop is not None:
            # The cancel's turn goes on, or has ended: its timer is not for the next one.
            session.stop.cancel()
            session.stop = None
            if running:
                await session.updates.resume()
        if running:
            steer = await session.steers.steer(text, files, typed)
        else:
            steer = None
            if "js" in self.shows and (pid := session_catalog.holder(session_store.session_file_of(marker))) is not None:
                raise RequestError.invalid_request({"message": msgs.CHAT_OPEN_ELSEWHERE.text(pid=pid, path=marker)})
            held = ExitStack()
            held.enter_context(_session_lock(marker))
            session.cancelled = False
            session.updates = TurnUpdates(self.connection, session_id, session.cwd, session.allowed, self.shows, session.told)
            session.steers = TurnInput()
            session.turn = asyncio.create_task(self._turns(session, session_id, text, files, typed, marker))

            def ended(turn: asyncio.Task) -> None:
                held.close()
                if not turn.cancelled():
                    turn.exception()  # a turn no request is waiting on still ends observed

            session.turn.add_done_callback(ended)
        if session.cancels != cancels:
            self._beside(self._hold(session))
        return await self._follow(session, steer)

    async def _turns(self, session: Session, session_id: str, text: str, files: list[str],
                     typed: str, marker: Path) -> None:
        """The turn of ``text`` and ``files``, then one more for each steer no worker took:
        it came after the last tool boundary."""
        from .acp_turn import run_turn

        updates, steers = session.updates, session.steers
        # A terminal may have put the chat on others since.
        told = session.options
        if (now := self._options(session, marker)) != told:
            await self.connection.session_update(session_id=session_id, update=update(
                "config_option_update", configOptions=[
                    each.model_dump(mode="json", by_alias=True, exclude_none=True) for each in now]))
        try:
            while True:
                await run_turn(
                    cwd=session.cwd, session_id=marker.name, text=text, options=session.flags,
                    mcp_servers=session.mcp_servers, emit=updates.emit, approve=updates.approve,
                    steers=steers, files=files, typed=typed, subagents="subagents" in self.shows,
                    whole="js" in self.shows,
                )
                if not steers.waiting:
                    return
                text, files, typed = steers.take_waiting()
        except asyncio.CancelledError:
            with suppress(Exception):
                await updates.send_held()
                await updates.finish_pending("Cancelled")
            raise

    async def _follow(self, session: Session, steer: dict | None) -> acp.PromptResponse:
        """The response of a prompt request to the session's running turn, which
        it began or, with ``steer``, steers."""
        turn, updates, steers = session.turn, session.updates, session.steers

        def refused() -> dict | None:
            """What tells a client that asked for js's `_meta` that the chat has not got the prompt."""
            missed = not updates.began if steer is None else any(each is steer for each in steers.waiting)
            return {"js": {"refused": True}} if missed and "js" in self.shows else None

        held = asyncio.create_task(steers.held.wait())
        try:
            await asyncio.wait({turn, held}, return_when=asyncio.FIRST_COMPLETED)
            if not turn.done():
                return acp.PromptResponse(stop_reason="cancelled")
            await turn
            await updates.finish_pending("Turn ended before the tool returned")
            return acp.PromptResponse(stop_reason="cancelled" if steers.holding else updates.stop_reason,
                                      usage=updates.usage)
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                if not turn.cancelling():
                    turn.cancel()
                with suppress(asyncio.CancelledError, ConnectionError):
                    await turn
                raise
            if not session.cancelled:
                raise
            return acp.PromptResponse(stop_reason="cancelled", field_meta=refused())
        except Exception as exc:
            await updates.finish_pending("Turn failed")
            if steers.holding:
                return acp.PromptResponse(stop_reason="cancelled")
            raise TurnFailed(-32603, str(exc)[:ERROR_CHARS] or "js turn failed", refused()) from exc
        finally:
            held.cancel()
            if session.turn is turn and turn.done():
                session.turn = None

    def _stop(self, session: Session, turn: asyncio.Task | None = None) -> None:
        """End ``turn``, the turn a cancel was for (None: the session's turn),
        if it is still the session's and still running."""
        session.stop = None
        turn = turn or session.turn
        if turn is not None and turn is session.turn and not turn.done():
            session.cancelled = True
            turn.cancel()

    @staticmethod
    async def _at_rest(session: Session) -> None:
        """Wait until the turn a cancel was for has ended or stands still."""
        if session.turn is None:
            return
        held = asyncio.create_task(session.steers.held.wait())
        try:
            await asyncio.wait({held, session.turn}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            held.cancel()

    async def cancel(self, session_id: str, **kwargs: Any) -> None:
        """Stop the session's turn: no model call and no tool starts after
        this. The protocol has no steer, so a client that steers sends a cancel
        and then the prompt: what is running, a tool or a subagent, goes on for
        ACP_STEER_TIMEOUT seconds, and the open prompt request is answered at
        once. With nothing running the turn ends, and then it is answered."""
        if (session := self.sessions.get(session_id)) is not None:
            session.cancels += 1
            await self._hold(session)

    def drop_empty(self) -> None:
        """Remove the chats made here that nothing was said in, for a client that asked for js's `_meta`."""
        if "js" in self.shows:
            for session_id, session in self.sessions.items():
                chat = acp_sessions.marker(session.cwd, session_id)
                if not session_store.session_file_of(chat).exists():
                    acp_sessions.hide(chat)

    async def _hold(self, session: Session) -> None:
        """Let the session's turn start nothing more, and end it when no prompt comes."""
        if session.turn is None or session.turn.done() or session.cancelled or session.stop is not None:
            return
        # A client that asked for js's `_meta` steers with a prompt alone: its cancel is a stop.
        wait = 0 if "js" in self.shows else int(settings.knob(run_settings(session.cwd), "ACP_STEER_TIMEOUT"))
        if wait <= 0:
            self._stop(session)
            return
        loop, turn, updates, steers = asyncio.get_running_loop(), session.turn, session.updates, session.steers
        session.stop = loop.call_later(HOLD_SECONDS, self._stop, session, turn)
        updates.quiet.set()
        await steers.hold(updates.running)
        stopping = session.stop
        await self._at_rest(session)
        if session.stop is stopping and not turn.done():
            stopping.cancel()
            session.stop = loop.call_later(wait, self._stop, session, turn)


class Client:
    """What js says to the client, as it goes over the wire (`acp_updates.update`)."""

    def __init__(self, connection: Connection):
        self._connection = connection

    async def session_update(self, session_id: str, update: dict) -> None:
        await self._connection.send_notification("session/update", {"sessionId": session_id, "update": update})

    async def request_permission(self, session_id: str, tool_call: dict, options: list[dict]) -> acp.RequestPermissionResponse:
        return acp.RequestPermissionResponse.model_validate(await self._connection.send_request(
            "session/request_permission", {"sessionId": session_id, "toolCall": tool_call, "options": options}))


async def _serve(options: list[str]) -> int:
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    terminating = False
    agent = Agent(options)

    def terminate() -> None:
        nonlocal terminating
        if not terminating:
            terminating = True
            for session in agent.sessions.values():
                if session.turn and not session.turn.cancelling():
                    session.turn.cancel()
            task.cancel()

    loop.add_signal_handler(signal.SIGTERM, terminate)
    try:
        reader, writer = await stdio_streams(limit=MESSAGE_LIMIT)
        with redirect_stdout(sys.stderr):
            connection = Connection(build_agent_router(agent, use_unstable_protocol=True), writer, reader, listening=False)
            agent.on_connect(Client(connection))
            try:
                await connection.main_loop()
            finally:
                await asyncio.shield(connection.close())
    except asyncio.CancelledError:
        if not terminating:
            raise
    finally:
        agent.drop_empty()
        loop.remove_signal_handler(signal.SIGTERM)
    return 128 + signal.SIGTERM if terminating else 0


def run(options: list[str]) -> int:
    """Serve ACP on stdio until the client disconnects."""
    try:
        return asyncio.run(_serve(options))
    except KeyboardInterrupt:
        return 130
