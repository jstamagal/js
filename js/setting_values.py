"""coerce_value checks values from set, jsrc, settings.json, env and --extra alike."""

from __future__ import annotations

import contextlib
import copy
import json
import math
import re
import shlex
from collections.abc import Callable
from typing import Any

from . import (
    jail,
    jsrc_line,
    mcp_config,
    messages as msgs,
    sampling as _sampling,
    setting_choices,
)
from .settings import SettingSpec, default_value, parent_spec, set_dotted, spec_for

_BOOL_TOKENS = {**dict.fromkeys(("1", "true", "yes", "on"), True), **dict.fromkeys(("0", "false", "no", "off"), False)}
_TOOL_ALIAS_NAME_RE = re.compile(r"[A-Za-z0-9_-]+")


def is_key_name(value: object) -> bool:
    """Plain names skip prompt_toolkit: PASTE_IMAGE_KEY is checked at start and the import takes 50
    ms."""
    keys = value.split() if isinstance(value, str) else []
    if not keys:
        return False
    if all(re.fullmatch(r"c-[a-z]|escape|.", key) for key in keys):
        return True
    from prompt_toolkit.key_binding import KeyBindings

    try:
        KeyBindings().add(*keys)
    except ValueError:
        return False
    return True


def steer_mode(value: Any) -> str:
    text = str(value or "").strip().lower()
    return text if text in setting_choices.STEER_MODES else default_value("STEER_MODE")


def parse_bool(raw: str) -> bool | None:
    return _BOOL_TOKENS.get(raw.strip().lower())


def coerce_extra_value(raw: str) -> Any:
    for number in (int, float):
        with contextlib.suppress(ValueError):
            return number(raw)
    if raw.strip().lower() in ("null", "none"):
        return None
    found = parse_bool(raw)
    return raw if found is None else found


def _unquoted(spec: SettingSpec, text: str) -> str:
    """Non-JSON settings read a quoted line as the string it spells (from_line_literal)."""
    return text if spec.type in ("json", "map") else jsrc_line.from_line_literal(text)


def coerce_value(spec: SettingSpec, raw: str) -> tuple[Any, str | None]:
    """'none' and 'default' are ordinary text here; set -KEY or null in settings.json clears."""
    try:
        return _coerce_value(spec, raw), None
    except ValueError as exc:
        [error] = exc.args
    if spec.secret:
        # Both forms: as typed, and as decoded from a quoted JSON string.
        error = _without_value(_without_value(error, _unquoted(spec, raw.strip())), raw)
    return None, error


def setting_at(key: str) -> tuple[SettingSpec | None, tuple[str, ...]]:
    spec = spec_for(key)
    if spec is not None:
        return spec, (spec.key,)
    spec = parent_spec(key)
    head, *rest = key.split(".")
    path = (head if spec is None else spec.key, *rest)
    return spec if spec is not None and spec.type == "map" and all(path) else None, path


def coerce_at(spec: SettingSpec, settings: dict, path: tuple[str, ...], raw: str) -> tuple[Any, str | None]:
    """A map entry is checked as the whole map with it set."""
    if len(path) == 1:
        return coerce_value(spec, raw)
    decoded = jsrc_line.from_line_literal(raw.strip())
    value = decoded if decoded != raw.strip() else coerce_extra_value(raw)
    current = settings.get(spec.key)
    merged = {spec.key: copy.deepcopy(current) if isinstance(current, dict) else {}}
    set_dotted(merged, path, value)
    _merged, error = coerce_value(spec, json.dumps(merged[spec.key], default=str))
    return (value, None) if error is None else (None, error)


def _without_value(error: str, raw: str) -> str:
    """error with each piece of raw of 3 or more characters shown as <set>."""
    pieces = sorted({raw.strip(), *re.split(r"[\s;:=,\"'{}\[\]]+", raw)}, key=len, reverse=True)
    for piece in pieces:
        if len(piece) >= 3:
            error = error.replace(piece, "<set>")
    return error


def _effort(text: str) -> str:
    if len(text.split()) != 1:
        raise ValueError(msgs.EXPECTED_EFFORT_WORD.said(value=text))
    return text


def _template_kwargs(text: str) -> str:
    if text:
        _sampling.parse_template_kwargs(text)
    return text


