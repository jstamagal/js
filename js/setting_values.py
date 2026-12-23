"""What a setting's value can be: text read into a value for a setting
(`coerce_value`), shared by `set`, the env layer and `--extra`, and a value
spelled as a jsrc line holds it (`config_value_text`)."""

from __future__ import annotations

import copy
import json
import math
import re
import shlex
from typing import Any

from . import (
    jail,
    jsrc_line,
    mcp_config,
    messages as msgs,
    sampling as _sampling,
    setting_choices,
)
from .settings import SPEC_BY_KEY, SettingSpec, default_value, get_dotted, parent_spec, set_dotted

# ---------------------------------------------------------------------------
# Value coercion (shared by the env layer and the `set` command)
# ---------------------------------------------------------------------------

_TRUE_TOKENS = {"1", "true", "yes", "on"}
_FALSE_TOKENS = {"0", "false", "no", "off"}
_TOOL_ALIAS_NAME_RE = re.compile(r"[A-Za-z0-9_-]+")


def is_key_name(value: object) -> bool:
    """True for a key prompt_toolkit can bind: key names separated by spaces,
    e.g. `c-v` or `escape v`. The form `PASTE_IMAGE_KEY` takes."""
    from prompt_toolkit.key_binding import KeyBindings

    keys = value.split() if isinstance(value, str) else []
    if not keys:
        return False
    try:
        KeyBindings().add(*keys)
    except ValueError:
        return False
    return True

def steer_mode(value: Any) -> str:
    """The STEER_MODE mode ``value`` names, or its stock value for anything else."""
    text = str(value or "").strip().lower()
    return text if text in setting_choices.STEER_MODES else default_value("STEER_MODE")


def parse_bool(raw: str) -> bool | None:
    v = raw.strip().lower()
    if v in _TRUE_TOKENS:
        return True
    if v in _FALSE_TOKENS:
        return False
    return None


def coerce_extra_value(raw: str) -> Any:
    """Coerce a CLI ``--extra KEY=VALUE`` right-hand side: int, then float, then
    bool/null tokens, else string."""
    try:
        return int(raw)
    except ValueError:
        pass
    try:
        return float(raw)
    except ValueError:
        pass
    lowered = raw.strip().lower()
    if lowered in {"true", "yes", "on"}:
        return True
    if lowered in {"false", "no", "off"}:
        return False
    if lowered in {"null", "none"}:
        return None
    return raw


def _unquoted(spec: SettingSpec, text: str) -> str:
    """A value that is not JSON as a jsrc line gives it: a JSON string
    literal, the form `/save` writes one a line cannot hold as it is, is the
    string it spells (`jsrc_line.from_line_literal`); any other text as it is."""
    return text if spec.type in ("json", "map") else jsrc_line.from_line_literal(text)


def coerce_value(spec: SettingSpec, raw: str) -> tuple[Any, str | None]:
    """Coerce ``raw`` for ``spec``. Returns (value, error). Values store
    VERBATIM — there is no magic clear-token (no "default"/"auto"/"none"/"unset"
    special-casing); the only way to clear a setting back to its default/unset
    state is `set -key` (see `apply_unset` in `js.setcmd`). A value that is
    not JSON is read as a jsrc line gives it first (`_unquoted`), so a quoted
    line means what its string would typed. The error for a secret setting
    never repeats any part of the value."""
    value, error = _coerce_value(spec, raw)
    if error is not None and spec.secret:
        # Both forms: as typed, and as decoded from a quoted JSON string.
        error = _without_value(_without_value(error, _unquoted(spec, raw.strip())), raw)
    return value, error


def map_spec(key: str) -> SettingSpec | None:
    """The map setting ``key`` is an entry of (`EXTRA_PARAMS` for
    `EXTRA_PARAMS.organization`), or None."""
    spec = parent_spec(key)
    return spec if spec is not None and spec.type == "map" and all(key.split(".")) else None


def coerce_map_entry(spec: SettingSpec, settings: dict, key: str, raw: str) -> tuple[Any, str | None]:
    """Coerce ``raw`` for ``key``, an entry of the map setting ``spec``.
    Returns (value, error). A JSON string literal is the string it spells;
    anything else is read loosely (`coerce_extra_value`). ``settings``' map
    with the entry set is checked as a whole value of it would be."""
    decoded = jsrc_line.from_line_literal(raw.strip())
    value = decoded if decoded != raw.strip() else coerce_extra_value(raw)
    current = get_dotted(settings, spec.path, None)
    merged: dict = {}
    set_dotted(merged, spec.path, copy.deepcopy(current) if isinstance(current, dict) else {})
    set_dotted(merged, tuple(key.split(".")), value)
    _merged, error = coerce_value(spec, json.dumps(get_dotted(merged, spec.path, None), default=str))
    return (value, None) if error is None else (None, error)


