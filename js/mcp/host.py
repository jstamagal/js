"""MCP host integration for one js turn/session: a lazy server connects at
its first discovery, an eager one as the run starts (`connect_eager`)."""

from __future__ import annotations

import asyncio
import base64
import functools
import hashlib
import itertools
import os
import re
import shutil
from collections.abc import Awaitable, Callable, Iterable, Mapping
from pathlib import Path
from typing import Any

from .. import jail, paranoid, settings as _settings, snippets
from ..mcp_config import CONTROL_TOOLS, MCPConfiguration, MCPServer
from ..toolkit import descriptions
from ..toolkit.core import CatalogEntry, Tool, ToolResult, compact_json
from ..toolkit.discovery import search_tokens
from .client import MCPClient, MCPClientError, Transport
from .redaction import redactor
from .transports import StdioTransport, StreamableHTTPTransport

_NAME_RE = re.compile(r"[^a-z0-9_]+")


def normalize_tool_name(name: str) -> str:
    """Return a conservative model-safe component for a remote tool name."""
    return _NAME_RE.sub("_", str(name).strip().lower().replace("-", "_")).strip("_")


def jailed_launch(context: Any) -> Callable[[list[str], dict[str, str]], tuple[list[str], dict[str, str], str | None]]:
    """How a stdio server of a turn on ``context`` (a ToolContext, or None)
    starts. Outside `js -C` it runs as configured with all of js's
    environment. Under `js -C` it runs in the jail every other tool's
    process runs in (`jail.wrap`): its working directory is the context's,
    its environment is what a jailed command gets (all of js's, or with
    PARANOID_MODE on the names in SHELL_ENV_KEEP; then `JAIL_ENV`), and its
    executable and that file's directory are bound back read-only. The
    configured `env` values come last either way."""
    def launch(argv: list[str], configured: dict[str, str]) -> tuple[list[str], dict[str, str], str | None]:
        active = jail.active()
        if active is None:
            return argv, {**os.environ, **configured}, None
        env = paranoid.tool_environment(context, tuple(getattr(context, "shell_env_allow", ()) or ()))
        jail.apply_environment_map(env, context)
        env.update(configured)
        command = Path(shutil.which(argv[0], path=env.get("PATH") or os.environ.get("PATH")) or argv[0])
        cwd = Path(getattr(context, "cwd", None) or active.root)
        wrapped = jail.wrap([str(command), *argv[1:]], context, cwd=cwd, env=env,
                            extra_ro=(command.parent, command), map_env=False)
        return wrapped, env, str(cwd)
    return launch


def jail_key(context: Any) -> tuple:
    """What a server started for ``context`` was started under: the jail's
    DIR and the settings that shape it (`jail.shape`); () outside a jail."""
    active = jail.active()
    return () if active is None else (str(active.root), jail.shape(context))


def transport_factory(server: MCPServer, *, timeout: float, context: Callable[[], Any]) -> Callable[[], Transport]:
    """What makes ``server``'s transport, anew for each connection.
    ``context`` gives the ToolContext a stdio server starts for (`jailed_launch`)."""
    if server.transport == "stdio":
        return lambda: StdioTransport(
            server.command or "", server.args, env=server.env, name=server.name,
            launch=jailed_launch(context()),
        )
    return lambda: StreamableHTTPTransport(
        server.url or "", headers=server.headers, name=server.name, timeout=timeout
    )


MAX_PUBLIC_TOOL_NAME = 64
# The controls that list what a server has, and the client call each makes.
_LIST_CONTROLS = {
    "mcp_resource_list": "list_resources",
    "mcp_resource_templates": "list_resource_templates",
    "mcp_prompt_list": "list_prompts",
}
# How the line for a server that is off under `js -C` starts.
_OFF = "off in this jailed run"


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:6]


