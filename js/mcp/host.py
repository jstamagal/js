"""MCP host integration for one js turn/session: a lazy server connects at
its first discovery, an eager one as the run starts (`connect_eager`)."""

from __future__ import annotations

import asyncio
import base64
import functools
import hashlib
import inspect
import os
import re
import shutil
import urllib.parse
import uuid
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any

from .. import jail, paranoid, settings as _settings, snippets
from ..mcp_config import CONTROL_TOOLS, MCPConfiguration, MCPServer
from ..toolkit import descriptions
from ..toolkit.core import CatalogEntry, Tool, ToolResult, compact_json
from ..toolkit.discovery import ranked_entries, schema_search_text, search_tokens
from .client import MCPClient, MCPClientError
from .redaction import redact_value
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


def transport_factory(server: MCPServer, *, timeout: float = 10.0, context: Callable[[], Any] | None = None):
    """Build a fresh transport factory without leaking configured secrets.
    ``context`` gives the ToolContext a stdio server starts for (`jailed_launch`)."""
    if server.transport == "stdio":
        return lambda: StdioTransport(
            server.command or "", server.args, env=server.env, name=server.name,
            launch=jailed_launch(context() if context is not None else None),
        )
    return lambda: StreamableHTTPTransport(
        server.url or "", headers=server.headers, name=server.name, timeout=timeout
    )


_CREDENTIAL_NAME_PARTS = ("token", "key", "secret", "pass", "pwd", "auth", "credential", "cookie", "signature")


def _credential_name(name: str) -> bool:
    """True when an env var, query field or flag name says it holds a credential.

    Only these values are scrubbed. Ordinary settings such as DISPLAY=:77,
    XDG_SESSION_TYPE=x11 or a project path must pass through untouched, or
    every tool result that mentions them is mangled.
    """
    folded = urllib.parse.unquote_plus(name).casefold()
    return any(part in folded for part in _CREDENTIAL_NAME_PARTS)


def _query_secret_values(url: str) -> set[str]:
    """Return wire and recursively decoded values of credential query fields."""
    values: set[str] = set()
    query = urllib.parse.urlsplit(url).query
    for field in query.split("&"):
        key, separator, raw = field.partition("=")
        if not separator or not raw or not _credential_name(key):
            continue
        pending = [raw]
        while pending:
            value = pending.pop()
            if not value or value in values:
                continue
            values.add(value)
            pending.extend((urllib.parse.unquote(value), urllib.parse.unquote_plus(value)))
    return values


def _secret_values(server: MCPServer) -> tuple[str, ...]:
    values = [value for value in server.headers.values() if value]
    values.extend(
        value for name, value in server.env.items() if value and _credential_name(name)
    )
    if server.url:
        # Query credentials may be echoed in their configured wire form, decoded
        # by a server framework, or re-encoded by server-controlled output.
        values.extend(_query_secret_values(server.url))
    # stdio arguments carry tokens behind credential flags (--token abc or
    # --api-key=abc). Other args are paths, package names and subcommands.
    credential_flag = False
    for arg in server.args:
        if arg.startswith("-"):
            flag, separator, inline = arg.partition("=")
            if separator:
                if inline and _credential_name(flag):
                    values.append(inline)
                credential_flag = False
            else:
                credential_flag = _credential_name(flag)
            continue
        if credential_flag and arg:
            values.append(arg)
        credential_flag = False
    secrets = set(values)
    authorization_schemes = {
        "apikey", "basic", "bearer", "digest", "hoba", "mutual", "negotiate", "scram", "vapid",
    }
    for value in (*server.env.values(), *server.headers.values()):
        if not value:
            continue
        scheme, separator, credential = value.strip().partition(" ")
        if separator and credential and scheme.casefold() in authorization_schemes:
            # Servers commonly echo only the credential. Redact it even when it
            # is short, but never treat the ordinary auth scheme word as secret.
            secrets.add(credential)
    # Longest first so full values redact before their own fragments.
    return tuple(sorted(secrets, key=len, reverse=True))


_ESCAPE = re.compile(r"%[0-9a-fA-F]{2}")


def _decode_percent_layer(value: str, spans: list[tuple[int, int]], *, plus: bool) -> tuple[str, list[tuple[int, int]]]:
    """Decode one URL-escape layer while retaining each character's source span."""
    output: list[str] = []
    mapped: list[tuple[int, int]] = []
    index = 0
    while index < len(value):
        if value[index] == "%" and index + 2 < len(value) and all(
            char in "0123456789abcdefABCDEF" for char in value[index + 1:index + 3]
        ):
            start = index
            encoded = bytearray()
            while index + 2 < len(value) and value[index] == "%" and all(
                char in "0123456789abcdefABCDEF" for char in value[index + 1:index + 3]
            ):
                # int(..., 16) deliberately case-folds wire escape hex.
                encoded.append(int(value[index + 1:index + 3], 16))
                index += 3
            decoded = encoded.decode("utf-8", errors="replace")
            source = (spans[start][0], spans[index - 1][1])
            output.extend(decoded)
            mapped.extend(source for _ in decoded)
            continue
        output.append(" " if plus and value[index] == "+" else value[index])
        mapped.append(spans[index])
        index += 1
    return "".join(output), mapped


