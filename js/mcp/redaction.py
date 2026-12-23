"""Masks a server's configured credentials in what it sends back."""

from __future__ import annotations

import urllib.parse
from collections.abc import Callable
from typing import Any

from ..mcp_config import MCPServer

REDACTED = "[REDACTED]"
_CREDENTIAL_NAME_PARTS = ("token", "key", "secret", "pass", "pwd", "auth", "credential", "cookie", "signature")


def _names_credential(name: str) -> bool:
    """Whether an env var, flag or query field says it holds a credential.
    Only these values are masked: ordinary settings such as DISPLAY=:77 or a
    project path must pass through untouched, or every tool result that
    mentions them is mangled."""
    folded = name.casefold()
    return any(part in folded for part in _CREDENTIAL_NAME_PARTS)


def credentials(server: MCPServer) -> set[str]:
    """The values in ``server``'s configuration that are credentials: every
    header's, and those whose name says so."""
    named = [*server.env.items(), *server.headers.items(),
             *urllib.parse.parse_qsl(urllib.parse.urlsplit(server.url or "").query)]
    # --api-key=abc and --token abc
    for arg, following in zip(server.args, (*server.args[1:], "-")):
        flag, inline, value = arg.partition("=")
        if flag.startswith("-") and (inline or not following.startswith("-")):
            named.append((flag, value if inline else following))
    found = {value for name, value in named if _names_credential(name)}
    # A server commonly echoes only the credential of "Bearer abc".
    found |= {value.partition(" ")[2] for value in found}
    return (found | set(server.headers.values())) - {""}


def redactor(server: MCPServer) -> Callable[[Any], Any]:
    """A function that gives back text, or any JSON value with text in it,
    with each of ``server``'s credentials, as written and percent-encoded, as
    [REDACTED]. For a server without credentials it gives back the value
    itself."""
    secrets = credentials(server)
    # Longest first, so a secret goes before a shorter one inside it.
    forms = sorted(secrets | {urllib.parse.quote(secret, safe="") for secret in secrets}, key=len, reverse=True)

    def redact(value: Any) -> Any:
        if isinstance(value, str):
            for form in forms:
                value = value.replace(form, REDACTED)
            return value
        if isinstance(value, dict):
            return {redact(key): redact(item) for key, item in value.items()}
        if isinstance(value, list):
            return [redact(item) for item in value]
        return value

    return redact if forms else lambda value: value


def redact_value(value: Any, redact_text: Callable[[str], str]) -> Any:
    """``value`` with every string in it, keys included, passed through
    ``redact_text``: dicts, lists and tuples are walked, anything else is
    returned as it is."""
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        return {redact_text(key) if isinstance(key, str) else key: redact_value(item, redact_text)
                for key, item in value.items()}
    if isinstance(value, list):
        return [redact_value(item, redact_text) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_value(item, redact_text) for item in value)
    return value
