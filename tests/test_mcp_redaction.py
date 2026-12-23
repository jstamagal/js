"""Credential redaction must not depend on configured-secret ordering."""
from __future__ import annotations

import asyncio

import pytest

from js.mcp import host
from js.mcp.client import MCPClient, MCPClientError
from js.mcp.types import CallToolResult


@pytest.mark.parametrize("secrets", [("abc", "abcdef"), ("abcdef", "abc")])
def test_client_redacts_containing_secret_before_its_prefix(secrets):
    def factory():
        raise RuntimeError("key=abcdef prefix=abc")

    with pytest.raises(MCPClientError) as caught:
        asyncio.run(MCPClient(factory, redactor=lambda text: host._redact_text(text, secrets)).initialize())
    assert str(caught.value) == "key=[REDACTED] prefix=[REDACTED]"


def test_host_without_secrets_does_not_build_per_character_candidates(monkeypatch):
    def unnecessary_normalization(value):
        pytest.fail("no-secret output needs no decoding or span allocation")

    monkeypatch.setattr(host, "_normalized_candidates", unnecessary_normalization)
    value = "%25" * 100_000
    result = host.mcp_tool_result(CallToolResult(content=[{"type": "text", "text": value}]), ())
    assert result.blocks[0]["text"] is value


@pytest.mark.parametrize("text", [
    "a+b", "a%2Bb", "a%252Bb", "100% a+b", "a+b and a%2bb", "a b", "x+a+b+y", "50%+a b",
])
def test_a_secret_is_found_with_and_without_an_escape_beside_it(text):
    assert "a+b" not in host._redact_text(text, ("a+b",))
    assert "[REDACTED]" in host._redact_text(text, ("a+b",))
