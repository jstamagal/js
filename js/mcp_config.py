"""Parse and resolve MCP configuration without importing an MCP client.

This module owns only configuration shape. Connecting to servers is a
separate runtime concern. An `MCP_SERVERS` entry is plain JSON (`parse_servers`
reads the mapping, not jsrc text), so it reads the same wherever the settings
hold it.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any
from urllib.parse import urlsplit

from . import messages as msgs

_NAME_PART_RE = re.compile(r"[^a-z0-9_-]+")

# The tools js itself offers over every connected server's resources and prompts.
CONTROL_TOOLS = (
    "mcp_resource_list",
    "mcp_resource_templates",
    "mcp_resource_read",
    "mcp_resource_subscribe",
    "mcp_resource_unsubscribe",
    "mcp_prompt_list",
    "mcp_prompt_get",
)


# A server's `load`: its tools on every agent's surface from the first turn,
# loadable through tool_discovery, or nowhere (never started).
LOAD_MODES = ("eager", "lazy", "off")
DEFAULT_LOAD = "lazy"


class MCPConfigError(ValueError):
    """An invalid MCP setting."""


@dataclass(frozen=True)
class MCPServer:
    """One immutable MCP server definition and its `load`."""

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
    """The MCP servers that are on, and MCP_TIMEOUT. Which of them an agent
    has, and how, is its tool list's say (`js.toolkit.policy.McpReach`)."""

    servers: tuple[MCPServer, ...]
    request_timeout_s: float | None = None  # MCP_TIMEOUT; None = its js/jsrc value


def normalize_server_name(name: str) -> str:
    """Normalize a configured server name for its namespaced tool prefix."""
    return _NAME_PART_RE.sub("_", name.strip().lower()).strip("_")


def _pairs_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise MCPConfigError(msgs.MCP_CONFIG_DUPLICATE_OBJECT_KEY.format(key=key))
        result[key] = value
    return result


def _json_object(raw: str, setting: str) -> dict[str, Any]:
    try:
        value = json.loads(raw, object_pairs_hook=_pairs_object)
    except MCPConfigError:
        raise
    except (json.JSONDecodeError, ValueError) as exc:
        raise MCPConfigError(msgs.MCP_CONFIG_MUST_BE_A_JSON_OBJECT.format(setting=setting)) from exc
    if not isinstance(value, dict):
        raise MCPConfigError(msgs.MCP_CONFIG_MUST_BE_A_JSON_OBJECT.format(setting=setting))
    return value


def _string_map(value: Any, field: str) -> Mapping[str, str]:
    if not isinstance(value, dict) or any(
        not isinstance(key, str) or not isinstance(item, str) for key, item in value.items()
    ):
        raise MCPConfigError(msgs.MCP_CONFIG_MUST_BE_AN_OBJECT_OF_STRING_VALUES.format(field=field))
    return MappingProxyType(dict(value))


def _string_list(value: Any, field: str) -> tuple[str, ...]:
    if not isinstance(value, list) or any(not isinstance(item, str) or not item for item in value):
        raise MCPConfigError(msgs.MCP_CONFIG_MUST_BE_A_LIST_OF_NON_EMPTY.format(field=field))
    return tuple(value)