def _provider(text: str) -> str:
    from . import providers as _providers

    if text and _providers.get_provider(text) is None:
        nearest = ", ".join(setting_choices.for_setting("PROVIDER").nearest(text))
        raise ValueError(msgs.UNKNOWN_PROVIDER_ID.said(provider=text, nearest=nearest))
    return text


def _key(text: str) -> str:
    if not is_key_name(text):
        raise ValueError(msgs.EXPECTED_KEY.said(value=text))
    return " ".join(text.split())


def _command(text: str) -> str:
    try:
        words = shlex.split(text)
    except ValueError as exc:
        raise ValueError(msgs.EXPECTED_SHELL_QUOTED_COMMAND.words(exc=exc)) from None
    if not words:
        raise ValueError(msgs.EXPECTED_COMMAND.words())
    return text


def _headers(text: str) -> str:
    parse_header_lines(text)
    return text


def _url(text: str) -> str:
    if text and not text.startswith(("http://", "https://")):
        raise ValueError(msgs.EXPECTED_URL.said(value=text))
    return text


_TEXT: dict[str, Callable[[str], str]] = {
    "EFFORT": _effort, "TEMPLATE_KWARGS": _template_kwargs, "PROVIDER": _provider, "PASTE_IMAGE_KEY": _key,
    "PASTE_IMAGE_COMMAND": _command, "COPY_COMMAND": _command, "EDITOR_PROGRAM": _command,
    "EXTRA_HEADERS": _headers, "BASE_URL": _url,
}


def _strings(refusal: msgs.Message, usable: Callable[[str], Any] = str.strip) -> Callable[[Any], None]:
    def check(value: Any) -> None:
        if not isinstance(value, list) or not all(isinstance(item, str) and usable(item) for item in value):
            raise ValueError(refusal.said())
    return check


def _model_policy(value: Any) -> None:
    from . import model_policy

    model_policy.parse(value)


def _model_roles(value: Any) -> None:
    from . import model_roles

    model_roles.check(value)


def _tool_profiles(value: Any) -> None:
    from . import model_profiles

    model_profiles.parse_profiles(value, "TOOL_PROFILES")


def _alias_profiles(value: Any) -> None:
    if not isinstance(value, list):
        raise ValueError(msgs.EXPECTED_JSON_LIST.said())
    for profile in value:
        match = profile.get("match") if isinstance(profile, dict) else None
        aliases = profile.get("aliases") if isinstance(profile, dict) else None
        if not isinstance(match, (str, list)) or not isinstance(aliases, dict):
            raise ValueError(msgs.EXPECTED_ALIAS_PROFILES.said())
        if not aliases:
            raise ValueError(msgs.EXPECTED_NONEMPTY_ALIASES.said())
        matches = [match] if isinstance(match, str) else match
        if not matches or any(not isinstance(item, str) or not item.strip() for item in matches):
            raise ValueError(msgs.EXPECTED_NONEMPTY_MATCH.said())
        seen: set[str] = set()
        for canonical, alias in aliases.items():
            if not isinstance(canonical, str) or _TOOL_ALIAS_NAME_RE.fullmatch(canonical) is None:
                raise ValueError(msgs.EXPECTED_CANONICAL_TOOL_NAMES.said())
            if not isinstance(alias, str) or _TOOL_ALIAS_NAME_RE.fullmatch(alias) is None:
                raise ValueError(msgs.EXPECTED_ALIAS_NAMES.said())
            if alias.lower() in seen:
                raise ValueError(msgs.EXPECTED_UNIQUE_ALIASES.said())
            seen.add(alias.lower())


_ENV_NAMES = _strings(msgs.EXPECTED_ENV_NAMES)

# Extra checks for JSON settings, by key; MCP_SERVERS is checked in _json_value.
_JSON: dict[str, Callable[[Any], Any]] = {
    "TOOL_ALIASES": _alias_profiles, "MODEL_POLICY": _model_policy, "MODEL_ROLES": _model_roles,
    "TOOL_PROFILES": _tool_profiles,
    "SHELL_ENV_KEEP": _ENV_NAMES,
    "SKILLS_DISABLED": _strings(msgs.EXPECTED_SKILL_NAMES),
    "DRY_SEQUENCE_BREAKERS": _strings(msgs.EXPECTED_STRING_LIST, lambda item: True),
    "JAIL_SYSTEM_DIRS": _strings(msgs.JAIL_SYSTEM_DIRS_ENTRIES, re.compile(r"/[^/]+", re.DOTALL).fullmatch),
    "JAIL_BIND": jail.parse_binds, "JAIL_HIDE": jail.parse_hides,
    "SHELL_ANSWER_EXITS": lambda value: parse_answer_exits(value),
}


