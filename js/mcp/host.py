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
from types import MappingProxyType
from typing import Any

from .. import jail, paranoid, settings as _settings, snippets
from ..mcp_config import CONTROL_TOOLS, MCPConfiguration, MCPServer
from ..toolkit import descriptions, policy
from ..toolkit.core import CatalogEntry, Tool, ToolResult, compact_json
from ..toolkit.discovery import search_tokens
from .client import MCPClient, MCPClientError, Transport
from .redaction import redactor
from .transports import StdioTransport, StreamableHTTPTransport

# Some providers refuse a whole request over one longer name.
MAX_PUBLIC_TOOL_NAME = 64
# How the line for a server that is off under `js -C` starts.
_OFF = "off in this jailed run"


def normalize_tool_name(name: str) -> str:
    return re.sub(r"[^a-z0-9_]+", "_", name.strip().lower().replace("-", "_")).strip("_")


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:6]


def _public_name(server: str, component: str) -> str:
    """server__tool; past the limit both are cut, and a hash tells two long names apart."""
    public = f"{server}__{component}"
    if len(public) <= MAX_PUBLIC_TOOL_NAME:
        return public
    head = server[:MAX_PUBLIC_TOOL_NAME // 3]  # `policy.server_heads` knows this cut
    return f"{head}__{component[:MAX_PUBLIC_TOOL_NAME - len(head) - 9]}_{_digest(public)}"


def jailed_launch(context: Any, argv: list[str],
                  configured: dict[str, str]) -> tuple[list[str], dict[str, str], str | None]:
    """How a stdio server of a turn on ``context`` (a ToolContext, or None)
    starts (`transports.Launch`). Under `js -C` it gets the environment and the
    jail of every other tool's process, with its executable and that file's
    directory bound back read-only."""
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


def jail_key(context: Any) -> tuple:
    """The jail settings a server started for ``context`` runs under; () outside a jail."""
    active = jail.active()
    return () if active is None else (str(active.root), jail.shape(context))


def transport_factory(server: MCPServer, *, timeout: float, context: Callable[[], Any]) -> Callable[[], Transport]:
    """What makes ``server``'s transport, anew for each connection."""
    if server.transport == "stdio":
        return lambda: StdioTransport(server.command, server.args, env=server.env, name=server.name,
                                      launch=functools.partial(jailed_launch, context()))
    return lambda: StreamableHTTPTransport(server.url, headers=server.headers, name=server.name, timeout=timeout)


def _checked(block: dict[str, Any], resource_label: str = "embedded resource") -> dict[str, Any]:
    """``block``, or a text in its place when its media is not base64: a
    provider refuses the whole request over it. A file may be empty, a
    picture may not."""
    kind, resource = block.get("type"), block.get("resource")
    data, label = "", kind
    if kind in {"image", "audio"}:
        data = block.get("data") or None
    elif kind == "resource" and isinstance(resource, dict):
        data, label = resource.get("blob") or "", resource_label
    try:
        base64.b64decode(data, validate=True)
    except (ValueError, TypeError):
        return {"type": "text", "text": f"[{label} content suppressed]"}
    return block


def mcp_tool_result(result: dict[str, Any]) -> ToolResult:
    blocks = [_checked(block) for block in result["content"]]
    if result.get("structuredContent") is not None:
        blocks.append({"type": "structured", "value": result["structuredContent"]})
    return ToolResult(blocks, is_error=bool(result.get("isError")))


def resource_result(result: dict[str, Any]) -> ToolResult:
    return ToolResult([
        {"type": "text", "text": f'[{item.get("uri", "")}]\n{item["text"]}'} if "text" in item
        else _checked({"type": "resource", "resource": item}, "resource")
        for item in result["contents"] if "text" in item or "blob" in item])


def prompt_result(result: dict[str, Any]) -> ToolResult:
    said = [("description", {"type": "text", "text": result["description"]})] if result.get("description") else []
    said += [(message.get("role", "user"), message.get("content")) for message in result["messages"]]
    blocks: list[dict[str, Any]] = []
    for label, content in said:
        if not isinstance(content, dict):
            content = {"type": "text", "text": compact_json(content)}
        content = _checked(content)
        if content.get("type") == "text":
            blocks.append({"type": "text", "text": f'[{label}]\n{content.get("text", "")}'})
        else:
            blocks += {"type": "text", "text": f"[{label}]"}, content
    return ToolResult(blocks)


# Each control tool: the client call it makes, the arguments that takes
# beside the server, and what the model gets of its answer (None: its JSON).
_CONTROLS: dict[str, tuple[str, tuple[str, ...], Callable[[Any], Any] | None]] = {
    "mcp_resource_list": ("list_resources", (), None),
    "mcp_resource_templates": ("list_resource_templates", (), None),
    "mcp_resource_read": ("read_resource", ("uri",), resource_result),
    "mcp_resource_subscribe": ("subscribe_resource", ("uri",), None),
    "mcp_resource_unsubscribe": ("unsubscribe_resource", ("uri",), None),
    "mcp_prompt_list": ("list_prompts", (), None),
    "mcp_prompt_get": ("get_prompt", ("name", "arguments"), prompt_result),
}


@functools.lru_cache(maxsize=1)
def _control_tools(_generation: int) -> tuple[tuple[str, str], ...]:
    return tuple((name, descriptions.load_description(name)) for name in CONTROL_TOOLS)


# A tool of a server: the server's name, the tool's name there, and its
# tools/list entry with the server's credentials masked.
type RemoteTool = tuple[str, str, dict[str, Any]]


class Server:
    def __init__(self, config: MCPServer) -> None:
        self.config = config
        self.redact = redactor(config)
        self.client: MCPClient | None = None
        self.started_under: tuple = ()  # `jail_key`
        self.error = ""  # the last failure, redacted; "" once it works again
        self.stale = False  # its tools are to be listed before the next model call
        # Its last listing: each tool's normalized name with its remote tuple.
        self.listed: list[tuple[str, RemoteTool]] = []

    def called(self, name: str) -> bool:
        return name in (self.config.name.casefold(), self.config.normalized_name.casefold())


_NOTIFICATION_EVENTS = {
    "notifications/message": "mcp_log",
    "notifications/progress": "mcp_progress",
    "notifications/resources/updated": "mcp_resource_updated",
}


class MCPHost:
    """One js session's MCP servers. ``reach`` in its methods is the agent's
    tool list as it stands for MCP (`policy.McpReach`); None is no list."""

    def __init__(self, config: MCPConfiguration, *, client_factory: Callable[..., MCPClient] = MCPClient,
                 telemetry: Any = None, event_sink: Callable[..., Any] | None = None) -> None:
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
        self.remote_tools: dict[str, RemoteTool] = {}  # by the name the model calls them by
        self._collisions: list[CatalogEntry] = []
        self._reserved_public_names: set[str] = set()
        self._reported_public_collisions: set[str] = set()
        # One `connect_eager` at a time: the REPL's at its start and a turn's.
        self._eager_lock = asyncio.Lock()
        self._eager_reported: set[str] = set()
        self._closed = False

    @property
    def clients(self) -> dict[str, MCPClient]:
        return {name: server.client for name, server in self.servers.items() if server.client is not None}

    def control_tools(self) -> tuple[tuple[str, str], ...]:
        """Each MCP control's name and description. Every `tools` lookup asks."""
        return _control_tools(descriptions.generation())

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
        if public not in self._reported_public_collisions:
            self._reported_public_collisions.add(public)
            self._event("mcp_catalog_collision", tool=public, **payload)

    def _available(self, name: str, reach: Any) -> bool:
        if self._closed:
            return False
        remote = self.remote_tools.get(name)
        if remote is None and (name not in CONTROL_TOOLS or self._public_name_reserved(name)):
            return False
        server = "" if remote is None else self.servers[remote[0]].config.normalized_name
        return reach is None or reach.admits(name, server)

    def _reached(self, reach: Any) -> list[Server]:
        return [server for server in self.servers.values()
                if reach is None or reach.reaches(server.config.normalized_name)]

    def _eager_server(self, server: Server, reach: Any) -> bool:
        config = server.config
        return config.load == "eager" if reach is None else reach.eager_server(config.normalized_name, config.load)

    async def connect_eager(self, reach: Any = None, *, say: bool = True) -> tuple[tuple[str, str], ...]:
        """Connect the servers that can have an eager tool, and list their
        tools, so `eager_names` has them before the first model call. One whose
        last start failed is skipped: a tool_discovery that reaches it tries
        again. Returns each such server that is down, with its error, once per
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
        """Each server the agent has: its name, `eager` when a tool of it can
        be eager for the agent, else `lazy`, and its last error ("" when none)."""
        eager = {self.remote_tools[name][0] for name in self.eager_names(reach)}
        known = {remote[0] for remote in self.remote_tools.values()}
        loads = []
        for server in self._reached(reach):
            # Once its tools are known, a server is eager when one of them is.
            name = server.config.name
            can = name in eager if name in known else self._eager_server(server, reach)
            loads.append((name, "eager" if can else "lazy", server.error))
        return tuple(loads)

    def eager_names(self, reach: Any = None) -> frozenset[str]:
        """The known tools that are on the agent's surface without a load."""
        def mode(public: str, config: MCPServer) -> str:
            return config.load if reach is None else reach.mode(public, config.normalized_name, config.load)

        return frozenset(public for public, remote in self.remote_tools.items()
                         if mode(public, self.servers[remote[0]].config) == "eager")

    def initial_catalog(self, reach: Any = None) -> tuple[CatalogEntry, ...]:
        return tuple(
            CatalogEntry(f"mcp:{name}", name, description, "mcp", "mcp")
            for name, description in self.control_tools() if self._available(name, reach)
        )

    def is_server_source(self, source: str, reach: Any = None) -> bool:
        scope = source.strip().casefold()
        return any(server.called(scope) for server in self._reached(reach))

    async def discover(self, query: str = "", source: str = "", *, aliases: Mapping[str, str] | None = None,
                       reach: Any = None) -> tuple[CatalogEntry, ...]:
        """Connect the servers the query is about and list what they offer,
        unranked: ``source``'s, or every server's and the controls."""
        self._require_open()
        servers = self._reached(reach)
        if scope := source.strip().casefold():
            asked = servers = [server for server in servers if server.called(scope)]
        else:
            asked = self._asked_about(servers, search_tokens(query) - {"mcp"}, aliases or {})
        await self._connect(asked, retry=True)
        entries = [entry for server in servers for entry in self._server_entries(server, reach)]
        if not scope:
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
        return [server for server in servers if server in named or any(
            target.startswith(policy.server_heads(server.config.normalized_name)) for target in targets)]

    def _server_entries(self, server: Server, reach: Any) -> list[CatalogEntry]:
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
        # js does not start HTTP servers, so a change of jail does not restart them.
        under = jail_key(self.tool_context) if server.config.transport == "stdio" else ()
        if server.client is not None and server.started_under != under:
            stopped, server.client = server.client, None
            server.listed = []
            self._name_tools()
            await stopped.close()
        self._require_open()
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
            self._event(_NOTIFICATION_EVENTS[method], server.redact(params), server=server.config.name)

    def _event(self, kind: str, sent: Mapping[str, Any] = MappingProxyType({}), **own: Any) -> None:
        """Raise ``kind`` with js's ``own`` fields and those a server ``sent``.
        Fields are keywords to both receivers: a sent one of an own one's name
        is left out, one of a parameter's name goes as notification_NAME."""
        sent = {name: value for name, value in sent.items() if name not in own}
        for receive, taken in ((getattr(self.telemetry, "event", None), ("kind", "self")),
                               (self.event_sink, ("event", "self", "sink_extra"))):
            if receive is not None:
                clash = [name for name in sent if name in taken]
                fields = {name: value for name, value in sent.items() if name not in clash}
                fields |= {f"notification_{name}": sent[name] for name in clash}
                if len(fields) < len(sent):
                    fields["notification_fields"] = {**sent, **own}
                receive(kind, **fields, **own)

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
        """Name each listed tool server__tool. Tools that come to the same one
        each get a name of their own instead, and the catalog a line that says so."""
        claims: dict[str, list[tuple[str, RemoteTool]]] = {}
        for server in self.servers.values():
            for component, tool in server.listed:
                claims.setdefault(_public_name(server.config.normalized_name, component), []).append((component, tool))
        self.remote_tools, self._collisions = {}, []
        for public, same in claims.items():
            if self._public_name_reserved(public):
                continue
            if len(same) == 1:
                self.remote_tools[public] = same[0][1]
                continue
            servers = [tool[0] for _component, tool in same]
            across = len(set(servers)) > 1
            exposed: list[tuple[str, str]] = []
            for component, (name, remote, raw) in same:
                normalized, scope = self.servers[name].config.normalized_name, name if across else ""
                aliases = (_public_name(normalized, f"{component}_{_digest(f'{scope}\0{remote}\0{occurrence}')}")
                           for occurrence in itertools.count())
                alias = next(alias for alias in aliases if alias not in claims and alias not in self.remote_tools)
                if not self._public_name_reserved(alias):
                    self.remote_tools[alias] = (name, remote, raw)
                    exposed.append((f'{name}/{raw["name"]}' if across else raw["name"], alias))
            if across:
                self._report_collision(public, servers=servers)
                said = (f'use disambiguated IDs {", ".join(f"{name} as mcp:{alias}" for name, alias in exposed)}.'
                        if exposed else 'a native tool holds every disambiguated name, so none is loadable.')
                said, source = f'MCP tools from multiple servers collide as {public}; {said}', "mcp"
                tag = f"cross:{_digest("\0".join((public, *(f"{tool[0]}/{tool[1]}" for _component, tool in same))))}"
            else:
                source, config = servers[0], self.servers[servers[0]].config
                self._report_collision(public, server=source, remote_names=[tool[2]["name"] for _component, tool in same])
                said = (f'MCP tool names {", ".join(name for name, _alias in exposed)} normalize to the same public '
                        f'name; exposed with disambiguated names: {", ".join(alias for _name, alias in exposed)}')[:240]
                tag = f"{config.normalized_name}:{_digest(f'{source}\0{public}')}"
            self._collisions.append(CatalogEntry(f"mcp:collision:{tag}", public, said, "mcp", source, loadable=False))

    def server_instructions(self, names: Iterable[str] = (), server: str = "") -> dict[str, str]:
        servers = {self.remote_tools[name][0] for name in names if name in self.remote_tools} | {server}
        return {name: self.servers[name].redact(client.instructions) for name, client in sorted(self.clients.items())
                if name in servers and client.instructions.strip()}

    def load(self, item_id: str, reach: Any = None) -> list[str] | None:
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
            return server.redact(await request(await self._client(server)))
        except Exception as exc:
            exc.args = (server.redact(str(exc).strip()) or type(exc).__name__,)
            raise exc from None

    def _remote_tool(self, name: str, reach: Any) -> Tool:
        raw = self.remote_tools[name][2]
        schema = raw.get("inputSchema")
        if not isinstance(schema, dict):
            schema = {}
        properties, required = schema.get("properties", {}), schema.get("required")
        usable = schema.get("type") == "object" and isinstance(properties, dict)

        async def call(**kwargs: Any) -> ToolResult:
            if not self._available(name, reach):
                return ToolResult.text(f'ERROR: MCP tool {name!r} is no longer available', is_error=True)
            server, remote, _raw = self.remote_tools[name]
            try:
                return mcp_tool_result(await self._ask(self.servers[server], lambda client: client.call_tool(
                    remote, kwargs, timeout=self.request_timeout)))
            except Exception as exc:  # noqa: BLE001 - the agent gets the reason, not a traceback
                return ToolResult.text(f"ERROR: MCP server {server!r} tool {remote!r} failed: {exc}", is_error=True)

        return Tool(name, str(raw.get("description") or 'MCP tool'), call,
                    properties if isinstance(properties, dict) else {},
                    tuple(required) if isinstance(required, list) else (), input_schema=schema if usable else None)

    def _control_tool(self, name: str, reach: Any) -> Tool:
        method, takes, shown = _CONTROLS[name]

        async def handler(server: str, **given: Any) -> Any:
            found = self.servers.get(server)
            self._require_open()
            if found is None or found.client is None or found not in self._reached(reach):
                raise ValueError(f'MCP server {server!r} is not initialized')
            answer = await self._ask(found, lambda client: getattr(client, method)(
                *map(given.get, takes), timeout=self.request_timeout))
            if method.endswith("subscribe_resource"):
                answer = {"server": server, **given, "subscribed": method == "subscribe_resource"}
            return (shown or compact_json)(answer)

        text = {"type": "string"}
        params = {key: text for key in ("server", *takes)}
        if "arguments" in params:
            params["arguments"] = {"type": "object", "additionalProperties": text}
        return Tool(name, dict(self.control_tools())[name], handler, params,
                    tuple(key for key in params if key != "arguments"))

    async def close(self) -> None:
        self._closed = True
        clients = self.clients
        for server in self.servers.values():
            server.client, server.error = None, ""
        self.remote_tools = {}
        await asyncio.gather(*(client.close() for client in clients.values()), return_exceptions=True)