def parse_servers(value: Mapping[str, Any]) -> tuple[MCPServer, ...]:
    """Validate server definitions, each with its `load`, off ones included."""
    if not isinstance(value, Mapping):
        raise MCPConfigError(msgs.MCP_CONFIG_MCP_SERVERS_MUST_BE_A_JSON_OBJECT.format())
    servers: list[MCPServer] = []
    normalized: dict[str, str] = {}
    for name, entry in value.items():
        if not isinstance(name, str) or not name.strip():
            raise MCPConfigError(msgs.MCP_CONFIG_MCP_SERVER_NAMES_MUST_BE_NON_EMPTY.format())
        normalized_name = normalize_server_name(name)
        if not normalized_name:
            raise MCPConfigError(msgs.MCP_CONFIG_MCP_SERVER_NAME_HAS_NO_USABLE_CHARACTERS.format(name=name))
        previous = normalized.get(normalized_name)
        if previous is not None:
            raise MCPConfigError(
                msgs.MCP_CONFIG_MCP_SERVER_NAMES_AND_NORMALIZE_TO_THE.format(previous=previous, name=name)
            )
        normalized[normalized_name] = name
        if not isinstance(entry, dict):
            raise MCPConfigError(msgs.MCP_CONFIG_MCP_SERVER_MUST_BE_AN_OBJECT.format(name=name))
        if "enabled" in entry:
            raise MCPConfigError(msgs.MCP_CONFIG_MCP_SERVER_ENABLED_IS_LOAD.format(name=name))
        unknown = set(entry) - {"load", "command", "args", "env", "url", "headers"}
        if unknown:
            raise MCPConfigError(msgs.MCP_CONFIG_MCP_SERVER_HAS_UNKNOWN_FIELD.format(name=name, value=sorted(unknown)[0]))
        load = entry.get("load", DEFAULT_LOAD)
        if load not in LOAD_MODES:
            raise MCPConfigError(msgs.MCP_CONFIG_MCP_SERVER_LOAD_MUST_BE.format(name=name))
        has_command = "command" in entry
        has_url = "url" in entry
        if has_command == has_url:
            raise MCPConfigError(msgs.MCP_CONFIG_MCP_SERVER_REQUIRES_EXACTLY_ONE_OF_COMMAND.format(name=name))
        if has_command:
            command = entry["command"]
            if not isinstance(command, str) or not command:
                raise MCPConfigError(msgs.MCP_CONFIG_MCP_SERVER_COMMAND_MUST_BE_A_NON.format(name=name))
            if "headers" in entry:
                raise MCPConfigError(msgs.MCP_CONFIG_MCP_SERVER_HEADERS_IS_ONLY_VALID_WITH.format(name=name))
            args = _string_list(entry.get("args", []), f"mcp server {name!r}.args")
            env = _string_map(entry.get("env", {}), f"mcp server {name!r}.env")
            server = MCPServer(
                name=name,
                normalized_name=normalized_name,
                transport="stdio",
                command=command,
                args=args,
                env=env,
                load=load,
            )
        else:
            url = entry["url"]
            if not isinstance(url, str) or not url:
                raise MCPConfigError(msgs.MCP_CONFIG_MCP_SERVER_URL_MUST_BE_A_NON.format(name=name))
            try:
                parsed = urlsplit(url)
            except ValueError as exc:
                raise MCPConfigError(msgs.MCP_CONFIG_MCP_SERVER_URL_IS_INVALID.format(name=name)) from exc
            if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                raise MCPConfigError(msgs.MCP_CONFIG_MCP_SERVER_URL_MUST_USE_HTTP_OR.format(name=name))
            if parsed.username is not None or parsed.password is not None:
                raise MCPConfigError(msgs.MCP_CONFIG_MCP_SERVER_URL_MUST_NOT_CONTAIN_USERINFO.format(name=name))
            if "args" in entry or "env" in entry:
                raise MCPConfigError(msgs.MCP_CONFIG_MCP_SERVER_STDIO_FIELDS_REQUIRE_COMMAND.format(name=name))
            headers = _string_map(entry.get("headers", {}), f"mcp server {name!r}.headers")
            server = MCPServer(
                name=name,
                normalized_name=normalized_name,
                transport="streamable-http",
                url=url,
                headers=headers,
                load=load,
            )
        servers.append(server)
    return tuple(servers)


def parse_servers_json(raw: str) -> dict[str, Any]:
    value = _json_object(raw, "MCP_SERVERS")
    parse_servers(value)
    return value


def resolve(settings: Mapping[str, Any]) -> MCPConfiguration:
    """The servers that are on, from merged settings. A server whose `load`
    is off is not in it: nothing starts it."""
    servers = tuple(server for server in parse_servers(settings.get("MCP_SERVERS") or {}) if server.load != "off")
    return MCPConfiguration(servers=servers, request_timeout_s=_request_timeout(settings.get("MCP_TIMEOUT")))


def _request_timeout(value: Any) -> float | None:
    """``MCP_TIMEOUT`` as a positive finite float; None when unset.
    Anything else is a config error now, not a ValueError (or a NaN that kills
    the event loop in ``asyncio.wait_for``) on the first MCP call."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise MCPConfigError(msgs.MCP_CONFIG_MCP_TIMEOUT_MUST_BE_A_POSITIVE_NUMBER.format(value=value))
    number = float(value)
    if not (math.isfinite(number) and number > 0):
        raise MCPConfigError(msgs.MCP_CONFIG_MCP_TIMEOUT_MUST_BE_A_POSITIVE_NUMBER.format(value=value))
    return number