def _normalized_candidates(value: str) -> tuple[tuple[str, list[tuple[int, int]]], ...]:
    """Return percent-decoded candidates mapped back to spans in ``value``."""
    initial = (value, [(index, index + 1) for index in range(len(value))])
    pending = [initial]
    candidates: dict[str, list[tuple[int, int]]] = {}
    while pending:
        candidate, spans = pending.pop()
        if candidate in candidates:
            continue
        candidates[candidate] = spans
        for plus in (False, True):
            decoded = _decode_percent_layer(candidate, spans, plus=plus)
            if decoded[0] not in candidates:
                pending.append(decoded)
    return tuple(candidates.items())


@functools.lru_cache(maxsize=64)
def _secret_forms(secrets: tuple[str, ...]) -> frozenset[str]:
    """Every percent-decoded form of each secret, itself included."""
    return frozenset(form for secret in secrets for form, _spans in _normalized_candidates(secret) if form)


def _redact_text(value: str, secrets: tuple[str, ...]) -> str:
    if not secrets:
        return value
    candidates: Iterable[tuple[str, list[tuple[int, int]] | None]]
    if _ESCAPE.search(value) is None:
        # With no %XX in it, all that decodes is "+" for a space, one
        # character for one: every match is at its own place in ``value``.
        candidates = ((form, None) for form in {value, value.replace("+", " ")})
    else:
        candidates = _normalized_candidates(value)
    redactions: list[tuple[int, int]] = []
    for candidate, spans in candidates:
        for secret in _secret_forms(secrets):
            start = 0
            while (match := candidate.find(secret, start)) >= 0:
                start = match + len(secret)
                if spans is None:
                    redactions.append((match, start))
                else:
                    covered = spans[match:start]
                    redactions.append((min(span[0] for span in covered), max(span[1] for span in covered)))
    merged: list[tuple[int, int]] = []
    for start, end in sorted(set(redactions)):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    for start, end in reversed(merged):
        value = value[:start] + "[REDACTED]" + value[end:]
    return value


MAX_PUBLIC_TOOL_NAME = 64
# How the line for a server that is off under `js -C` starts.
_OFF = "off in this jailed run"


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
    digest = hashlib.sha256(public.encode("utf-8")).hexdigest()[:6]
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
    digest = hashlib.sha256(
        f"{scope}\0{remote}\0{occurrence}".encode()
    ).hexdigest()[:6]
    return _bounded_public_name(server, f"{component}_{digest}")


def _redact_value(value: Any, secrets: tuple[str, ...]) -> Any:
    """Recursively scrub configured credentials from server-controlled data."""
    return redact_value(value, lambda text: _redact_text(text, secrets))


def _valid_media_data(data: Any) -> bool:
    """Strict base64 only: anything else would break the provider request."""
    try:
        base64.b64decode(str(data), validate=True)
    except (ValueError, TypeError):
        return False
    return True


def _safe_content_block(raw: Any, secrets: tuple[str, ...]) -> dict[str, Any]:
    """Redact text and replace undecodable media before it can reach model conversion."""
    item = _redact_value(dict(raw), secrets)
    kind = item.get("type")
    if kind in {"image", "audio"} and not _valid_media_data(item.get("data", "")):
        return {"type": "text", "text": f'[{kind} content suppressed]'}
    if kind == "resource":
        resource = item.get("resource")
        if (
            isinstance(resource, dict)
            and "blob" in resource
            and not _valid_media_data(resource["blob"])
        ):
            return {"type": "text", "text": '[embedded resource content suppressed]'}
    return item


def mcp_tool_result(result: Any, secrets: tuple[str, ...] = ()) -> ToolResult:
    blocks = [_safe_content_block(item, secrets) for item in result.content]
    if result.structured_content is not None:
        blocks.append({"type": "structured", "value": _redact_value(result.structured_content, secrets)})
    return ToolResult(blocks=blocks, is_error=result.is_error)


def resource_result(result: Any, secrets: tuple[str, ...] = ()) -> ToolResult:
    blocks: list[dict[str, Any]] = []
    for content in result.contents:
        item = _redact_value(dict(content), secrets)
        if "text" in item:
            blocks.append({"type": "text", "text": '[{item_get_uri}]\n{item_text}'.format(item_get_uri=item.get('uri', ''), item_text=item['text'])})
        elif "blob" in item:
            if not _valid_media_data(item["blob"]):
                blocks.append({"type": "text", "text": '[resource content suppressed]'})
                continue
            blocks.append({
                "type": "resource",
                "resource": {
                    "uri": item.get("uri", ""),
                    "mimeType": item.get("mimeType", "application/octet-stream"),
                    "blob": item["blob"],
                },
            })
    return ToolResult(blocks=blocks)