def _json_value(spec: SettingSpec, raw: str) -> Any:
    if spec.key == "MCP_SERVERS":
        return mcp_config.parse_servers_json(raw)
    try:
        value = json.loads(raw)
    except ValueError:
        raise ValueError(msgs.EXPECTED_JSON.said()) from None
    if spec.type == "map" and not isinstance(value, dict):
        raise ValueError(msgs.EXPECTED_JSON_OBJECT.said())
    if (check := _JSON.get(spec.key)) is not None:
        check(value)
    return value


def _number(spec: SettingSpec, text: str) -> int | float:
    integer = spec.type == "int"
    try:
        value = int(text) if integer else float(text)
    except ValueError:
        raise ValueError((msgs.EXPECTED_INTEGER if integer else msgs.EXPECTED_NUMBER).said()) from None
    if not math.isfinite(value):
        raise ValueError(msgs.EXPECTED_FINITE_NUMBER.said())
    choices = setting_choices.for_setting(spec.key)
    if integer and choices is not None and choices.match(str(value)) is None:
        raise ValueError(choices.refusal(text))
    bound = setting_choices.bound_for_setting(spec.key)
    if bound is not None and not bound.admits(value):
        raise ValueError(msgs.EXPECTED_BOUND.said(bound=bound.text(integer=integer)))
    return value


def _coerce_value(spec: SettingSpec, raw: str) -> Any:
    if spec.type in ("json", "map"):
        return _json_value(spec, raw)
    text = _unquoted(spec, raw.strip())
    if spec.type in ("int", "float"):
        return _number(spec, text)
    if (read := _TEXT.get(spec.key)) is not None:
        return read(text)
    choices = setting_choices.for_setting(spec.key)
    if choices is None or choices.open:
        return text
    found = parse_bool(text) if spec.type == "bool" else choices.match(text)
    if found is None:
        raise ValueError(choices.refusal(text))
    return found


# What an HTTP/1.1 request can carry (RFC 9110): a name is a token, a value
# is printable ASCII, spaces and tabs.
_HEADER_NAME = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+")
_HEADER_VALUE = re.compile(r"[\t\x20-\x7e]*")


def parse_header_lines(text: str | None) -> dict[str, str]:
    """Name: value entries in curl -H style, split on ';' or newlines."""
    headers: dict[str, str] = {}
    for entry in (text or "").replace("\n", ";").split(";"):
        entry = entry.strip()
        if not entry:
            continue
        name, sep, value = entry.partition(":")
        name, value = name.strip(), value.strip()
        if not sep or not _HEADER_NAME.fullmatch(name) or not _HEADER_VALUE.fullmatch(value):
            raise ValueError(msgs.SETTING_NOT_A_HEADER_WANT_NAME_VALUE.format(entry=entry))
        headers[name] = value
    return headers


def parse_answer_exits(value: Any) -> dict[str, dict[int, str]]:
    """Turns SHELL_ANSWER_EXITS JSON into {command: {status: meaning}}; ValueError on any other
    shape."""
    if not isinstance(value, dict):
        raise ValueError(msgs.EXPECTED_ANSWER_EXITS.words())
    table: dict[str, dict[int, str]] = {}
    for command, exits in value.items():
        if not isinstance(command, str) or not command.strip() or not isinstance(exits, dict):
            raise ValueError(msgs.EXPECTED_ANSWER_EXITS.words())
        meanings: dict[int, str] = {}
        for code, words in exits.items():
            if isinstance(code, bool) or not re.fullmatch(r"[1-9][0-9]*", str(code).strip()):
                raise ValueError(msgs.EXPECTED_ANSWER_EXITS.words())
            if not isinstance(words, str) or not words.strip() or "\n" in words:
                raise ValueError(msgs.EXPECTED_ANSWER_EXITS.words())
            meanings[int(str(code).strip())] = words.strip()
        table[" ".join(command.split())] = meanings
    return table


def config_value_text(value: Any) -> str:
    """The text set takes; a string a jsrc line cannot hold needs jsrc_line.line_literal first."""
    if isinstance(value, bool):
        return "on" if value else "off"
    if isinstance(value, (dict, list)):
        return json.dumps(value)
    return str(value)
