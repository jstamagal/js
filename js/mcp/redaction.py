from __future__ import annotations

import re
import urllib.parse
from collections.abc import Callable
from typing import Any

from ..mcp_config import MCPServer

REDACTED = "[REDACTED]"
# Without the common words that only begin like a credential: KEYBOARD_LAYOUT,
# KEYWORDS, AUTHOR, PASSIVE_MODE.
_CREDENTIAL_NAME = (r"token|secret|pwd|credential|cookie|signature|pass(?!iv)"
                    r"|key(?!board|word|map|pad|stroke)|auth(?!or(?!i[sz]))")
# Not postgres:postgres@: that password is an ordinary word of the results.
_URL_PASSWORD = r"://([^/\s:@]*):(?!\1@)([^/\s@]+)@"


def credentials(server: MCPServer) -> set[str]:
    """Every header value but the shortest ones, URL passwords, and the
    values that env, flag, --header and URL query names say are credentials."""
    texts = (*server.args, *server.env.values(), server.url or "")
    named = [*server.env.items(), *server.headers.items()]
    named += (field for text in texts for field in urllib.parse.parse_qsl(text.partition("?")[2]))
    # --api-key=abc and --token abc
    for arg, following in zip(server.args, (*server.args[1:], "-")):
        flag, inline, value = arg.partition("=")
        if flag.startswith("-") and (inline or not following.startswith("-")):
            value = value if inline else following
            named.append(value.partition(":")[::2] if flag in {"-H", "--header"} else (flag, value))
    found = {value.strip() for name, value in named if re.search(_CREDENTIAL_NAME, name.lower())}
    # A server may echo the abc of "Bearer abc" without the scheme.
    found |= {value.partition(" ")[2].strip() for value in found}
    found.update(password for text in texts for _user, password in re.findall(_URL_PASSWORD, text))
    return (found | {value for value in server.headers.values() if len(value) > 3}) - {""}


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