def _without_value(error: str, raw: str) -> str:
    """``error`` with every piece of ``raw`` in it shown as <set>."""
    pieces = sorted({raw.strip(), *re.split(r"[\s;:=,\"'{}\[\]]+", raw)}, key=len, reverse=True)
    for piece in pieces:
        if len(piece) >= 3:
            error = error.replace(piece, "<set>")
    return error


def _coerce_value(spec: SettingSpec, raw: str) -> tuple[Any, str | None]:
    text = _unquoted(spec, raw.strip())
    if spec.key == "EFFORT":
        if not text or len(text.split()) != 1:
            return None, msgs.EXPECTED_EFFORT_WORD.said(value=text)
        return text, None
    if spec.key == "TEMPLATE_KWARGS" and text:
        try:
            _sampling.parse_template_kwargs(text)
        except ValueError as exc:
            return None, str(exc)
        return text, None
    if spec.key == "PROVIDER":
        if not text:
            return text, None
        from . import providers as _providers

        if _providers.get_provider(text) is None:
            nearest = ", ".join(setting_choices.for_setting("PROVIDER").nearest(text))
            return None, msgs.UNKNOWN_PROVIDER_ID.said(provider=text, nearest=nearest)
        return text, None
    choices = setting_choices.for_setting(spec.key)
    if choices is not None and not choices.open and spec.type == "str":
        found = choices.match(text)
        if found is None:
            return None, choices.refusal(text)
        return found, None
    if spec.key == "PASTE_IMAGE_KEY":
        if not is_key_name(text):
            return None, msgs.EXPECTED_KEY.said(value=text)
        return " ".join(text.split()), None
    if spec.key in ("PASTE_IMAGE_COMMAND", "COPY_COMMAND", "EDITOR_PROGRAM"):
        try:
            words = shlex.split(text)
        except ValueError as exc:
            return None, msgs.EXPECTED_SHELL_QUOTED_COMMAND.words(exc=exc)
        if not words:
            return None, msgs.EXPECTED_COMMAND.words()
        return text, None
    if spec.key == "EXTRA_HEADERS" and text:
        try:
            parse_header_lines(text)
        except ValueError as exc:
            return None, str(exc)
    if spec.key == "BASE_URL" and text:
        if not text.startswith(("http://", "https://")):
            return None, msgs.EXPECTED_URL.said(value=text)
        return text, None
    kind = spec.type
    if kind == "bool":
        parsed = parse_bool(text)
        if parsed is None:
            return None, choices.refusal(text)
        return parsed, None
    bound = setting_choices.bound_for_setting(spec.key)
    if kind == "int":
        try:
            value = int(text)
        except ValueError:
            return None, msgs.EXPECTED_INTEGER.said()
        if choices is not None and choices.match(str(value)) is None:
            return None, choices.refusal(text)
        if bound is not None and not bound.admits(value):
            return None, msgs.EXPECTED_BOUND.said(bound=bound.text(integer=True))
        return value, None
    if kind == "float":
        try:
            number = float(text)
        except ValueError:
            return None, msgs.EXPECTED_NUMBER.said()
        if not math.isfinite(number):  # nan or inf is no setting's value
            return None, msgs.EXPECTED_FINITE_NUMBER.said()
        if bound is not None and not bound.admits(number):
            return None, msgs.EXPECTED_BOUND.said(bound=bound.text(integer=False))
        return number, None
    if kind in ("json", "map"):
        if spec.key == "MCP_SERVERS":
            try:
                value = mcp_config.parse_servers_json(raw)
            except mcp_config.MCPConfigError as exc:
                return None, str(exc)
        else:
            try:
                value = json.loads(raw)
            except (json.JSONDecodeError, ValueError):
                return None, msgs.EXPECTED_JSON.said()
        if kind == "map" and not isinstance(value, dict):
            return None, msgs.EXPECTED_JSON_OBJECT.said()
        if spec.key == "TOOL_ALIASES":
            error = _validate_alias_profiles(value)
            if error is not None:
                return None, error
        if spec.key == "MODEL_POLICY":
            from . import model_policy

            try:
                model_policy.parse(value)
            except ValueError as exc:
                return None, str(exc)
        if spec.key == "JAIL_SYSTEM_DIRS":
            if not isinstance(value, list) or any(
                not isinstance(item, str) or not item.startswith("/") or item.count("/") != 1 or item == "/"
                for item in value
            ):
                return None, msgs.JAIL_SYSTEM_DIRS_ENTRIES.said()
        if spec.key == "TOOL_PROFILES":
            from . import model_profiles

            try:
                model_profiles.parse_profiles(value, "TOOL_PROFILES")
            except ValueError as exc:
                return None, str(exc)
        if spec.key in {"SHELL_ENV_KEEP", "TOOLS_QUIET", "SHELL_QUIET"}:
            if not isinstance(value, list) or any(
                not isinstance(item, str) or not item.strip() for item in value
            ):
                return None, msgs.EXPECTED_ENV_NAMES.said()
        if spec.key == "DRY_SEQUENCE_BREAKERS":
            if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
                return None, msgs.EXPECTED_STRING_LIST.said()
        if spec.key == "SKILLS_DISABLED":
            if not isinstance(value, list) or any(
                not isinstance(item, str) or not item.strip() for item in value
            ):
                return None, msgs.EXPECTED_SKILL_NAMES.said()
        if spec.key == "SHELL_ANSWER_EXITS":
            try:
                parse_answer_exits(value)
            except ValueError as exc:
                return None, str(exc)
        if spec.key in {"JAIL_BIND", "JAIL_HIDE"}:
            try:
                (jail.parse_binds if spec.key == "JAIL_BIND" else jail.parse_hides)(value)
            except ValueError as exc:
                return None, str(exc)
        return value, None
    return text, None  # str


