"""MCP configuration, read without importing an MCP client. An `MCP_SERVERS`
entry is plain JSON: `parse_servers` reads it, not jsrc text."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any
from urllib.parse import urlsplit

from . import messages as msgs

_NAME_PART_RE = re.compile(r"[^a-z0-9_-]+")

CONTROL_TOOLS = (
    "mcp_resource_list",
    "mcp_resource_templates",
    "mcp_resource_read",
    "mcp_resource_subscribe",
    "mcp_resource_unsubscribe",
    "mcp_prompt_list",
    "mcp_prompt_get",
)

# A default, which an agent's tool list can override; an off server is never started.
LOAD_MODES = ("eager", "lazy", "off")
DEFAULT_LOAD = "lazy"


class MCPConfigError(ValueError): ...


def _need(good: bool, message: str, **fields: Any) -> None:
    if not good:
        raise MCPConfigError(message.format(**fields))


@dataclass(frozen=True)
class MCPServer:
    name: str
    normalized_name: str
    transport: str
    command: str | None = None
    args: tuple[str, ...] = ()
    env: Mapping[str, str] = MappingProxyType({})
    url: str | None = None
    headers: Mapping[str, str] = MappingProxyType({})
    load: str = DEFAULT_LOAD


@dataclass(frozen=True)
class MCPConfiguration:
    """The servers that are on. Which of them an agent gets is set by
    `js.toolkit.policy.McpReach`."""

    servers: tuple[MCPServer, ...]
    request_timeout_s: float | None = None  # None: MCP_TIMEOUT's stock value


def normalize_server_name(name: str) -> str:
    return _NAME_PART_RE.sub("_", name.strip().lower()).strip("_")


def _string_map(value: Any, field: str) -> Mapping[str, str]:
    _need(isinstance(value, dict) and all(isinstance(text, str) for pair in value.items() for text in pair),
          msgs.MCP_CONFIG_MUST_BE_AN_OBJECT_OF_STRING_VALUES, field=field)
    return MappingProxyType(dict(value))


def parse_servers(value: Any) -> tuple[MCPServer, ...]:
    """Validate server definitions, each with its `load`, off ones included."""
    _need(isinstance(value, Mapping), msgs.MCP_CONFIG_MCP_SERVERS_MUST_BE_A_JSON_OBJECT)
    servers: dict[str, MCPServer] = {}
    for name, entry in value.items():
        _need(isinstance(name, str) and bool(name.strip()), msgs.MCP_CONFIG_MCP_SERVER_NAMES_MUST_BE_NON_EMPTY)
        normalized = normalize_server_name(name)
        _need(bool(normalized), msgs.MCP_CONFIG_MCP_SERVER_NAME_HAS_NO_USABLE_CHARACTERS, name=name)
        if normalized in servers:
            _need(False, msgs.MCP_CONFIG_MCP_SERVER_NAMES_AND_NORMALIZE_TO_THE,
                  previous=servers[normalized].name, name=name)
        _need(isinstance(entry, dict), msgs.MCP_CONFIG_MCP_SERVER_MUST_BE_AN_OBJECT, name=name)
        _need("enabled" not in entry, msgs.MCP_CONFIG_MCP_SERVER_ENABLED_IS_LOAD, name=name)
        unknown = min(set(entry) - {"load", "command", "args", "env", "url", "headers"}, default=None)
        _need(unknown is None, msgs.MCP_CONFIG_MCP_SERVER_HAS_UNKNOWN_FIELD, name=name, value=unknown)
        load = entry.get("load", DEFAULT_LOAD)
        _need(load in LOAD_MODES, msgs.MCP_CONFIG_MCP_SERVER_LOAD_MUST_BE, name=name)
        servers[normalized] = MCPServer(name, normalized, load=load, **_transport(name, entry))
    return tuple(servers.values())


def _transport(name: str, entry: dict[str, Any]) -> dict[str, Any]:
    command, url = entry.get("command"), entry.get("url")
    _need(("command" in entry) != ("url" in entry), msgs.MCP_CONFIG_MCP_SERVER_REQUIRES_EXACTLY_ONE_OF_COMMAND, name=name)
    if "command" in entry:
        _need(bool(command) and isinstance(command, str), msgs.MCP_CONFIG_MCP_SERVER_COMMAND_MUST_BE_A_NON, name=name)
        _need("headers" not in entry, msgs.MCP_CONFIG_MCP_SERVER_HEADERS_IS_ONLY_VALID_WITH, name=name)
        args = entry.get("args", [])
        _need(isinstance(args, list) and all(isinstance(arg, str) and arg for arg in args),
              msgs.MCP_CONFIG_MUST_BE_A_LIST_OF_NON_EMPTY, field=f"mcp server {name!r}.args")
        return {"transport": "stdio", "command": command, "args": tuple(args),
                "env": _string_map(entry.get("env", {}), f"mcp server {name!r}.env")}
    _need(bool(url) and isinstance(url, str), msgs.MCP_CONFIG_MCP_SERVER_URL_MUST_BE_A_NON, name=name)
    try:
        parsed = urlsplit(url)
    except ValueError as exc:
        raise MCPConfigError(msgs.MCP_CONFIG_MCP_SERVER_URL_IS_INVALID.format(name=name)) from exc
    _need(parsed.scheme in ("http", "https") and bool(parsed.netloc), msgs.MCP_CONFIG_MCP_SERVER_URL_MUST_USE_HTTP_OR, name=name)
    _need(parsed.username is None and parsed.password is None,
          msgs.MCP_CONFIG_MCP_SERVER_URL_MUST_NOT_CONTAIN_USERINFO, name=name)
    _need("args" not in entry and "env" not in entry, msgs.MCP_CONFIG_MCP_SERVER_STDIO_FIELDS_REQUIRE_COMMAND, name=name)
    return {"transport": "streamable-http", "url": url,
            "headers": _string_map(entry.get("headers", {}), f"mcp server {name!r}.headers")}


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        _need(key not in result, msgs.MCP_CONFIG_DUPLICATE_OBJECT_KEY, key=key)
        result[key] = value
    return result


def parse_servers_json(raw: str) -> dict[str, Any]:
    try:
        value = json.loads(raw, object_pairs_hook=_unique_keys)
    except json.JSONDecodeError as exc:
        raise MCPConfigError(msgs.MCP_CONFIG_MCP_SERVERS_MUST_BE_A_JSON_OBJECT) from exc
    parse_servers(value)
    return value


def resolve(settings: Mapping[str, Any]) -> MCPConfiguration:
    """The servers that are on, from settings that loaded: MCP_TIMEOUT is checked there."""
    servers = parse_servers(settings.get("MCP_SERVERS") or {})
    return MCPConfiguration(tuple(server for server in servers if server.load != "off"), settings.get("MCP_TIMEOUT"))
