"""Typed MCP wire models used by the protocol and client layers.

These are deliberately plain standard-library types.  The wire remains dictionaries,
while the small dataclasses give callers stable validated views of initialization data.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

LATEST_PROTOCOL_VERSION = "2025-06-18"
SUPPORTED_PROTOCOL_VERSIONS = frozenset({
    "2024-11-05",
    "2025-03-26",
    LATEST_PROTOCOL_VERSION,
})

JSONRPCId = int | str


@dataclass(frozen=True)
class CallToolResult:
    """A tool result without lossy conversion of its MCP content blocks."""

    content: list[dict[str, Any]]
    structured_content: Any = None
    is_error: bool = False

    @classmethod
    def from_wire(cls, value: object) -> CallToolResult:
        result = _object(value, "tools/call result")
        content = _object_list(result.get("content"), "tools/call content")
        is_error = result.get("isError", False)
        if not isinstance(is_error, bool):
            raise ValueError("tools/call isError must be a boolean")
        return cls(content=content, structured_content=result.get("structuredContent"), is_error=is_error)


@dataclass(frozen=True)
class ReadResourceResult:
    contents: list[dict[str, Any]]

    @classmethod
    def from_wire(cls, value: object) -> ReadResourceResult:
        result = _object(value, "resources/read result")
        return cls(contents=_object_list(result.get("contents"), "resources/read contents"))


@dataclass(frozen=True)
class GetPromptResult:
    messages: list[dict[str, Any]]
    description: str | None = None

    @classmethod
    def from_wire(cls, value: object) -> GetPromptResult:
        result = _object(value, "prompts/get result")
        description = result.get("description")
        if description is not None and not isinstance(description, str):
            raise ValueError("prompts/get description must be a string")
        return cls(
            messages=_object_list(result.get("messages"), "prompts/get messages"),
            description=description,
        )


def _object(value: object, label: str) -> dict[str, Any]:
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise ValueError(f"{label} must be an object")
    return value


def _object_list(value: object, label: str) -> list[dict[str, Any]]:
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise ValueError(f"{label} must be a list of objects")
    return [dict(item) for item in value]


@dataclass(frozen=True)
class Implementation:
    name: str
    version: str

    @classmethod
    def from_wire(cls, value: object) -> Implementation:
        if not isinstance(value, dict):
            raise ValueError("implementation must be an object")
        name = value.get("name")
        version = value.get("version")
        if not isinstance(name, str) or not isinstance(version, str):
            raise ValueError("implementation name and version must be strings")
        return cls(name=name, version=version)


@dataclass(frozen=True)
class ServerCapabilities:
    raw: dict[str, Any]

    @classmethod
    def from_wire(cls, value: object) -> ServerCapabilities:
        if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
            raise ValueError("server capabilities must be an object")
        known = {"experimental", "logging", "prompts", "resources", "tools", "completions"}
        for name, capability in value.items():
            if name in known and not isinstance(capability, dict):
                raise ValueError(f"server capability {name!r} must be an object")
        return cls(raw=dict(value))

    def supports(self, name: str) -> bool:
        return name in self.raw


@dataclass(frozen=True)
class InitializeResult:
    protocol_version: str
    capabilities: ServerCapabilities
    server_info: Implementation
    instructions: str | None = None

    @classmethod
    def from_wire(cls, value: object) -> InitializeResult:
        if not isinstance(value, dict):
            raise ValueError("initialize result must be an object")
        protocol_version = value.get("protocolVersion")
        if not isinstance(protocol_version, str):
            raise ValueError("initialize result has no protocolVersion")
        instructions = value.get("instructions")
        if instructions is not None and not isinstance(instructions, str):
            raise ValueError("initialize instructions must be a string")
        return cls(
            protocol_version=protocol_version,
            capabilities=ServerCapabilities.from_wire(value.get("capabilities")),
            server_info=Implementation.from_wire(value.get("serverInfo")),
            instructions=instructions,
        )
