"""Masks a server's configured credentials in what it sends back."""

from __future__ import annotations

import re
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


def _forms(secret: str) -> set[str]:
    """``secret`` as a server can send it back: as written, form-decoded, and
    percent-encoded once or twice, in upper or lower case. For a token of
    letters and digits that is one form."""
    once = {urllib.parse.quote(secret, safe=""), urllib.parse.quote_plus(secret)}
    once |= {re.sub(r"%..", lambda escape: escape[0].lower(), form) for form in once}
    twice = {urllib.parse.quote(form, safe="") for form in once}
    return {secret, urllib.parse.unquote_plus(secret)} | once | twice


def redactor(server: MCPServer) -> Callable[[Any], Any]:
    """A function that gives back text, or any JSON value with text in it,
    with each of ``server``'s credentials, in any of its `_forms`, as
    [REDACTED]. For a server without credentials it gives back the value
    itself."""
    # Longest first, so a secret goes before a shorter one inside it.
    forms = sorted({form for secret in credentials(server) for form in _forms(secret) if form.strip()},
                   key=len, reverse=True)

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
