"""Settings verbs for the command table in ``js.repl_commands``.

`set` and `on` operate on a settings dict and an event-hook table,
using the registry in `js.settings`; `fset` on the entries `js.fset` holds. The REPL's command table calls these;
config loading (jsrc, before the REPL exists) calls `apply_config_line`.

Callers own all I/O: every function returns a `CommandResult`; the REPL prints
its `lines`, config loading collects its `error`s as boot warnings.
"""

from __future__ import annotations

import copy
import json
import re
import shlex
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from . import (
    events as _events,
    fset as _fset,
    jsrc_line,
    messages as msgs,
    paranoid,
    setting_choices,
    setting_values,
    settings as _s,
    spelling,
)


@dataclass
class CommandResult:
    handled: bool = False          # a known verb was recognized
    changed: bool = False          # settings were mutated
    lines: list[str] = field(default_factory=list)  # human-readable output
    error: str | None = None       # a problem worth surfacing
    changed_keys: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

def _empty_display(spec: _s.SettingSpec) -> str:
    if spec.empty == _s.EMPTY_OFF:
        return msgs.SETTING_VALUE_OFF.words()
    if spec.empty == _s.EMPTY_UNSET:
        return msgs.SETTING_VALUE_UNSET.words()
    return msgs.SETTING_VALUE_NONE.words()


def masks_secrets(settings: dict | None) -> bool:
    """True when ``settings``' PARANOID_MODE hides secret values."""

    return paranoid.masks(paranoid.read(_s.get_dotted(settings or {}, ("PARANOID_MODE",))))


def masked_store(settings: dict, *, masked: bool) -> dict:
    """A copy of ``settings`` for printing or a snapshot: each secret
    setting's value rendered as `render_value` shows it when ``masked``."""
    out = copy.deepcopy(settings)
    if not masked:
        return out
    for spec in _s.REGISTRY:
        if not spec.secret:
            continue
        missing = object()
        value = _s.get_dotted(out, spec.path, missing)
        if value is not missing:
            _s.set_dotted(out, spec.path, render_value(spec, value, masked=True))
    return out


def render_value(spec: _s.SettingSpec, value, *, masked: bool = True) -> str:
    """Render a setting's current value with honest empty states. A secret
    shows as <set> when ``masked``."""
    if value is None:
        return _empty_display(spec)
    if spec.type == "bool":
        return msgs.SETTING_VALUE_ON.words() if value else msgs.SETTING_VALUE_OFF.words()
    if spec.secret and masked:
        return msgs.SETTING_VALUE_SECRET.words() if value else _empty_display(spec)
    if isinstance(value, dict):
        if not value:
            return _empty_display(spec)
        return ", ".join(f"{k}={v}" for k, v in value.items())
    if isinstance(value, (list, tuple)):
        if not value:
            return _empty_display(spec)
        return json.dumps(value)
    return str(value)


def select(name: str | None) -> tuple[list[_s.SettingSpec], bool] | None:
    """The settings `set NAME` shows, and whether NAME named one setting.
    NAME is a setting (any case and spelling, `js.spelling`), a tab or a
    section of `defaults/settings.json` (`/set compaction`, `/set jail.paths`;
    a section by its name alone when no tab has that name), or a wildcard
    over the names (`/set *_FILE`). No NAME is every setting.
    None when NAME matches nothing."""
    if name is None:
        return _s.in_layout_order(), False
    spec = _s.spec_for(name)
    if spec is not None:
        return [spec], True
    if any(char in name for char in "*?["):
        found = [spec for spec in _s.in_layout_order() if spelling.matches(name, spec.key)]
    else:
        wanted = name.lower()
        found = [spec for spec in _s.in_layout_order()
                 if wanted in (spec.tab, f"{spec.tab}.{spec.section}")]
        if not found:
            found = [spec for spec in _s.in_layout_order() if spec.section == wanted]
    return (found, False) if found else None


# ---------------------------------------------------------------------------
# Effective ("live") view
#
# The settings STORE holds the values the config files set.
# But a flag (`--model`), a saved login, and env-read sampling (JS_TEMPERATURE ...) feed
# the next turn WITHOUT ever landing in the store, so the store lies about what
# runs. The REPL overlays those live sources onto the display via a per-setting
# ``LiveValue`` map computed at the call site (repl_settings_commands.py).
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class LiveValue:
    """One setting's effective value plus where it actually comes from."""

    display: str   # already rendered; a secret masked per PARANOID_MODE
    source: str    # e.g. "--model flag", "login testes", "env JS_TEMPERATURE"


