from __future__ import annotations

import contextlib
import functools
import json
import re
from collections.abc import Iterator
from typing import Any

from . import settings as _settings
from .toolkit.core import compact_json

# Strings match first, so a comma inside one is kept as text.
_STRING_OR_TRAILING_COMMA = re.compile(r'"[^"\\]*(?:\\.[^"\\]*)*"?|,(?=[ \t\r\n]*[}\]])', re.DOTALL)


def _strip_commas_outside_strings(text: str) -> str:
    return _STRING_OR_TRAILING_COMMA.sub(lambda found: "" if found[0] == "," else found[0], text)


def _closed(texts: list[str]) -> list[str]:
    return [text + "}" for text in map(str.strip, texts) if text.startswith("{") and not text.endswith("}")]


def _repairs(raw: str) -> Iterator[str]:
    stripped = raw.strip()
    texts = [raw, stripped]
    yield from texts
    if stripped.startswith('"') and stripped.endswith('"'):
        try:
            decoded = json.loads(stripped, strict=False)
        except json.JSONDecodeError:
            decoded = None
        if isinstance(decoded, str):
            # The encoded form hides its commas behind escapes, so strip after decoding.
            unwrapped = [decoded, decoded.strip()]
            yield from unwrapped
            texts += unwrapped
    # Close the brace before and after stripping commas, so both unclosed and trailing-comma forms
    # mend.
    closed = _closed(texts)
    yield from closed
    bare = [_strip_commas_outside_strings(text) for text in (*texts, *closed)]
    yield from bare
    yield from _closed(bare)


def repair_jsonish(raw: str) -> dict:
    """Raw newlines and tabs inside strings are accepted."""
    return parsed(raw)[0]


def parsed(raw: str) -> tuple[dict, bool]:
    if not raw:
        return {}, False
    strict = _settings.live_value("TOOL_ARGUMENT_STRICT")
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError):
        if strict:
            raise
    else:
        if isinstance(value, dict):
            return value, True
        if strict:
            raise ValueError(f"tool args must be an object, got {type(value).__name__}")
    for candidate in _repairs(raw):
        try:
            value = json.loads(candidate, strict=False)
        except (ValueError, RecursionError) as exc:
            problem = str(exc)
            continue
        if isinstance(value, dict):
            return value, False
        problem = f"tool args must be an object, got {type(value).__name__}"
    raise ValueError(problem)


_JSON_CONTAINERS = {"array": list, "object": dict}


def _scalar_from_string(value: str, types: list) -> object:
    """A string parsed as a scalar type the schema declares, integer before number; else
    unchanged."""
    word = value.strip()
    if "null" in types and word == "null":
        return None
    for name, parse in (("integer", int), ("number", float)):
        if name in types:
            with contextlib.suppress(ValueError):
                return parse(word)
    return {"true": True, "false": False}.get(word.lower(), value) if "boolean" in types else value


def _branches(schema: dict) -> list[dict]:
    """Branches with a $ref are skipped; this module has no resolver for them."""
    return [branch for variants in (schema.get("anyOf"), schema.get("oneOf")) if isinstance(variants, list)
            for branch in variants if isinstance(branch, dict) and "$ref" not in branch]


def _declared_types(schema: dict) -> list[str]:
    declared = schema.get("type")
    types = declared if isinstance(declared, list) else [] if declared is None else [declared]
    return [*types, *(name for branch in _branches(schema) for name in _declared_types(branch))]


def _refuses_null(schema: object) -> bool:
    types = _declared_types(schema) if isinstance(schema, dict) else []
    return bool(types) and "null" not in types


