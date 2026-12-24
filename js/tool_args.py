"""Helpers for model-emitted tool-call argument JSON."""

from __future__ import annotations

import functools
import json
import re
from collections.abc import Iterator
from typing import Any

from . import settings as _settings
from .toolkit.core import compact_json

# A string, closed or not, or a `,` directly before `}` or `]`: a comma inside
# a string is matched as part of it.
_STRING_OR_TRAILING_COMMA = re.compile(r'"[^"\\]*(?:\\.[^"\\]*)*"?|,(?=[ \t\r\n]*[}\]])', re.DOTALL)


def _strip_commas_outside_strings(text: str) -> str:
    """Drop `,` that sit outside any string, directly before `}` or `]`; a
    `, }` that is part of a string VALUE is never touched."""
    return _STRING_OR_TRAILING_COMMA.sub(lambda found: "" if found[0] == "," else found[0], text)


def _closed(texts: list[str]) -> list[str]:
    """Each of ``texts`` that is `{"a": 1,` with one missing closing brace, closed."""
    return [text + "}" for text in map(str.strip, texts) if text.startswith("{") and not text.endswith("}")]


def _repairs(raw: str) -> Iterator[str]:
    """``raw``, then each mended form of it, made only as it is asked for."""
    stripped = raw.strip()
    texts = [raw, stripped]
    yield from texts
    if stripped.startswith('"') and stripped.endswith('"'):
        try:
            decoded = json.loads(stripped, strict=False)
        except json.JSONDecodeError:
            decoded = None
        if isinstance(decoded, str):
            # Unwrap BEFORE scanning: the encoded form hides its commas
            # behind escapes, so stripping must run on the decoded text.
            unwrapped = [decoded, decoded.strip()]
            yield from unwrapped
            texts += unwrapped
    # Structure-only comma strip on every candidate, and the closing brace
    # both before and after the strip, so `{"a": 1,` and `{"a": 1,}` both mend.
    closed = _closed(texts)
    yield from closed
    bare = [_strip_commas_outside_strings(text) for text in (*texts, *closed)]
    yield from bare
    yield from _closed(bare)


def repair_jsonish(raw: str) -> dict:
    """Best-effort repair for common model-emitted argument JSON. Raw
    newlines and tabs inside string values are accepted."""
    if not raw:
        return {}
    strict = _settings.live_value("TOOL_ARGUMENT_STRICT")
    try:
        parsed = json.loads(raw)
    except (ValueError, RecursionError):
        if strict:
            raise
    else:
        if isinstance(parsed, dict):
            return parsed
        if strict:
            raise ValueError(f"tool args must be an object, got {type(parsed).__name__}")
    for candidate in _repairs(raw):
        try:
            parsed = json.loads(candidate, strict=False)
        except (ValueError, RecursionError) as exc:
            problem = str(exc)
            continue
        if isinstance(parsed, dict):
            return parsed
        problem = f"tool args must be an object, got {type(parsed).__name__}"
    raise ValueError(problem)


_JSON_CONTAINERS = {"array": list, "object": dict}


def _scalar_from_string(value: str, types: list) -> object:
    """``value`` parsed as the one scalar type its schema declares, or
    unchanged when it does not parse as that type."""
    if "null" in types and value.strip() == "null":
        return None
    if "integer" in types:
        try:
            return int(value.strip())
        except ValueError:
            pass
    if "number" in types:
        try:
            return float(value.strip())
        except ValueError:
            pass
    if "boolean" in types:
        lowered = value.strip().lower()
        if lowered == "true":
            return True
        if lowered == "false":
            return False
    return value


def _branches(schema: dict) -> list[dict]:
    """``schema``'s `anyOf` and `oneOf` branches. A `$ref` is left
    unresolved (no resolver lives in this file)."""
    return [branch for variants in (schema.get("anyOf"), schema.get("oneOf")) if isinstance(variants, list)
            for branch in variants if isinstance(branch, dict) and "$ref" not in branch]


def _declared_types(schema: dict) -> list[str]:
    """The types ``schema`` and its branches name, in order."""
    declared = schema.get("type")
    types = declared if isinstance(declared, list) else [] if declared is None else [declared]
    return [*types, *(name for branch in _branches(schema) for name in _declared_types(branch))]