def prompt_result(result: Any, secrets: tuple[str, ...] = ()) -> ToolResult:
    """Preserve prompt media while rendering roles in a deterministic text form."""
    blocks: list[dict[str, Any]] = []
    description = _redact_value(result.description, secrets)
    if description:
        blocks.append({"type": "text", "text": f'[description]\n{description}'})
    for raw_message in result.messages:
        message = _redact_value(raw_message, secrets)
        role = str(message.get("role", "user"))
        content = message.get("content")
        if not isinstance(content, dict):
            blocks.append({"type": "text", "text": f'[{role}]\n{compact_json(content)}'})
            continue
        item = _safe_content_block(content, secrets)
        if item.get("type") == "text":
            blocks.append({"type": "text", "text": '[{role}]\n{item_get_text}'.format(role=role, item_get_text=item.get('text', ''))})
        else:
            blocks.append({"type": "text", "text": f'[{role}]'})
            blocks.append(item)
    return ToolResult(blocks=blocks)



class MCPHost:
    """Own clients and lazy remote metadata for one js session."""

    def control_tools(self) -> tuple[tuple[str, str], ...]:
        """Each MCP control's name and description, read once per host and
        again only after the descriptions are reloaded (`/tools edit`)."""
        current = descriptions.generation()
        if self._controls is None or self._controls[0] != current:
            self._controls = (current, tuple((name, descriptions.load_description(name)) for name in CONTROL_TOOLS))
        return self._controls[1]

    def __init__(
        self,
        config: MCPConfiguration,
        *,
        client_factory: Callable[..., MCPClient] = MCPClient,
        telemetry: Any = None,
        event_sink: Callable[..., Any] | None = None,
        request_timeout: float | None = None,
    ) -> None:
        if request_timeout is None:
            request_timeout = getattr(config, "request_timeout_s", None)
        if request_timeout is None:
            request_timeout = _settings.default_value("MCP_TIMEOUT")
        if request_timeout <= 0:
            raise ValueError("MCP request timeout must be positive")
        self.config = config
        self._client_factory = client_factory
        self.telemetry = telemetry
        self.event_sink = event_sink
        self.channel_sink: Callable[[str, dict[str, Any]], Any] | None = None
        # The ToolContext of the turn the host works for, whose jail settings
        # its stdio servers start under (`jailed_launch`); the turn sets it.
        self.tool_context: Any = None
        self.request_timeout = float(request_timeout)
        self.clients: dict[str, MCPClient] = {}
        # What each connected server was started under (`jail_key`).
        self._started_under: dict[str, tuple] = {}
        self._normalized = {server.name: server.normalized_name for server in getattr(config, "servers", ())}
        self.remote_tools: dict[str, tuple[str, str, dict[str, Any]]] = {}
        self._server_tools: dict[str, dict[str, tuple[str, str, dict[str, Any]]]] = {}
        # Each server's last error, redacted.
        self._server_errors: dict[str, str] = {}
        self._server_collisions: dict[str, tuple[CatalogEntry, ...]] = {}
        self._cross_server_collisions: tuple[CatalogEntry, ...] = ()
        self._dirty: dict[str, set[str]] = {}
        self._reserved_public_names: set[str] = set()
        self._reported_public_collisions: set[str] = set()
        # One `connect_eager` at a time: the REPL's at its start and a turn's.
        self._eager_lock = asyncio.Lock()
        # The eager servers `connect_eager` has said are down.
        self._eager_reported: set[str] = set()
        self._closed = False
        # `control_tools`: the descriptions' generation it was read at, and it.
        self._controls: tuple[int, tuple[tuple[str, str], ...]] | None = None

    def _secrets(self, server: MCPServer) -> tuple[str, ...]:
        """A server's configured credentials, which results, errors and
        events carry as [REDACTED]."""
        return _secret_values(server)

    def reserve_public_names(self, names: set[str]) -> None:
        """Withhold MCP names already claimed by the turn's native surface."""
        self._reserved_public_names.update(str(name).casefold() for name in names)
        for public in tuple(self.remote_tools):
            if self._public_name_reserved(public):
                self.remote_tools.pop(public, None)

    def _public_name_reserved(self, public: str) -> bool:
        if public.casefold() not in self._reserved_public_names:
            return False
        if public not in self._reported_public_collisions:
            self._reported_public_collisions.add(public)
            self._event("mcp_catalog_collision", tool=public)
        return True

    def _admitted(self, name: str, reach: Any) -> bool:
        """Whether ``reach``, the agent's tool list as it stands for MCP
        (`policy.McpReach`; None is no list), makes tool ``name`` loadable."""
        if reach is None:
            return True
        remote = self.remote_tools.get(name)
        return reach.admits(name, self._normalized.get(remote[0], "") if remote is not None else "")

    def _reached(self, server: MCPServer, reach: Any) -> bool:
        """Whether ``reach`` lets the agent have anything of ``server``."""
        return reach is None or reach.reaches(server.normalized_name)

    def _eager_server(self, server: MCPServer, reach: Any) -> bool:
        """Whether ``reach`` can make a tool of ``server`` eager."""
        return server.load == "eager" if reach is None else reach.eager_server(server.normalized_name, server.load)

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
            eager = [server for server in self.config.servers if self._eager_server(server, reach)]
            for server in eager:
                if server.name in self._server_errors:
                    continue
                try:
                    await self._ensure_server(server)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self._record_server_error(server, exc, starting=True)
            if self._dirty:
                await self.refresh()
            if not say:
                return ()
            down = tuple((server.name, self._server_errors[server.name]) for server in eager
                         if server.name in self._server_errors and server.name not in self._eager_reported)
            self._eager_reported.update(name for name, _error in down)
            return down

    def server_loads(self, reach: Any = None) -> tuple[tuple[str, str, str], ...]:
        """Each server ``reach`` lets the agent have: its name, `eager` when
        a tool of it can be eager for the agent, else `lazy`, and its last
        error ("" when none)."""
        if self._closed:
            return ()
        eager = self.eager_names(reach)
        known: dict[str, set[str]] = {}
        for public, (server_name, _remote, _raw) in self.remote_tools.items():
            known.setdefault(server_name, set()).add(public)

        def load(server: MCPServer) -> str:
            # Once its tools are known, a server is eager when one of them is.
            tools = known.get(server.name)
            is_eager = bool(tools & eager) if tools else self._eager_server(server, reach)
            return "eager" if is_eager else "lazy"

        return tuple((server.name, load(server), self._server_errors.get(server.name, ""))
                     for server in self.config.servers if self._reached(server, reach))

    def eager_names(self, reach: Any = None) -> frozenset[str]:
        """The tools the host knows that ``reach`` makes eager: on the
        agent's surface without a load (`policy.McpReach.mode`)."""
        if self._closed:
            return frozenset()
        servers = {server.name: server for server in self.config.servers}
        names = set()
        for public, (server_name, _remote, _raw) in self.remote_tools.items():
            server = servers.get(server_name)
            if server is None or self._public_name_reserved(public):
                continue
            mode = server.load if reach is None else reach.mode(public, server.normalized_name, server.load)
            if mode == "eager":
                names.add(public)
        return frozenset(names)

    def initial_catalog(self, reach: Any = None) -> tuple[CatalogEntry, ...]:
        """Only generic controls are visible before an MCP-scoped discovery."""
        if self._closed:
            return ()
        return tuple(
            CatalogEntry(f"mcp:{name}", name, description, "mcp", "mcp")
            for name, description in self.control_tools()
            if not self._public_name_reserved(name) and self._admitted(name, reach)
        )

    def is_server_source(self, source: str, reach: Any = None) -> bool:
        """Return whether source exactly names one configured MCP server."""
        scope = str(source).strip().casefold()
        return any(
            scope in {server.name.casefold(), server.normalized_name.casefold()}
            for server in self.config.servers if self._reached(server, reach)
        )

    async def discover(self, query: str = "", source: str = "", *, rank: bool = True,
                       aliases: Mapping[str, str] | None = None, reach: Any = None) -> tuple[CatalogEntry, ...]:
        """Connect the servers the query is about and list what they offer.
        With ``reach`` (`policy.McpReach`, the agent's tool list as it stands
        for MCP) only the servers it reaches are connected and only what it
        admits is listed."""
        self._require_open()
        terms = search_tokens(query) - {"mcp"}
        servers = [
            server for server in self.config.servers if self._reached(server, reach)
        ]
        source_scope = str(source).strip().casefold()
        if source_scope and source_scope != "mcp":
            servers = [
                server for server in servers
                if source_scope in {server.name.casefold(), server.normalized_name.casefold()}
            ]
        elif terms:
            metadata_matches = {
                server.name for server in servers
                if terms & search_tokens(f"{server.name} {server.normalized_name} {server.transport}")
            }
            if metadata_matches:
                alias_targets = tuple(
                    canonical for canonical, public in (aliases or {}).items()
                    if terms & search_tokens(public)
                )
                servers = [
                    server for server in servers
                    if server.name in metadata_matches or any(target.startswith((
                        f"{server.normalized_name}__",
                        f"{server.normalized_name[:MAX_PUBLIC_TOOL_NAME // 3]}__",
                    )) for target in alias_targets)
                ]
        for server in servers:
            try:
                await self._ensure_server(server)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._record_server_error(server, exc, starting=True)
        await self.refresh()
        entries = list(self.initial_catalog(reach))
        for server_name, message in self._server_errors.items():
            server = next(
                (item for item in self.config.servers if item.name == server_name),
                None,
            )
            if server is None:
                continue
            entries.append(CatalogEntry(
                f"mcp:server-error:{server.normalized_name}",
                server.name,
                (message if message.startswith(_OFF) else f'MCP server error: {message}')[:240],
                "mcp",
                server.name,
                loadable=False,
            ))
        for collision_entries in self._server_collisions.values():
            entries.extend(collision_entries)
        entries.extend(entry for entry in self._cross_server_collisions
                       if reach is None or reach.admits(entry.name))
        for server_name, client in self.clients.items():
            if not getattr(client, "initialized", False):
                continue
            capabilities = getattr(client, "server_capabilities", None)
            advertised = (
                sorted(name for name in ("tools", "resources", "prompts") if capabilities.supports(name))
                if capabilities is not None
                else []
            )
            detail = ", ".join(advertised) or "connected"
            entries.append(CatalogEntry(
                f"mcp:server:{normalize_tool_name(server_name)}",
                server_name,
                snippets.render("mcp-server-connected", DETAIL=detail),
                "mcp",
                server_name,
                loadable=False,
            ))
        for public, (server_name, _remote, raw) in self.remote_tools.items():
            if not self._admitted(public, reach):
                continue
            description = str(raw.get("description") or raw.get("title") or 'MCP tool')[:240]
            entries.append(CatalogEntry(
                f"mcp:{public}", public, description, "mcp", server_name,
                search_text=f"{raw.get('description') or ''} {schema_search_text(raw.get('inputSchema'))}",
            ))
        result = []
        unreached = {server.name for server in self.config.servers if not self._reached(server, reach)}
        for entry in sorted(entries, key=lambda item: item.id):
            if entry.source in unreached:
                continue
            if source_scope and entry.source.casefold() != source_scope:
                server = next(
                    (item for item in self.config.servers if item.name == entry.source),
                    None,
                )
                if server is None or server.normalized_name.casefold() != source_scope:
                    continue
            result.append(entry)
        return tuple(ranked_entries(result, " ".join(sorted(terms))) if rank else result)

    def _record_server_error(self, server: MCPServer, exc: Exception, *, starting: bool = False) -> None:
        """Keep ``exc`` as ``server``'s last error. A stdio server that did
        not start (``starting``) in a jailed run is off in that run, said in
        one line."""
        if self._closed:
            return
        raw = str(exc).strip() or type(exc).__name__
        active = jail.active()
        if starting and active is not None and server.transport == "stdio":
            why = " ".join(next((line for line in reversed(raw.splitlines()) if line.strip()), raw).split())
            raw = (f"{_OFF} (js -C {active.root}): it does not start inside the jail, where JAIL_BIND "
                   f"adds the paths it needs. It said: {why}")
        message = _redact_text(raw, self._secrets(server))
        self._server_errors[server.name] = message
        self._event("mcp_server_error", server=server.name, error=message)

    def _forget_server_error(self, name: str) -> None:
        self._server_errors.pop(name, None)

    def _require_open(self) -> None:
        """A closed host stays closed: nothing connects, refreshes or calls again."""
        if self._closed:
            raise MCPClientError("MCP host is closed")

    async def _ensure_server(self, server: MCPServer) -> MCPClient:
        self._require_open()
        # A stdio server is a process js starts, inside the jail under
        # `js -C`. An HTTP server runs where its operator put it; the jail
        # shares the network, and reaches it as it reaches any listener.
        under = jail_key(self.tool_context) if server.transport == "stdio" else ()
        if self._started_under.get(server.name, under) != under:
            # Started outside this jail, or under other jail settings: it
            # serves nothing more, and starts again under these.
            await self._drop_server(server.name)
        client = self.clients.get(server.name)
        if client is not None:
            if not client.initialized:
                await client.initialize(timeout=self.request_timeout)
                await self._close_if_closed(client)
                self._forget_server_error(server.name)
                self._mark_metadata_dirty(server, client)
            return client

        def changed(feature: str, name: str = server.name) -> None:
            if not self._closed:
                self._dirty.setdefault(name, set()).add(feature)

        def secrets() -> tuple[str, ...]:
            return self._secrets(server)

        def resource_updated(params: dict[str, Any], name: str = server.name) -> None:
            self._event("mcp_resource_updated", **{**_redact_value(params, secrets()), "server": name})

        def log(params: dict[str, Any], name: str = server.name) -> None:
            self._event("mcp_log", **{**_redact_value(params, secrets()), "server": name})

        def progress(params: dict[str, Any], name: str = server.name) -> None:
            self._event("mcp_progress", **{**_redact_value(params, secrets()), "server": name})

        async def channel(params: dict[str, Any]) -> None:
            if self.channel_sink is not None:
                result = self.channel_sink(server.name, _redact_value(params, secrets()))
                if inspect.isawaitable(result):
                    await result

        client = self._client_factory(
            transport_factory(server, timeout=self.request_timeout, context=lambda: self.tool_context),
            on_tools_changed=lambda _params: changed("tools"),
            on_resources_changed=lambda _params: changed("resources"),
            on_prompts_changed=lambda _params: changed("prompts"),
            on_resource_updated=resource_updated,
            on_channel=channel,
            log_sink=log,
            progress_sink=progress,
            # The host's encoding-aware scrubber does the client's redaction,
            # so a server echoing a%3Ab for a:b in a JSON-RPC error cannot
            # carry the credential out through an exception message.
            redactor=(lambda text: _redact_text(text, secrets())),
        )
        self.clients[server.name] = client
        self._started_under[server.name] = under
        await client.initialize(timeout=self.request_timeout)
        await self._close_if_closed(client)
        self._forget_server_error(server.name)
        self._mark_metadata_dirty(server, client)
        return client

    async def _drop_server(self, name: str) -> None:
        """Close ``name``'s client and forget its tools."""
        client = self.clients.pop(name, None)
        self._started_under.pop(name, None)
        self._dirty.pop(name, None)
        if self._server_tools.pop(name, None) is not None:
            self._server_collisions.pop(name, None)
            self._regroup_tools()
        if client is not None:
            await client.close()

    async def _close_if_closed(self, client: MCPClient) -> None:
        """Close ``client`` and raise when the host closed while it connected."""
        if self._closed:
            await client.close()
            self._require_open()

    def _mark_metadata_dirty(self, server: MCPServer, client: MCPClient) -> None:
        capabilities = getattr(client, "server_capabilities", None)
        features = {
            name for name in ("tools", "resources", "prompts")
            if capabilities is None or capabilities.supports(name)
        }
        self._dirty.setdefault(server.name, set()).update(features)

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
            result = self.event_sink(kind, **renamed(("event", "self")))
            if inspect.isawaitable(result):
                asyncio.create_task(result)

    async def refresh(self) -> None:
        self._require_open()
        dirty, self._dirty = self._dirty, {}
        pending = sorted(dirty)
        for index, server_name in enumerate(pending):
            client = self.clients.get(server_name)
            if client is None or "tools" not in dirty[server_name]:
                continue
            capabilities = getattr(client, "server_capabilities", None)
            if capabilities is not None and not capabilities.supports("tools"):
                continue
            server = next(s for s in self.config.servers if s.name == server_name)
            try:
                tools = await client.list_tools(timeout=self.request_timeout)
            except asyncio.CancelledError:
                for name in pending[index:]:
                    self._dirty.setdefault(name, set()).update(dirty[name])
                raise
            except Exception as exc:
                self._require_open()
                self._record_server_error(server, exc)
                self._dirty.setdefault(server_name, set()).add("tools")
                continue
            self._require_open()
            self._index_server_tools(server, tools)
            self._forget_server_error(server_name)
        self._regroup_tools()

    def _index_server_tools(self, server: MCPServer, tools: list[dict[str, Any]]) -> None:
        """Index one server's listed tools, redacted."""
        server_name = server.name
        replacement: dict[str, tuple[str, str, dict[str, Any]]] = {}
        grouped_tools: dict[
            str, list[tuple[str, dict[str, Any], str]]
        ] = {}
        secrets = self._secrets(server)
        for raw in tools:
            remote = raw.get("name")
            if not isinstance(remote, str):
                continue
            safe_raw = _redact_value(dict(raw), secrets)
            component = normalize_tool_name(safe_raw["name"])
            public = _bounded_public_name(server.normalized_name, component)
            if not component:
                continue
            grouped_tools.setdefault(public, []).append((remote, safe_raw, component))
        collision_entries: list[CatalogEntry] = []
        for public, candidates in grouped_tools.items():
            if len(candidates) == 1:
                remote, safe_raw, _component = candidates[0]
                if not self._public_name_reserved(public):
                    replacement[public] = (server_name, remote, safe_raw)
                continue
            self._event(
                "mcp_catalog_collision",
                tool=public,
                server=server_name,
                remote_names=[safe["name"] for _remote, safe, _component in candidates],
            )
            exposed: list[tuple[str, str]] = []
            occurrences: dict[str, int] = {}
            for remote, safe_raw, component in candidates:
                occurrence = occurrences.get(remote, 0)
                occurrences[remote] = occurrence + 1
                disambiguated = _collision_public_name(
                    server.normalized_name, component, remote, occurrence
                )
                if self._public_name_reserved(disambiguated):
                    continue
                replacement[disambiguated] = (server_name, remote, safe_raw)
                exposed.append((str(safe_raw["name"]), disambiguated))
            if exposed:
                digest = hashlib.sha256(
                    f"{server.name}\0{public}".encode()
                ).hexdigest()[:6]
                names = ", ".join(name for name, _alias in exposed)
                aliases = ", ".join(alias for _name, alias in exposed)
                collision_entries.append(CatalogEntry(
                    f"mcp:collision:{server.normalized_name}:{digest}",
                    public,
                    (
                        f'MCP tool names {names} normalize to the same public name; exposed with disambiguated names: {aliases}'
                    )[:240],
                    "mcp",
                    server.name,
                    loadable=False,
                ))
        self._server_collisions[server_name] = tuple(collision_entries)
        self._server_tools[server_name] = replacement


    def _regroup_tools(self) -> None:
        """Build the public tool table from every server's index."""
        grouped: dict[str, list[tuple[str, str, dict[str, Any]]]] = {}
        for catalog in self._server_tools.values():
            for public, value in catalog.items():
                grouped.setdefault(public, []).append(value)
        self.remote_tools = {}
        claimed_public_names = set(grouped)
        cross_server_collisions: list[CatalogEntry] = []
        for public, candidates in grouped.items():
            if self._public_name_reserved(public):
                continue
            if len(candidates) == 1:
                self.remote_tools[public] = candidates[0]
            else:
                self._event(
                    "mcp_catalog_collision",
                    tool=public,
                    servers=[server for server, _remote, _raw in candidates],
                )
                exposed: list[tuple[str, str, str]] = []
                occurrences: dict[tuple[str, str], int] = {}
                for server_name, remote, raw in candidates:
                    server = next(
                        item for item in self.config.servers
                        if item.name == server_name
                    )
                    component = normalize_tool_name(str(raw.get("name") or remote))
                    occurrence_key = (server_name, remote)
                    occurrence = occurrences.get(occurrence_key, 0)
                    occurrences[occurrence_key] = occurrence + 1
                    while True:
                        alias = _collision_public_name(
                            server.normalized_name,
                            component,
                            remote,
                            occurrence,
                            scope=server.name,
                        )
                        if (
                            alias not in claimed_public_names
                            and alias not in self.remote_tools
                        ):
                            break
                        occurrence += 1
                    if self._public_name_reserved(alias):
                        continue
                    self.remote_tools[alias] = (server_name, remote, raw)
                    exposed.append((server_name, str(raw["name"]), alias))
                digest = hashlib.sha256(
                    (public + "\0" + "\0".join(
                        f'{server}/{remote}' for server, remote, _raw in candidates
                    )).encode()
                ).hexdigest()[:6]
                mappings = ", ".join(
                    f'{server}/{remote} as mcp:{alias}'
                    for server, remote, alias in exposed
                )
                said = (f'use disambiguated IDs {mappings}.' if mappings
                        else 'a native tool holds every disambiguated name, so none is loadable.')
                cross_server_collisions.append(CatalogEntry(
                    f"mcp:collision:cross:{digest}",
                    public,
                    f'MCP tools from multiple servers collide as {public}; {said}',
                    "mcp",
                    "mcp",
                    loadable=False,
                ))
        self._cross_server_collisions = tuple(cross_server_collisions)
    async def before_model_call(self) -> None:
        self._require_open()
        if self._dirty:
            await self.refresh()

    def server_instructions(self, names: Iterable[str] = (), server: str = "") -> dict[str, str]:
        """Initialize-time instructions for `server` and the servers behind tool `names`."""
        servers = {server} if server else set()
        servers.update(self.remote_tools[name][0] for name in names if name in self.remote_tools)
        found: dict[str, str] = {}
        for server_name in sorted(servers):
            client = self.clients.get(server_name)
            result = getattr(client, "initialize_result", None) if client is not None else None
            text = getattr(result, "instructions", None)
            if isinstance(text, str) and text.strip():
                found[server_name] = text
        return found

    def load(self, item_id: str, reach: Any = None) -> list[str] | None:
        """Validate one catalog id; the caller owns the turn-scoped loaded set."""
        if self._closed:
            return None
        name = item_id.removeprefix("mcp:")
        if self._public_name_reserved(name) or not self._admitted(name, reach):
            return None
        if name in CONTROL_TOOLS or name in self.remote_tools:
            return [name]
        return None

    def tools(self, loaded: set[str] | tuple[str, ...] = (), reach: Any = None) -> tuple[Tool, ...]:
        """The ``loaded`` tools the host has, as ``reach`` admits them. A
        tool made here answers to ``reach`` at every call: a control works
        only on a server it reaches."""
        if self._closed:
            return ()
        available = {
            name for name in {*CONTROL_TOOLS, *self.remote_tools}
            if not self._public_name_reserved(name) and self._admitted(name, reach)
        }
        return tuple(self._make_tool(name, reach) for name in sorted(set(loaded) & available))

    def _make_tool(self, name: str, reach: Any = None) -> Tool:
        remote = self.remote_tools.get(name)
        if remote is not None:
            server, remote_name, raw = remote
            schema = raw.get("inputSchema") if isinstance(raw.get("inputSchema"), dict) else {}
            properties = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
            required = schema.get("required") if isinstance(schema.get("required"), list) else []

            async def call(**kwargs: Any) -> ToolResult:
                current = self.remote_tools.get(name)
                if self._closed or current is None or not self._admitted(name, reach):
                    return ToolResult.text(f'ERROR: MCP tool {name!r} is no longer available', is_error=True)
                server_config = next(item for item in self.config.servers if item.name == current[0])
                try:
                    # The server as this turn's jail has it: one started under
                    # another is started again first.
                    client = await self._ensure_server(server_config)
                    result = await client.call_tool(
                        current[1], kwargs, progress_token=f"js-{uuid.uuid4().hex}",
                        timeout=self.request_timeout,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - the agent gets the reason, not a traceback
                    reason = _redact_text(str(exc).strip() or type(exc).__name__, self._secrets(server_config))
                    return ToolResult.text(
                        f"ERROR: MCP server {current[0]!r} tool {current[1]!r} failed: {reason}",
                        is_error=True,
                    )
                return mcp_tool_result(result, self._secrets(server_config))

            valid_input_schema = (
                isinstance(raw.get("inputSchema"), dict)
                and schema.get("type") == "object"
                and ("properties" not in schema or isinstance(schema["properties"], dict))
            )
            return Tool(
                name,
                str(raw.get("description") or 'MCP tool'),
                call,
                properties,
                tuple(required),
                input_schema=dict(schema) if valid_input_schema else None,
            )
        return self._control_tool(name, reach)

    def _server(self, server: str, reach: Any = None) -> MCPClient:
        """The connected client of ``server``, for a control tool. A server
        ``reach`` does not reach, or one started under another jail, is as
        one that was never connected."""
        self._require_open()
        config = next((item for item in self.config.servers if item.name == server), None)
        under = jail_key(self.tool_context) if config is None or config.transport == "stdio" else ()
        if (server not in self.clients or self._started_under.get(server, under) != under
                or (config is not None and not self._reached(config, reach))):
            raise ValueError(f'MCP server {server!r} is not initialized')
        return self.clients[server]

    def _control_tool(self, name: str, reach: Any = None) -> Tool:
        description = dict(self.control_tools())[name]

        def secrets(server: str) -> tuple[str, ...]:
            config = next(item for item in self.config.servers if item.name == server)
            return self._secrets(config)

        if name == "mcp_resource_list":
            async def handler(server: str, context=None):
                value = await self._server(server, reach).list_resources(
                    timeout=self.request_timeout
                )
                return compact_json(_redact_value(value, secrets(server)))
            params = {"server": {"type": "string"}}
            required = ("server",)
        elif name == "mcp_resource_templates":
            async def handler(server: str, context=None):
                value = await self._server(server, reach).list_resource_templates(
                    timeout=self.request_timeout
                )
                return compact_json(_redact_value(value, secrets(server)))
            params = {"server": {"type": "string"}}
            required = ("server",)
        elif name == "mcp_resource_read":
            async def handler(server: str, uri: str, context=None):
                return resource_result(
                    await self._server(server, reach).read_resource(
                        uri, timeout=self.request_timeout
                    ),
                    secrets(server),
                )
            params = {"server": {"type": "string"}, "uri": {"type": "string"}}
            required = ("server", "uri")
        elif name in {"mcp_resource_subscribe", "mcp_resource_unsubscribe"}:
            async def handler(server: str, uri: str, context=None):
                client = self._server(server, reach)
                method = client.subscribe_resource if name.endswith("subscribe") and not name.endswith("unsubscribe") else client.unsubscribe_resource
                await method(uri, timeout=self.request_timeout)
                return compact_json({"server": server, "uri": uri, "subscribed": method == client.subscribe_resource})
            params = {"server": {"type": "string"}, "uri": {"type": "string"}}
            required = ("server", "uri")
        elif name == "mcp_prompt_list":
            async def handler(server: str, context=None):
                value = await self._server(server, reach).list_prompts(
                    timeout=self.request_timeout
                )
                return compact_json(_redact_value(value, secrets(server)))
            params = {"server": {"type": "string"}}
            required = ("server",)
        else:
            async def handler(server: str, name: str, arguments: dict | None = None, context=None):
                result = await self._server(server, reach).get_prompt(
                    name, arguments or None, timeout=self.request_timeout
                )
                return prompt_result(result, secrets(server))
            params = {
                "server": {"type": "string"}, "name": {"type": "string"},
                "arguments": {"type": "object", "additionalProperties": {"type": "string"}},
            }
            required = ("server", "name")
        return Tool(name, description, handler, params, required)

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        clients, self.clients = list(self.clients.values()), {}
        self._started_under.clear()
        self.remote_tools.clear()
        self._server_tools.clear()
        self._server_errors.clear()
        self._server_collisions.clear()
        self._cross_server_collisions = ()
        self._dirty.clear()
        if clients:
            await asyncio.gather(*(client.close() for client in clients), return_exceptions=True)
