"""The shared secret-patterns file: which tokens are secrets.

envctx's history scrubber (``tools/envctx.c``) and the ``-u`` key detector
both read it, so a rule added there teaches both. The format is documented
at the top of ``defaults/etc/secret-patterns``.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import NamedTuple

from . import paths

FILE_NAME = "secret-patterns"
# The file envctx reads; js exports it before expanding a prompt.
ENV_VAR = "JS_SECRET_PATTERNS"
_FIELDS = {"class": 2, "prefix": 4, "entropy": 3, "exempt": 2}


class SecretPatternsError(ValueError):
    pass


class SecretPatterns(NamedTuple):
    """The rules of each kind: its fields, the class as its set of characters."""

    prefixes: list[tuple]
    entropy: list[tuple]
    exempt: list[tuple]

    def is_secret(self, token: str) -> bool:
        return self.prefix(token) is not None or self.high_entropy(token)

    def prefix(self, token: str) -> str | None:
        """The longest prefix rule matching ``token``, or None."""
        return max((prefix for prefix, low, high, allowed in self.prefixes
                    if token.startswith(prefix) and low <= len(token) - len(prefix) <= high
                    and allowed.issuperset(token[len(prefix):])), key=len, default=None)

    def high_entropy(self, token: str) -> bool:
        chars = set(token)
        if not any(map(str.isdigit, chars)) or any(len(token) == length and chars <= allowed for length, allowed in self.exempt):
            return False
        kinds = 1 + any(map(str.islower, chars)) + any(map(str.isupper, chars))  # the digits are one
        return any(len(token) >= low and kinds >= mixed and chars <= allowed for low, mixed, allowed in self.entropy)


def patterns_file() -> Path:
    """The home's file; the stock one when there is none."""
    return paths.find(FILE_NAME) or paths.stock_etc_dir() / FILE_NAME


def _charset(spec: str) -> set[str]:
    out: set[str] = set()
    for low, high, single in re.findall("(.)-(.)|(.)", spec):
        if high < low:
            raise ValueError(f"backwards range: {spec}")
        out.update(single or map(chr, range(ord(low), ord(high) + 1)))
    return out


def parse(text: str, source: str) -> SecretPatterns:
    classes: dict[str, set[str]] = {}
    rules: dict[str, list[tuple]] = {"prefix": [], "entropy": [], "exempt": []}
    for number, line in enumerate(text.splitlines(), 1):
        kind, *args = line.split() or "#"
        if kind.startswith("#"):
            continue
        try:
            if kind not in _FIELDS:
                raise ValueError(f"unknown rule: {kind}")
            if len(args) != _FIELDS[kind]:
                raise ValueError(f"{kind} takes {_FIELDS[kind]} fields, got {len(args)}")
            if kind == "class":
                classes[args[0]] = _charset(args[1])
                continue
            text_fields = 1 if kind == "prefix" else 0
            for value in args[text_fields:-1]:
                if not (value.isascii() and value.isdigit()):
                    raise ValueError(f"not a number: {value}")
            if args[-1] not in classes:
                raise ValueError(f"unknown class: {args[-1]}")
            rules[kind].append((*args[:text_fields], *map(int, args[text_fields:-1]), classes[args[-1]]))
        except ValueError as exc:
            raise SecretPatternsError(f"{source}:{number}: {exc}") from None
    return SecretPatterns(*rules.values())


def load(path: Path | None = None) -> SecretPatterns:
    path = path or patterns_file()
    try:
        return parse(path.read_text(encoding="utf-8"), str(path))
    except (OSError, UnicodeError) as exc:
        reason = getattr(exc, "strerror", exc)
        raise SecretPatternsError(f"{path}: cannot read the secret-patterns file: {reason}") from None


def is_secret(token: str) -> bool:
    return load().is_secret(token)