# What an HTTP/1.1 request can carry (RFC 9110): a name is a token, a value
# is printable ASCII, spaces and tabs.
_HEADER_NAME = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+")
_HEADER_VALUE = re.compile(r"[\t\x20-\x7e]*")


def parse_header_lines(text: str | None) -> dict[str, str]:
    """``Name: value`` entries, curl -H style, separated by ';' or newlines,
    as a dict. Blank entries are skipped. Raises ValueError naming the first
    entry that has no ':', or a name or value a request cannot carry."""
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
    """SHELL_ANSWER_EXITS: a JSON object of commands (a program, or a
    program and its subcommand) to objects of exit statuses to what the exit
    means, as a dict with the statuses as ints. Raises ValueError for any
    other shape."""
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


def _validate_alias_profiles(value: Any) -> str | None:
    if not isinstance(value, list):
        return msgs.EXPECTED_JSON_LIST.said()
    for profile in value:
        if not isinstance(profile, dict):
            return msgs.EXPECTED_ALIAS_PROFILES.said()
        match = profile.get("match")
        aliases = profile.get("aliases")
        if not isinstance(match, (str, list)) or not isinstance(aliases, dict):
            return msgs.EXPECTED_ALIAS_PROFILES.said()
        if not aliases:
            return msgs.EXPECTED_NONEMPTY_ALIASES.said()
        matches = [match] if isinstance(match, str) else match
        if not matches or any(not isinstance(item, str) or not item.strip() for item in matches):
            return msgs.EXPECTED_NONEMPTY_MATCH.said()
        seen_aliases: set[str] = set()
        for canonical, alias in aliases.items():
            if not isinstance(canonical, str) or _TOOL_ALIAS_NAME_RE.fullmatch(canonical) is None:
                return msgs.EXPECTED_CANONICAL_TOOL_NAMES.said()
            if not isinstance(alias, str) or _TOOL_ALIAS_NAME_RE.fullmatch(alias) is None:
                return msgs.EXPECTED_ALIAS_NAMES.said()
            key = alias.lower()
            if key in seen_aliases:
                return msgs.EXPECTED_UNIQUE_ALIASES.said()
            seen_aliases.add(key)
    return None


# ---------------------------------------------------------------------------
# A value as a jsrc line spells it
# ---------------------------------------------------------------------------

def config_value_text(value: Any) -> str:
    """``value`` as `set` takes it: on/off, JSON for a list or a map, else
    the text — the inverse of `coerce_value`."""
    if isinstance(value, bool):
        return "on" if value else "off"
    if isinstance(value, (dict, list)):
        return json.dumps(value)
    return str(value)


def validate_cli_reasoning(reasoning: str) -> tuple[str | None, str | None]:
    """Check a raw ``--reasoning`` value through the same registry validation as
    ``set EFFORT`` and ``JS_REASONING``: any one word, kept as typed.
    Returns (value, error)."""
    spec = SPEC_BY_KEY["EFFORT"]
    return coerce_value(spec, reasoning)