def coerce_to_schema(value: object, schema: object) -> object:
    """Convert arguments a model serialized as *strings* to the type its
    schema declares.

    Two shapes of the same mistake: a backend hands back
    ``"edits": "[{\"oldText\": ...}]"`` (llama.cpp's grammar path and
    several tool-call stream parsers) or ``"timeout": "15"`` — the right value
    in the wrong type. Left alone, the call fails schema validation before the
    handler is ever invoked.

    Only a property whose declared type excludes ``string`` is touched: a
    container only when the string parses to exactly that container, a scalar
    only when the string parses as that integer, number, boolean or null (``"1.5"``
    is not an integer; ``"yes"`` is not a boolean). A null for an optional
    property that takes none is dropped. Anything else is returned unchanged,
    so a genuinely wrong argument still fails validation.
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
            except (ValueError, RecursionError):
                break
            if isinstance(parsed, expected):
                value = parsed
                break
        if isinstance(value, str):
            value = _scalar_from_string(value, types)
    if isinstance(value, dict):
        properties = schema.get("properties")
        if isinstance(properties, dict):
            required = schema["required"] if isinstance(schema.get("required"), list) else []
            value = {
                key: coerce_to_schema(item, properties[key]) if key in properties else item
                for key, item in value.items()
                # A model that fills in every field sends null for one it leaves out.
                if item is not None or key in required or not _refuses_null(properties.get(key))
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
    if not isinstance(arguments, dict) or not isinstance(schema, dict):
        return arguments
    properties = schema.get("properties")
    declared = properties if isinstance(properties, dict) else {}
    extras = [key for key in arguments if isinstance(key, str) and key.startswith("_") and key not in declared]
    if not extras:
        return arguments
    return {key: value for key, value in arguments.items() if key not in extras}


_SCALARS = {"string": str, "boolean": bool, "integer": int, "number": (int, float)}
_WORDS = {"type", "description", "default"}
_OBJECT_WORDS = _WORDS | {"properties", "required", "additionalProperties"}
_ARRAY_WORDS = _WORDS | {"items", "minItems", "maxItems"}


def plainly_fits(value: Any, schema: dict) -> bool:
    """False when only jsonschema can decide, since importing it is slow."""
    kind = schema.get("type")
    if kind == "object":
        if not isinstance(value, dict) or not schema.keys() <= _OBJECT_WORDS or not value.keys() >= set(schema.get("required", ())):
            return False
        known = schema.get("properties", {})
        return all([key in known and plainly_fits(item, known[key]) for key, item in value.items()])
    if kind == "array":
        return (isinstance(value, list) and schema.keys() <= _ARRAY_WORDS
                and all([plainly_fits(item, schema.get("items", {})) for item in value])
                and schema.get("minItems", 0) <= len(value) <= schema.get("maxItems", len(value)))
    if not isinstance(kind, str) or not isinstance(value, _SCALARS.get(kind, ())) or isinstance(value, bool) != (kind == "boolean"):
        return False
    return all([value in schema[rule] if rule == "enum" and kind == "string" else
                value >= schema[rule] if rule == "minimum" else rule == "maximum" and value <= schema[rule]
                for rule in schema.keys() - _WORDS])


def is_json_object(raw: str) -> bool:
    try:
        return isinstance(json.loads(raw), dict)
    except (ValueError, TypeError, RecursionError):
        return False


def canonical_tool_args(raw: str) -> str:
    """Repaired args come back as compact JSON; unrepairable text comes back unchanged."""
    if not raw or is_json_object(raw):
        return raw
    try:
        return compact_json(repair_jsonish(raw))
    except (ValueError, TypeError, RecursionError):
        return raw


def sdk_safe_tool_args(raw: str) -> str:
    if is_json_object(raw):
        return raw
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
    """spelt is a tool's schema_json, which skips re-dumping the schema."""
    if not isinstance(schema, dict):
        return None
    from jsonschema import exceptions as jsonschema_exceptions

    try:
        _validator(spelt or json.dumps(schema, sort_keys=True)).validate(arguments)
    except (jsonschema_exceptions.SchemaError, jsonschema_exceptions.ValidationError) as exc:
        return " ".join(exc.message.split())
    return None