def coerce_to_schema(value: object, schema: object) -> object:
    """Convert arguments a model serialized as *strings* to the type its
    schema declares.

    Two shapes of the same mistake: a backend hands back
    ``"edits": "[{\"old_string\": ...}]"`` (llama.cpp's grammar path and
    several tool-call stream parsers) or ``"timeout": "15"`` — the right value
    in the wrong type. Left alone, the call fails schema validation before the
    handler is ever invoked.

    Only a property whose declared type excludes ``string`` is touched: a
    container only when the string parses to exactly that container, a scalar
    only when the string parses as that integer, number, boolean or null (``"1.5"``
    is not an integer; ``"yes"`` is not a boolean). Anything else is returned
    unchanged, so a genuinely wrong argument still fails validation.
    """
    if _settings.live_value("TOOL_ARGUMENT_STRICT") or not isinstance(schema, dict):
        return value
    # `anyOf`/`oneOf` branches count as declared types: a stringified object
    # under anyOf[object, array] would otherwise stay a string and fail the
    # very validation this coercion exists to pass. A branch that declares
    # string means the string is already valid - leave it alone.
    types = _declared_types(schema)
    if isinstance(value, str) and "string" not in types:
        for name in types:
            expected = _JSON_CONTAINERS.get(name)
            if expected is None:
                continue
            try:
                parsed = json.loads(value, strict=False)
            except (json.JSONDecodeError, ValueError, RecursionError):
                break
            if isinstance(parsed, expected):
                value = parsed
                break
        if isinstance(value, str):
            value = _scalar_from_string(value, types)
    if isinstance(value, dict):
        properties = schema.get("properties")
        if isinstance(properties, dict):
            value = {
                key: coerce_to_schema(item, properties[key]) if key in properties else item
                for key, item in value.items()
            }
    if isinstance(value, list):
        items = schema.get("items")
        if isinstance(items, dict):
            value = [coerce_to_schema(item, items) for item in value]
    if isinstance(value, (dict, list)):
        branches = _branches(schema)
        if branches:
            from referencing.exceptions import Unresolvable

            try:
                if schema_error(value, schema) is None:
                    return value
                for branch in branches:
                    candidate = coerce_to_schema(value, branch)
                    if schema_error(candidate, schema) is None:
                        return candidate
            except Unresolvable:
                pass
    return value


def without_underscore_extras(arguments: object, schema: object) -> object:
    """``arguments`` without the top-level keys that start with ``_`` and
    that ``schema`` does not declare."""
    if not isinstance(arguments, dict) or not isinstance(schema, dict):
        return arguments
    properties = schema.get("properties")
    declared = properties if isinstance(properties, dict) else {}
    extras = [key for key in arguments if isinstance(key, str) and key.startswith("_") and key not in declared]
    if not extras:
        return arguments
    return {key: value for key, value in arguments.items() if key not in extras}


def is_json_object(raw: str) -> bool:
    try:
        return isinstance(json.loads(raw), dict)
    except (json.JSONDecodeError, TypeError, RecursionError):
        return False


def canonical_tool_args(raw: str) -> str:
    """Return tool-call args as a JSON object string when repair is possible.

    Valid object JSON is preserved byte-for-byte. Repairable malformed args are
    normalized to compact JSON, and so is valid JSON of the wrong shape (a
    double-encoded string wrapping the object): the history resent each turn
    then holds what ran, where the SDK's integrity pass (`ai.types.integrity`)
    would blank it to ``"{}"``. Unrepairable args are returned unchanged so the
    caller can choose whether to keep, drop, or replace them.
    """
    if not raw:
        return raw
    if is_json_object(raw):
        return raw
    try:
        return compact_json(repair_jsonish(raw))
    except (ValueError, TypeError, RecursionError):
        return raw


def sdk_safe_tool_args(raw: str) -> str:
    """Return args that the SDK integrity pass will accept without warnings."""
    fixed = canonical_tool_args(raw)
    return fixed if is_json_object(fixed) else "{}"


@functools.lru_cache(maxsize=256)
def _validator(schema_json: str) -> Any:
    """A validator of the schema ``schema_json`` spells, the schema itself
    checked once; a `SchemaError` when it is not a schema."""
    from jsonschema import validators as jsonschema_validators

    schema = json.loads(schema_json)
    validator_type = jsonschema_validators.validator_for(schema)
    validator_type.check_schema(schema)
    return validator_type(schema)


def schema_error(arguments: object, schema: object, spelt: str = "") -> str | None:
    """One line saying how ``arguments`` break ``schema``; None when they fit
    or there is no schema. ``spelt`` is the `Tool.schema_json` of a tool's
    own schema, which spares spelling it again."""
    if not isinstance(schema, dict):
        return None
    from jsonschema import exceptions as jsonschema_exceptions

    try:
        _validator(spelt or json.dumps(schema, sort_keys=True)).validate(arguments)
    except (jsonschema_exceptions.SchemaError, jsonschema_exceptions.ValidationError) as exc:
        return " ".join(exc.message.split())
    return None