def _annotate(line: str, live: LiveValue | None) -> str:
    return line if live is None else msgs.line_for(msgs.SETTING_LIVE, line=line, source=live.source)


def _setting_lines(message: msgs.Message, key: str, value: str, *,
                   live: LiveValue | None = None, columns: int | None = None) -> list[str]:
    if columns is None:
        return [_annotate(msgs.line_for(message, key=key, value=value), live)]
    def said(text: str) -> msgs.Said:
        line = message.said(key=key, value=text)
        return line if live is None else msgs.SETTING_LIVE.said(line=line, source=live.source)

    marker = "\x00"
    marked = said(marker)
    plain = marked.message.line(colour=False, **marked.fields)
    # Here, not at the top: text_layout needs prompt_toolkit, and js.swarm
    # (which reaches this module) is imported by programs that have only the
    # standard library.
    from . import text_layout

    indent = text_layout.cells(plain.partition(marker)[0]) if plain.count(marker) == 1 else 0
    line = said(value)
    unwrapped = line.message.line(colour=False, **line.fields)
    if indent > columns // 2 and any(text_layout.cells(row) > columns for row in unwrapped.splitlines()):
        value = "\n" + value
        indent = min(4, columns // 2)
        line = said(value)
    return [msgs.for_stream(row) for row in text_layout.hanging_rows(
        line.message.runs(**line.fields), columns, indent)]


def show_lines(settings: dict, key: str | None = None, overlay: Mapping[str, LiveValue] | None = None,
               *, columns: int | None = None) -> CommandResult:
    """`set [NAME]`: the settings NAME selects (`select`) and their values. A
    setting the store does not hold shows its stock value, the value that
    runs; one in ``overlay`` shows its effective value and a ``live:
    <source>`` tag."""
    overlay = overlay or {}
    selected = select(key)
    if selected is None:
        return CommandResult(handled=True, error=msgs.UNKNOWN_SETTING.said(key=key))
    specs, one = selected
    lines: list[str] = []
    width = max(len(spec.key) for spec in specs)
    masked = masks_secrets(settings)
    for spec in specs:
        live = overlay.get(spec.key)
        display = live.display if live is not None else render_value(
            spec, _s.knob(settings, spec.key), masked=masked)
        name = spec.key
        message = msgs.SETTING_IS if one else msgs.SETTING_ROW
        label = name if one else name.ljust(width)
        lines.extend(_setting_lines(message, label, display, live=live, columns=columns))
        if one:
            lines.extend(_choice_lines(setting_choices.setting_listing(
                spec.key, current=display, width=_listing_width(columns))))
    return CommandResult(handled=True, lines=lines)


def _listing_width(columns: int | None) -> int | None:
    """The width a choice listing wraps to under `CHOICES_LINE`'s indent."""
    return None if columns is None else max(20, columns - 2)


def _choice_lines(texts: list[str]) -> list[str]:
    return [msgs.line_for(msgs.CHOICES_LINE, text=text) for text in texts]


_UNSET = object()


# ---------------------------------------------------------------------------
# set
# ---------------------------------------------------------------------------

def apply_set(settings: dict, key: str, raw: str, *, columns: int | None = None,
              said: bool = True) -> CommandResult:
    """Set ``key`` to ``raw`` in ``settings``, coercing per the registry.
    ``said`` off leaves the confirmation lines out of the result."""
    spec = _s.spec_for(key)
    if spec is not None:
        value, error = setting_values.coerce_value(spec, raw)
        if error is not None:
            return CommandResult(handled=True, error=msgs.FSET_REFUSED.said(name=spec.key, error=error))
        if _events.current_call() is not None and _s.get_dotted(settings, spec.path, _UNSET) == value:
            # An `on` handler that sets what is already set says nothing.
            return CommandResult(handled=True)
        _s.set_dotted(settings, spec.path, value)
        if spec.key == "BANNER":
            # The confirmation already speaks under the new banner.
            msgs.set_banner(str(value))
        return CommandResult(
            handled=True,
            changed=True,
            lines=_setting_lines(msgs.SETTING_CHANGED, spec.key,
                                 render_value(spec, value, masked=masks_secrets(settings))
                                 if spec.secret else raw.strip(), columns=columns) if said else [],
            changed_keys=[spec.key],
        )

    # An entry of a map setting (EXTRA_PARAMS.organization). Any other name
    # that is not a setting is refused.
    key = _s.child_key(key)
    spec = setting_values.map_spec(key)
    if spec is None:
        return CommandResult(handled=True, error=msgs.UNKNOWN_SETTING.said(key=key))
    value, error = setting_values.coerce_map_entry(spec, settings, key, raw)
    if error is not None:
        return CommandResult(handled=True, error=msgs.FSET_REFUSED.said(name=key, error=error))
    _s.set_dotted(settings, tuple(key.split(".")), value)
    shown = msgs.SETTING_VALUE_SECRET.words() if spec.secret and masks_secrets(settings) else raw.strip()
    return CommandResult(
        handled=True,
        changed=True,
        lines=_setting_lines(msgs.SETTING_CHANGED, key, shown, columns=columns) if said else [],
        changed_keys=[key],
    )


def _delete_dotted(settings: dict, path: tuple[str, ...]) -> bool:
    """Remove ``path`` from ``settings`` if present. Returns True if it existed."""
    cursor = settings
    for part in path[:-1]:
        nxt = cursor.get(part) if isinstance(cursor, dict) else None
        if not isinstance(nxt, dict):
            return False
        cursor = nxt
    if isinstance(cursor, dict) and path and path[-1] in cursor:
        del cursor[path[-1]]
        return True
    return False


def apply_unset(settings: dict, key: str, baseline: dict | None = None, *, columns: int | None = None,
                said: bool = True) -> CommandResult:
    """`set -<key>` — clear a setting. With ``baseline`` (the layers below this
    one), the setting takes the baseline's value; a setting the baseline does not
    hold is removed from ``settings``."""
    spec = _s.spec_for(key)
    if spec is not None:
        key, path = spec.key, spec.path
    else:
        # Besides a setting, only an entry of a map setting can be unset.
        key = _s.child_key(key)
        owner = setting_values.map_spec(key)
        if owner is None:
            return CommandResult(handled=True, error=msgs.UNKNOWN_SETTING.said(key=key))
        path = tuple(key.split("."))
    before = _s.get_dotted(settings, path, _UNSET)
    after = _s.get_dotted(baseline or {}, path, _UNSET)
    _delete_dotted(settings, path)
    if after is not _UNSET:
        _s.set_dotted(settings, path, copy.deepcopy(after))
    if key == "BANNER":
        msgs.set_banner(str(_s.knob(settings, "BANNER")))
    changed = before != after
    result = CommandResult(handled=True, changed=changed, changed_keys=[key] if changed else [])
    if not said:
        return result
    masked = masks_secrets(settings)
    if spec is not None:
        display = render_value(spec, None if after is _UNSET else after, masked=masked)
    elif after is _UNSET:
        display = msgs.SETTING_VALUE_UNSET.words()
    else:
        display = msgs.SETTING_VALUE_SECRET.words() if owner.secret and masked else str(after)
    result.lines = _setting_lines(msgs.SETTING_CHANGED if changed else msgs.SETTING_IS, key, display, columns=columns)
    return result


def set_command(settings: dict, arg: str, baseline: dict | None = None, *, columns: int | None = None) -> CommandResult:
    """`set` shows every value, `set NAME` shows what NAME selects
    (`select`), `set -NAME` clears one (back to its ``baseline`` value, see
    `apply_unset`), `set NAME value` sets one."""
    key, value = jsrc_line.first_word(arg)
    if not key:
        return show_lines(settings, columns=columns)
    if key.startswith("-") and len(key) > 1:
        return apply_unset(settings, key[1:], baseline, columns=columns)
    if not value:
        return show_lines(settings, key, columns=columns)
    return apply_set(settings, key, value, columns=columns)


# ---------------------------------------------------------------------------
# fset
# ---------------------------------------------------------------------------

def fset_rows(pattern: str | None = None) -> list[str]:
    """`NAME value` for every /fset entry, or those ``pattern`` matches
    (`*` and `?` wildcards; a bare name matches itself), in any case and
    spelling (`js.spelling`)."""
    rows: list[str] = []
    for name in _fset.names():
        if pattern is None or spelling.matches(pattern, name):
            value = _fset.lookup(name)
            if value is None and name in msgs.ENTRIES:
                value = msgs.ENTRIES[name].format()
            rows.append(msgs.line_for(msgs.FSET_VALUE, name=name, value=value) if value
                        else msgs.line_for(msgs.FSET_EMPTY, name=name))
    return rows


def fset_command(arg: str, *, said: bool = True, columns: int | None = None) -> CommandResult:
    """`fset` lists every entry, `fset NAME` (or a `*` pattern) shows them,
    `fset -NAME` clears one, `fset NAME value` sets one. NAME is in any
    case and spelling (`js.spelling`); the entry it names is the one set."""
    name, value = jsrc_line.first_word(arg)
    name = name.upper()
    if not name:
        return CommandResult(handled=True, lines=fset_rows())
    if name.startswith("-") and len(name) > 1:
        entry = _fset.name_for(name[1:])
        if entry is None:
            return CommandResult(handled=True, error=msgs.FSET_UNKNOWN.said(name=name[1:]))
        changed = _fset.unset_entry(entry)
        return CommandResult(handled=True, changed=changed, lines=fset_rows(entry) if said else [])
    if not value:
        rows = fset_rows(name)
        if not rows:
            return CommandResult(handled=True, error=msgs.FSET_UNKNOWN.said(name=name))
        if (entry := _fset.name_for(name)) is not None:
            rows += _choice_lines(setting_choices.fset_listing(
                entry, current=_fset.lookup(entry) or "", width=_listing_width(columns)))
        return CommandResult(handled=True, lines=rows)
    entry = _fset.name_for(name)
    if entry is None:
        return CommandResult(handled=True, error=msgs.FSET_UNKNOWN.said(name=name))
    name = entry
    error = _fset.set_entry(name, jsrc_line.from_line_literal(value))
    if error is not None:
        return CommandResult(handled=True, error=msgs.FSET_REFUSED.said(name=name, error=error))
    return CommandResult(handled=True, changed=True, lines=fset_rows(name) if said else [])


# ---------------------------------------------------------------------------
# on
# ---------------------------------------------------------------------------

def event_lines(hooks: _events.EventHooks) -> list[str]:
    """Every registered handler as the `on` line that registers it again."""
    registered = hooks.all()
    lines: list[str] = []
    for event in _events.CANONICAL_EVENT_NAMES:
        for hook in registered.get(event, ()):
            prefix = "^" if hook.suppress else ""
            lines.append(f"on {prefix}{hook.event} {hook.handler}")
    return lines


def on_command(hooks: _events.EventHooks, arg: str) -> CommandResult:
    """`on` lists handlers; `on [^]event handler` registers one."""
    event, handler = jsrc_line.first_word(arg)
    if not event:
        return CommandResult(handled=True, lines=event_lines(hooks) or [msgs.line_for(msgs.NO_EVENT_HANDLERS)])
    if not handler:
        return CommandResult(handled=True, error=msgs.ON_NEEDS_TWO.said())
    if handler.startswith("="):
        handler = handler[1:].lstrip()
    try:
        hook = hooks.add(event, handler)
    except ValueError as e:
        return CommandResult(handled=True, error=str(e))
    prefix = "^" if hook.suppress else ""
    return CommandResult(handled=True, changed=True, lines=[msgs.EVENT_HANDLER_REGISTERED.words(prefix=prefix, event=hook.event, handler=hook.handler)])


# ---------------------------------------------------------------------------
# load paths
# ---------------------------------------------------------------------------

def _strip_load_comment(raw: str) -> str:
    in_single = False
    in_double = False
    escaped = False
    at_word_start = True
    seen_word = False
    for index, char in enumerate(raw):
        if escaped:
            escaped = False
            at_word_start = False
            seen_word = True
            continue
        if char == "\\" and not in_single:
            escaped = True
            continue
        if char == "'" and not in_double:
            in_single = not in_single
            at_word_start = False
            seen_word = True
            continue
        if char == '"' and not in_single:
            in_double = not in_double
            at_word_start = False
            seen_word = True
            continue
        if not in_single and not in_double:
            if char == "#":
                if at_word_start and seen_word:
                    return raw[:index].rstrip()
                at_word_start = False
                seen_word = True
                continue
            if char.isspace():
                at_word_start = True
                continue
        at_word_start = False
        seen_word = True
    return raw


LOAD_VERBS = ("load",)
MAX_LOAD_DEPTH = 16


def load_path(arg: str, base: Path) -> tuple[Path | None, str | None]:
    """Resolve a `load` argument (one shell-quoted path, trailing `# comment`
    allowed) against ``base``. Returns ``(path, error)``."""
    try:
        parts = shlex.split(_strip_load_comment(arg))
    except ValueError as e:
        return None, str(e)
    if len(parts) != 1:
        return None, msgs.LOAD_NEEDS_ONE_PATH.said()
    path = Path(parts[0]).expanduser()
    if not path.is_absolute():
        path = base / path
    return path.resolve(strict=False), None


# ---------------------------------------------------------------------------
# Line splitting and the config layer
# ---------------------------------------------------------------------------

# Verbs whose text keeps its `$NAME`s for later: an alias or handler body is
# expanded when it runs.
_EXPANDED_LATER = ("alias", "on")


_NAME = re.compile(r"\$(\$|[A-Z][A-Z0-9_]*)")


def expand_names(text: str, settings: dict) -> str:
    """``text`` with each `$NAME` of a setting or /fset entry replaced by its
    value, from ``settings``; `$$` is a `$`. One pass: a value put in is never read again. Any other `$` stays."""

    def value(match: re.Match) -> str:
        name = match.group(1)
        if name == "$":
            return "$"
        spec = _s.spec_for(name)
        if spec is not None:
            found = _s.knob(settings, spec.key)
            return match.group(0) if found is None else setting_values.config_value_text(found)
        entry = _fset.name_for(name)
        if entry is not None:
            found = _fset.entry_value(entry)
            return match.group(0) if found is None else found
        return match.group(0)

    return _NAME.sub(value, text)


def expand_line(line: str, settings: dict) -> str:
    """A script, jsrc, alias or handler line with its `$NAME`s expanded once
    (`expand_names`). An `alias` or `on` line, and an `fset` line for
    a format or a colour, keep theirs: they are read when the text runs or is
    drawn (`js.fset.read_when_drawn`)."""
    parsed = jsrc_line.split_command(line)
    if parsed is None or parsed[0] in _EXPANDED_LATER:
        return line
    verb, arg = parsed
    name = jsrc_line.first_word(arg)[0].lstrip("-").upper()
    if verb == "fset" and _fset.read_when_drawn(name):
        return line
    return expand_names(line, settings)


# `model list` and `model refresh` are /model's own words, not a model id.
MODEL_SUBCOMMANDS = ("list", "refresh")


def model_subcommand(verb: str, arg: str) -> bool:
    """Whether a jsrc line is `/model list ...` or `/model refresh`, which
    run as the command, not as `set MODEL list`."""
    return verb == "model" and jsrc_line.first_word(arg)[0] in MODEL_SUBCOMMANDS


def config_owns(verb: str, arg: str = "") -> bool:
    """Verbs the settings layer applies while config loads: `set`, `fset`,
    and a setting's short name (`model X` is `set model X`), but not
    `model list` or `model refresh`. Every other line in a jsrc runs through
    the command table when the REPL starts."""
    if model_subcommand(verb, arg):
        return False
    return verb in ("set", "fset") or _s.alias_spec(verb) is not None


def apply_config_line(settings: dict, line: str, baseline: dict | None = None) -> CommandResult:
    """Apply one jsrc line to ``settings`` at config load. Comments/blanks are
    no-ops; a verb the settings layer does not own returns ``handled=False``.
    `set -key` puts that setting back to its ``baseline`` value (see
    `apply_unset`). A bad `set` returns an ``error`` so the loader can surface
    it without aborting. A load says nothing of a line that applied, so the
    result carries no confirmation lines."""
    parsed = jsrc_line.split_command(line)
    if parsed is None:
        return CommandResult(handled=True)
    verb, arg = parsed
    if not config_owns(verb, arg):
        return CommandResult(handled=False)
    if verb == "fset":
        if not jsrc_line.first_word(arg)[1] and not arg.startswith("-"):
            return CommandResult(handled=True, error=msgs.SET_NEEDS_TWO.said(line=line.strip()))
        return fset_command(arg, said=False)
    if verb != "set":
        arg = f"{verb} {arg}"
    key, value = jsrc_line.first_word(arg)
    if not value and key.startswith("-") and len(key) > 1:
        return apply_unset(settings, key[1:], baseline, said=False)
    if not value:
        return CommandResult(handled=True, error=msgs.SET_NEEDS_TWO.said(line=line.strip()))
    return apply_set(settings, key, value, said=False)