def _bounded_public_name(server: str, component: str) -> str:
    """server__tool, trimmed to the provider's function-name limit.

    Providers commonly reject names over 64 characters, which would fail the
    whole request rather than hide one tool. Keep the server prefix readable
    and shorten the tool component, ending with a short hash so two long
    remote names cannot collapse onto the same public name.
    """
    public = f"{server}__{component}"
    if len(public) <= MAX_PUBLIC_TOOL_NAME:
        return public
    digest = _digest(public)
    prefix = server[: max(1, min(len(server), MAX_PUBLIC_TOOL_NAME // 3))]
    room = MAX_PUBLIC_TOOL_NAME - len(prefix) - len(digest) - 3  # two underscores plus one
    return f"{prefix}__{component[: max(1, room)]}_{digest}"


def _collision_public_name(
    server: str,
    component: str,
    remote: str,
    occurrence: int,
    *,
    scope: str = "",
) -> str:
    """Return a stable bounded alias for one normalization-colliding remote name."""
    return _bounded_public_name(server, f"{component}_{_digest(f'{scope}\0{remote}\0{occurrence}')}")


def _valid_media_data(data: Any) -> bool:
    """Strict base64 only: anything else would break the provider request."""
    try:
        base64.b64decode(str(data), validate=True)
    except (ValueError, TypeError):
        return False
    return True


def _safe_content_block(item: dict[str, Any]) -> dict[str, Any]:
    """Replace undecodable media before it can reach model conversion."""
    kind = item.get("type")
    if kind in {"image", "audio"} and not _valid_media_data(item.get("data", "")):
        return {"type": "text", "text": f'[{kind} content suppressed]'}
    resource = item.get("resource")
    if kind == "resource" and isinstance(resource, dict) and not _valid_media_data(resource.get("blob", "")):
        return {"type": "text", "text": '[embedded resource content suppressed]'}
    return item


def mcp_tool_result(result: dict[str, Any]) -> ToolResult:
    blocks = [_safe_content_block(item) for item in result["content"]]
    if result.get("structuredContent") is not None:
        blocks.append({"type": "structured", "value": result["structuredContent"]})
    return ToolResult(blocks=blocks, is_error=bool(result.get("isError")))


def resource_result(result: dict[str, Any]) -> ToolResult:
    blocks: list[dict[str, Any]] = []
    for item in result["contents"]:
        uri = item.get("uri", "")
        if "text" in item:
            blocks.append({"type": "text", "text": f'[{uri}]\n{item["text"]}'})
        elif "blob" in item and not _valid_media_data(item["blob"]):
            blocks.append({"type": "text", "text": '[resource content suppressed]'})
        elif "blob" in item:
            blocks.append({
                "type": "resource",
                "resource": {
                    "uri": uri,
                    "mimeType": item.get("mimeType", "application/octet-stream"),
                    "blob": item["blob"],
                },
            })
    return ToolResult(blocks=blocks)


def prompt_result(result: dict[str, Any]) -> ToolResult:
    """Preserve prompt media while rendering roles in a deterministic text form."""
    blocks: list[dict[str, Any]] = []
    if result.get("description"):
        blocks.append({"type": "text", "text": f'[description]\n{result["description"]}'})
    for message in result["messages"]:
        role = message.get("role", "user")
        content = message.get("content")
        if not isinstance(content, dict):
            blocks.append({"type": "text", "text": f'[{role}]\n{compact_json(content)}'})
            continue
        item = _safe_content_block(content)
        if item.get("type") == "text":
            blocks.append({"type": "text", "text": f'[{role}]\n{item.get("text", "")}'})
        else:
            blocks.append({"type": "text", "text": f'[{role}]'})
            blocks.append(item)
    return ToolResult(blocks=blocks)


# A tool of a server: the server's name, the tool's name there, and its
# tools/list entry with the server's credentials masked.
type RemoteTool = tuple[str, str, dict[str, Any]]


class Server:
    """One configured server and all the host knows of it."""

    def __init__(self, config: MCPServer) -> None:
        self.config = config
        self.redact = redactor(config)
        # Its session, from the first time something needs it.
        self.client: MCPClient | None = None
        # What the client's server was started under (`jail_key`).
        self.started_under: tuple = ()
        # Its last failure, redacted; "" once it works again.
        self.error = ""
        # Whether its tools, if it has any, are to be listed before the next
        # model call: it was just connected, or it said they changed.
        self.stale = False
        # What it last listed, each tool's name first in the letters a
        # public name has.
        self.listed: list[tuple[str, RemoteTool]] = []

    def called(self, name: str) -> bool:
        """Whether the casefolded ``name`` is this server's, as configured or normalized."""
        return name in (self.config.name.casefold(), self.config.normalized_name.casefold())


# What js does with each notification that is an event.
_NOTIFICATION_EVENTS = {
    "notifications/message": "mcp_log",
    "notifications/progress": "mcp_progress",
    "notifications/resources/updated": "mcp_resource_updated",
}


class MCPHost:
    """Own clients and lazy remote metadata for one js session."""

    def __init__(
        self,
        config: MCPConfiguration,
        *,
        client_factory: Callable[..., MCPClient] = MCPClient,
        telemetry: Any = None,
        event_sink: Callable[..., Any] | None = None,
    ) -> None:
        self.config = config
        self.servers = {server.name: Server(server) for server in config.servers}
        self.request_timeout = float(config.request_timeout_s or _settings.default_value("MCP_TIMEOUT"))
        self._client_factory = client_factory
        self.telemetry = telemetry
        self.event_sink = event_sink
        self.channel_sink: Callable[[str, dict[str, Any]], Any] | None = None
        # The ToolContext of the turn the host works for, whose jail settings
        # its stdio servers start under (`jailed_launch`); the turn sets it.
        self.tool_context: Any = None
        # Every server's tools by the name the model calls them by.
        self.remote_tools: dict[str, RemoteTool] = {}
        # A catalog line for each name that more than one tool came to.
        self._collisions: tuple[CatalogEntry, ...] = ()
        self._reserved_public_names: set[str] = set()
        self._reported_public_collisions: set[str] = set()
        # One `connect_eager` at a time: the REPL's at its start and a turn's.
        self._eager_lock = asyncio.Lock()
        # The eager servers `connect_eager` has said are down.
        self._eager_reported: set[str] = set()
        self._closed = False
        # `control_tools`: the descriptions' generation it was read at, and it.
        self._controls: tuple[int, tuple[tuple[str, str], ...]] | None = None

    @property
    def clients(self) -> dict[str, MCPClient]:
        """The session of each server something has needed so far."""
        return {name: server.client for name, server in self.servers.items() if server.client is not None}

    def control_tools(self) -> tuple[tuple[str, str], ...]:
        """Each MCP control's name and description, read once per host and
        again only after the descriptions are reloaded (`/tools edit`)."""
        current = descriptions.generation()
        if self._controls is None or self._controls[0] != current:
            self._controls = (current, tuple((name, descriptions.load_description(name)) for name in CONTROL_TOOLS))
        return self._controls[1]

    def reserve_public_names(self, names: set[str]) -> None:
        """Withhold MCP names already claimed by the turn's native surface."""
        reserved = {name.casefold() for name in names}
        if not reserved <= self._reserved_public_names:
            self._reserved_public_names |= reserved
            self._name_tools()

    def _public_name_reserved(self, public: str) -> bool:
        if public.casefold() not in self._reserved_public_names:
            return False
        self._report_collision(public)
        return True

    def _report_collision(self, public: str, **payload: Any) -> None:
        """Raise the event for a name more than one tool came to, once per host."""
        if public not in self._reported_public_collisions:
            self._reported_public_collisions.add(public)
            self._event("mcp_catalog_collision", tool=public, **payload)

    def _available(self, name: str, reach: Any) -> bool:
        """Whether the host has tool ``name`` and ``reach``, the agent's tool
        list as it stands for MCP (`policy.McpReach`; None is no list), makes
        it loadable."""
        if self._closed:
            return False
        remote = self.remote_tools.get(name)
        if remote is None and (name not in CONTROL_TOOLS or self._public_name_reserved(name)):
            return False
        server = "" if remote is None else self.servers[remote[0]].config.normalized_name
        return reach is None or reach.admits(name, server)

    def _reached(self, reach: Any) -> list[Server]:
        """The servers ``reach`` lets the agent have anything of."""
        return [server for server in self.servers.values()
                if reach is None or reach.reaches(server.config.normalized_name)]

    def _eager_server(self, server: Server, reach: Any) -> bool:
        """Whether ``reach`` can make a tool of ``server`` eager."""
        config = server.config
        return config.load == "eager" if reach is None else reach.eager_server(config.normalized_name, config.load)

    async def connect_eager(self, reach: Any = None, *, say: bool = True) -> tuple[tuple[str, str], ...]:
        """Connect the servers whose tools ``reach`` (`policy.McpReach`, the
        agent's tool list as it stands for MCP; None is no list) can make
        eager, and list their tools, so `eager_names` has them before the
        first model call. A server already up under this turn's jail is
        left as it is, one up under another is started again, and one
        whose last start failed is not tried again here: tool_discovery
        retries it, and its catalog line says why it is down.
        Returns each such server that is down, with its error, once per
        host; nothing, and none counted as said, when not ``say``."""
        self._require_open()
        async with self._eager_lock:
            eager = [server for server in self.servers.values() if self._eager_server(server, reach)]
            await self._connect(server for server in eager if not server.error)
            if not say:
                return ()
            down = tuple((server.config.name, server.error) for server in eager
                         if server.error and server.config.name not in self._eager_reported)
            self._eager_reported.update(name for name, _error in down)
            return down

    def server_loads(self, reach: Any = None) -> tuple[tuple[str, str, str], ...]:
        """Each server ``reach`` lets the agent have: its name, `eager` when
        a tool of it can be eager for the agent, else `lazy`, and its last
        error ("" when none)."""
        names = self.eager_names(reach)
        eager = {self.remote_tools[name][0] for name in names}
        known = {remote[0] for remote in self.remote_tools.values()}

        def load(server: Server) -> str:
            # Once its tools are known, a server is eager when one of them is.
            name = server.config.name
            return "eager" if (name in eager if name in known else self._eager_server(server, reach)) else "lazy"

        return tuple((server.config.name, load(server), server.error) for server in self._reached(reach))

    def eager_names(self, reach: Any = None) -> frozenset[str]:
        """The tools the host knows that ``reach`` makes eager: on the
        agent's surface without a load (`policy.McpReach.mode`)."""
        names = set()
        for public, (server_name, _remote, _raw) in self.remote_tools.items():
            config = self.servers[server_name].config
            mode = config.load if reach is None else reach.mode(public, config.normalized_name, config.load)
            if mode == "eager":
                names.add(public)
        return frozenset(names)

    def initial_catalog(self, reach: Any = None) -> tuple[CatalogEntry, ...]:
        """Only generic controls are visible before an MCP-scoped discovery."""
        return tuple(
            CatalogEntry(f"mcp:{name}", name, description, "mcp", "mcp")
            for name, description in self.control_tools() if self._available(name, reach)
        )

    def is_server_source(self, source: str, reach: Any = None) -> bool:
        """Return whether source exactly names one configured MCP server."""
        scope = source.strip().casefold()
        return any(server.called(scope) for server in self._reached(reach))

    async def discover(self, query: str = "", source: str = "", *, aliases: Mapping[str, str] | None = None,
                       reach: Any = None) -> tuple[CatalogEntry, ...]:
        """Connect the servers the query is about and list what they offer,
        unranked. With ``reach`` (`policy.McpReach`, the agent's tool list as
        it stands for MCP) only the servers it reaches are connected and only
        what it admits is listed."""
        self._require_open()
        scope = source.strip().casefold()
        servers = self._reached(reach)
        if scope and scope != "mcp":
            servers = [server for server in servers if server.called(scope)]
            await self._connect(servers, retry=True)
        else:
            await self._connect(self._asked_about(servers, search_tokens(query) - {"mcp"}, aliases or {}), retry=True)
        entries = [entry for server in servers if scope != "mcp" for entry in self._server_entries(server, reach)]
        if scope in ("", "mcp"):
            entries += self.initial_catalog(reach)
            entries += (entry for entry in self._collisions
                        if entry.source == "mcp" and (reach is None or reach.admits(entry.name)))
        return tuple(sorted(entries, key=lambda entry: entry.id))

    @staticmethod
    def _asked_about(servers: list[Server], terms: set[str], aliases: Mapping[str, str]) -> list[Server]:
        """The ones of ``servers`` that ``terms`` name, by a server's own
        words or by the alias of a tool of it; all when they name none."""
        named = [server for server in servers if terms & search_tokens(
            f"{server.config.name} {server.config.normalized_name} {server.config.transport}")]
        if not named:
            return servers
        targets = [canonical for canonical, public in aliases.items() if terms & search_tokens(public)]
        return [server for server in servers if server in named or any(target.startswith((
            f"{server.config.normalized_name}__",
            f"{server.config.normalized_name[:MAX_PUBLIC_TOOL_NAME // 3]}__",
        )) for target in targets)]

    def _server_entries(self, server: Server, reach: Any) -> list[CatalogEntry]:
        """The catalog's lines for ``server``: its state, and its tools that
        ``reach`` admits."""
        config = server.config
        entries = [entry for entry in self._collisions if entry.source == config.name]
        if server.error:
            said = server.error if server.error.startswith(_OFF) else f'MCP server error: {server.error}'
            entries.append(CatalogEntry(f"mcp:server-error:{config.normalized_name}", config.name, said[:240],
                                        "mcp", config.name, loadable=False))
        if server.client is not None and server.client.initialized:
            offers = [name for name in ("prompts", "resources", "tools") if name in server.client.capabilities]
            entries.append(CatalogEntry(
                f"mcp:server:{normalize_tool_name(config.name)}", config.name,
                snippets.render("mcp-server-connected", DETAIL=", ".join(offers) or "connected"),
                "mcp", config.name, loadable=False,
            ))
        for public, (name, _remote, raw) in self.remote_tools.items():
            if name == config.name and self._available(public, reach):
                entries.append(CatalogEntry(
                    f"mcp:{public}", public, str(raw.get("description") or raw.get("title") or 'MCP tool')[:240],
                    "mcp", name,
                    search_text=raw.get("description") or "", schema=raw.get("inputSchema"),
                ))
        return entries

    def _record_error(self, server: Server, exc: Exception, *, starting: bool = False) -> None:
        """Keep ``exc`` as ``server``'s last error. A stdio server that did
        not start (``starting``) in a jailed run is off in that run, said in
        one line."""
        if self._closed:
            return
        raw = str(exc).strip() or type(exc).__name__
        active = jail.active()
        if starting and active is not None and server.config.transport == "stdio":
            why = " ".join(next((line for line in reversed(raw.splitlines()) if line.strip()), raw).split())
            raw = (f"{_OFF} (js -C {active.root}): it does not start inside the jail, where JAIL_BIND "
                   f"adds the paths it needs. It said: {why}")
        server.error = server.redact(raw)
        self._event("mcp_server_error", server=server.config.name, error=server.error)

    def _require_open(self) -> None:
        """A closed host stays closed: nothing connects, refreshes or calls again."""
        if self._closed:
            raise MCPClientError("MCP host is closed")

    async def _connect(self, servers: Iterable[Server], *, retry: bool = False) -> None:
        """Bring ``servers`` up side by side, keeping the error of each that
        fails, and list the tools of those whose list is stale. With
        ``retry``, one that is up but whose last listing failed is asked again."""
        async def connect(server: Server) -> None:
            try:
                await self._client(server)
            except Exception as exc:  # noqa: BLE001 - one server down leaves the others
                self._record_error(server, exc, starting=True)
            else:
                server.stale = server.stale or (retry and bool(server.error))

        await asyncio.gather(*map(connect, servers))
        await self.refresh()

    async def _client(self, server: Server) -> MCPClient:
        """``server``'s session, connected, under this turn's jail."""
        self._require_open()
        # A stdio server is a process js starts, inside the jail under
        # `js -C`. An HTTP server runs where its operator put it; the jail
        # shares the network, and reaches it as it reaches any listener.
        under = jail_key(self.tool_context) if server.config.transport == "stdio" else ()
        if server.client is not None and server.started_under != under:
            # Started outside this jail, or under other jail settings: it
            # serves nothing more, and starts again under these.
            stopped, server.client = server.client, None
            server.listed = []
            self._name_tools()
            await stopped.close()
        if server.client is None:
            server.client = self._client_factory(
                transport_factory(server.config, timeout=self.request_timeout, context=lambda: self.tool_context),
                on_notification=functools.partial(self._notified, server),
            )
            server.started_under = under
        client = server.client
        if not client.initialized:
            await client.initialize(timeout=self.request_timeout)
            if self._closed:
                await client.close()
                self._require_open()
            server.error = ""
            server.stale = True
        return client

    def _notified(self, server: Server, method: str, params: dict[str, Any]) -> None:
        if method == "notifications/tools/list_changed":
            server.stale = True
        elif method == "notifications/claude/channel":
            if self.channel_sink is not None:
                self.channel_sink(server.config.name, server.redact(params))
        elif method in _NOTIFICATION_EVENTS:
            self._event(_NOTIFICATION_EVENTS[method], **{**server.redact(params), "server": server.config.name})

    def _event(self, kind: str, /, **payload: Any) -> None:
        # A server's notification fields arrive as keywords; the names the
        # receivers take positionally (telemetry's ``kind``, the event sink's
        # ``event``, either's ``self``) are renamed, never dropped.
        def renamed(reserved: tuple[str, ...]) -> dict[str, Any]:
            fields = dict(payload)
            for name in reserved:
                if name in fields:
                    alias = f"notification_{name}"
                    if alias in fields:
                        fields["notification_fields"] = dict(payload)
                    fields[alias] = fields.pop(name)
            return fields

        if self.telemetry is not None:
            self.telemetry.event(kind, **renamed(("kind", "self")))
        if self.event_sink is not None:
            self.event_sink(kind, **renamed(("event", "self")))

    async def refresh(self) -> None:
        """List again the tools of each server whose list is stale. One whose
        listing fails keeps the tools it had, and is asked again when it says
        its tools changed or a discovery reaches it."""
        self._require_open()
        stale = [server for server in self.servers.values()
                 if server.stale and server.client is not None and "tools" in server.client.capabilities]
        if stale:
            await asyncio.gather(*map(self._list_tools, stale))
            self._require_open()
            self._name_tools()

    async def _list_tools(self, server: Server) -> None:
        server.stale = False
        try:
            listed = await server.client.list_tools(timeout=self.request_timeout)
        except asyncio.CancelledError:
            server.stale = True
            raise
        except Exception as exc:  # noqa: BLE001 - one server down leaves the others
            self._record_error(server, exc)
            return
        server.error = ""
        server.listed = [
            (component, (server.config.name, raw["name"], server.redact(raw))) for raw in listed
            if isinstance(raw.get("name"), str) and (component := normalize_tool_name(server.redact(raw["name"])))
        ]

    def _name_tools(self) -> None:
        """Give each listed tool the name the model calls it by, server__tool.
        Tools that come to the same one each get a name of their own instead,
        and the catalog a line that says so."""
        claims: dict[str, list[tuple[str, RemoteTool]]] = {}
        for server in self.servers.values():
            for component, tool in server.listed:
                public = _bounded_public_name(server.config.normalized_name, component)
                claims.setdefault(public, []).append((component, tool))
        self.remote_tools = {}
        collisions = []
        for public, same in claims.items():
            if self._public_name_reserved(public):
                continue
            if len(same) == 1:
                self.remote_tools[public] = same[0][1]
                continue
            servers = [tool[0] for _component, tool in same]
            across = len(set(servers)) > 1
            exposed: list[tuple[str, str]] = []
            for component, tool in same:
                name, remote, raw = tool
                aliases = (_collision_public_name(self.servers[name].config.normalized_name, component, remote,
                                                  occurrence, scope=name if across else "")
                           for occurrence in itertools.count())
                alias = next(alias for alias in aliases if alias not in claims and alias not in self.remote_tools)
                if not self._public_name_reserved(alias):
                    self.remote_tools[alias] = tool
                    exposed.append((raw["name"], alias) if not across else (f'{name}/{raw["name"]}', alias))
            if across:
                self._report_collision(public, servers=servers)
                said = (f'use disambiguated IDs {", ".join(f"{name} as mcp:{alias}" for name, alias in exposed)}.'
                        if exposed else 'a native tool holds every disambiguated name, so none is loadable.')
                digest = _digest("\0".join((public, *(f"{tool[0]}/{tool[1]}" for _component, tool in same))))
                collisions.append(CatalogEntry(
                    f"mcp:collision:cross:{digest}", public,
                    f'MCP tools from multiple servers collide as {public}; {said}', "mcp", "mcp", loadable=False))
            else:
                server = self.servers[servers[0]].config
                self._report_collision(public, server=server.name,
                                       remote_names=[tool[2]["name"] for _component, tool in same])
                said = (f'MCP tool names {", ".join(name for name, _alias in exposed)} normalize to the same public '
                        f'name; exposed with disambiguated names: {", ".join(alias for _name, alias in exposed)}')
                collisions.append(CatalogEntry(
                    f"mcp:collision:{server.normalized_name}:{_digest(f'{server.name}\0{public}')}", public,
                    said[:240], "mcp", server.name, loadable=False))
        self._collisions = tuple(collisions)

    def server_instructions(self, names: Iterable[str] = (), server: str = "") -> dict[str, str]:
        """Initialize-time instructions for `server` and the servers behind tool `names`."""
        servers = {self.remote_tools[name][0] for name in names if name in self.remote_tools} | {server}
        return {name: self.servers[name].redact(client.instructions) for name, client in sorted(self.clients.items())
                if name in servers and client.instructions.strip()}

    def load(self, item_id: str, reach: Any = None) -> list[str] | None:
        """Validate one catalog id; the caller owns the turn-scoped loaded set."""
        name = item_id.removeprefix("mcp:")
        return [name] if self._available(name, reach) else None

    def tools(self, loaded: Iterable[str] = (), reach: Any = None) -> tuple[Tool, ...]:
        """The ``loaded`` tools the host has, as ``reach`` admits them. A
        tool made here answers to ``reach`` at every call: a control works
        only on a server it reaches."""
        return tuple(self._remote_tool(name, reach) if name in self.remote_tools else self._control_tool(name, reach)
                     for name in sorted(set(loaded)) if self._available(name, reach))

    async def _ask[Result](self, server: Server, request: Callable[[MCPClient], Awaitable[Result]]) -> Result:
        """What ``request`` gets from ``server``, or the error it raises,
        without the server's credentials."""
        try:
            # The server as this turn's jail has it: one started under
            # another is started again first.
            return server.redact(await request(await self._client(server)))
        except Exception as exc:
            exc.args = (server.redact(str(exc).strip()) or type(exc).__name__,)
            raise exc from None

    def _remote_tool(self, name: str, reach: Any) -> Tool:
        raw = self.remote_tools[name][2]
        given = raw.get("inputSchema")
        schema = given if isinstance(given, dict) else {}
        properties = schema.get("properties")
        required = schema.get("required")

        async def call(**kwargs: Any) -> ToolResult:
            if not self._available(name, reach):
                return ToolResult.text(f'ERROR: MCP tool {name!r} is no longer available', is_error=True)
            server, remote, _raw = self.remote_tools[name]
            try:
                return mcp_tool_result(await self._ask(self.servers[server], lambda client: client.call_tool(
                    remote, kwargs, timeout=self.request_timeout)))
            except Exception as exc:  # noqa: BLE001 - the agent gets the reason, not a traceback
                return ToolResult.text(f"ERROR: MCP server {server!r} tool {remote!r} failed: {exc}", is_error=True)

        if schema.get("type") != "object" or not isinstance(schema.get("properties", {}), dict):
            schema = {"type": "object", "properties": properties if isinstance(properties, dict) else {},
                      "required": required if isinstance(required, list) else [], "additionalProperties": False}
        return Tool(
            name,
            str(raw.get("description") or 'MCP tool'),
            call,
            properties if isinstance(properties, dict) else {},
            tuple(required) if isinstance(required, list) else (),
            input_schema=dict(schema),
        )

    def _control_tool(self, name: str, reach: Any) -> Tool:
        async def ask(server: str, method: str, *args: Any) -> Any:
            found = self.servers.get(server)
            self._require_open()
            if found is None or found.client is None or found not in self._reached(reach):
                raise ValueError(f'MCP server {server!r} is not initialized')
            return await self._ask(found, lambda client: getattr(client, method)(*args, timeout=self.request_timeout))

        text = {"type": "string"}
        params: dict[str, Any] = {"server": text, "uri": text}
        required = ("server", "uri")
        if name in _LIST_CONTROLS:
            async def handler(server: str):
                return compact_json(await ask(server, _LIST_CONTROLS[name]))
            params, required = {"server": text}, ("server",)
        elif name == "mcp_resource_read":
            async def handler(server: str, uri: str):
                return resource_result(await ask(server, "read_resource", uri))
        elif name == "mcp_prompt_get":
            async def handler(server: str, name: str, arguments: dict | None = None):
                return prompt_result(await ask(server, "get_prompt", name, arguments or None))
            params = {"server": text, "name": text, "arguments": {"type": "object", "additionalProperties": text}}
            required = ("server", "name")
        else:
            subscribe = name == "mcp_resource_subscribe"

            async def handler(server: str, uri: str):
                await ask(server, "subscribe_resource" if subscribe else "unsubscribe_resource", uri)
                return compact_json({"server": server, "uri": uri, "subscribed": subscribe})
        return Tool(name, dict(self.control_tools())[name], handler, params, required)

    async def close(self) -> None:
        self._closed = True
        clients = self.clients
        for server in self.servers.values():
            server.client, server.error = None, ""
        self.remote_tools = {}
        await asyncio.gather(*(client.close() for client in clients.values()), return_exceptions=True)
