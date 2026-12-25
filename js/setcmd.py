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
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from . import (
    events as _events,
    fset as _fset,
    jsrc_line,
    messages as msgs,
    paranoid,
    paths,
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

    return paranoid.masks(paranoid.read((settings or {}).get("PARANOID_MODE")))


def render_value(spec: _s.SettingSpec, value, *, masked: bool = True) -> str:
    """Render a setting's current value with honest empty states. A secret
    shows as <set> when ``masked``."""
    if spec.type == "bool" and value is not None:
        return msgs.SETTING_VALUE_ON.words() if value else msgs.SETTING_VALUE_OFF.words()
    hidden = spec.secret and masked
    if value is None or not value and (hidden or isinstance(value, (dict, list, tuple))):
        return _empty_display(spec)
    if hidden:
        return msgs.SETTING_VALUE_SECRET.words()
    if isinstance(value, dict):
        return ", ".join(f"{k}={v}" for k, v in value.items())
    if isinstance(value, (list, tuple)):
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


def _setting_lines(message: msgs.Message, key: str, value: str, *,
                   live: LiveValue | None = None, columns: int | None = None) -> list[str]:
    if columns is None:
        line = msgs.line_for(message, key=key, value=value)
        return [line if live is None else msgs.line_for(msgs.SETTING_LIVE, line=line, source=live.source)]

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
    spec, path = setting_values.setting_at(key)
    key = ".".join(path)
    if spec is None:
        return CommandResult(handled=True, error=msgs.UNKNOWN_SETTING.said(key=key))
    value, error = setting_values.coerce_at(spec, settings, path, raw)
    if error is not None:
        return CommandResult(handled=True, error=msgs.FSET_REFUSED.said(name=key, error=error))
    if len(path) == 1 and _events.current_call() is not None and settings.get(key, _UNSET) == value:
        # An `on` handler that sets what is already set says nothing.
        return CommandResult(handled=True)
    _s.set_dotted(settings, path, value)
    if key == "BANNER":
        # The confirmation already speaks under the new banner.
        msgs.set_banner(str(value))
    result = CommandResult(handled=True, changed=True, changed_keys=[key])
    if said:
        shown = raw.strip()
        if spec.secret:
            masked = masks_secrets(settings)
            if len(path) == 1:
                shown = render_value(spec, value, masked=masked)
            elif masked:
                shown = msgs.SETTING_VALUE_SECRET.words()
        result.lines = _setting_lines(msgs.SETTING_CHANGED, key, shown, columns=columns)
    return result


def apply_unset(settings: dict, key: str, baseline: dict | None = None, *, columns: int | None = None,
                said: bool = True) -> CommandResult:
    """`set -<key>` — clear a setting. With ``baseline`` (the layers below this
    one), the setting takes the baseline's value; a setting the baseline does not
    hold is removed from ``settings``."""
    spec, path = setting_values.setting_at(key)
    key = ".".join(path)
    if spec is None:
        return CommandResult(handled=True, error=msgs.UNKNOWN_SETTING.said(key=key))
    before = _s.get_dotted(settings, path, _UNSET)
    after = _s.get_dotted(baseline or {}, path, _UNSET)
    if after is not _UNSET:
        _s.set_dotted(settings, path, copy.deepcopy(after))
    elif before is not _UNSET:
        del _s.get_dotted(settings, path[:-1])[path[-1]]
    if key == "BANNER":
        msgs.set_banner(str(_s.knob(settings, "BANNER")))
    changed = before != after
    result = CommandResult(handled=True, changed=changed, changed_keys=[key] if changed else [])
    if not said:
        return result
    masked = masks_secrets(settings)
    if len(path) == 1:
        display = render_value(spec, None if after is _UNSET else after, masked=masked)
    elif after is _UNSET:
        display = msgs.SETTING_VALUE_UNSET.words()
    else:
        display = msgs.SETTING_VALUE_SECRET.words() if spec.secret and masked else str(after)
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
    clear = name.startswith("-") and len(name) > 1
    name = name[1:] if clear else name
    entry = _fset.name_for(name)
    if entry is None and (clear or value):
        return CommandResult(handled=True, error=msgs.FSET_UNKNOWN.said(name=name))
    if clear:
        return CommandResult(handled=True, changed=_fset.unset_entry(entry), lines=fset_rows(entry) if said else [])
    if value:
        error = _fset.set_entry(entry, jsrc_line.from_line_literal(value))
        if error is not None:
            return CommandResult(handled=True, error=msgs.FSET_REFUSED.said(name=entry, error=error))
        return CommandResult(handled=True, changed=True, lines=fset_rows(entry) if said else [])
    rows = fset_rows(name)
    if not rows:
        return CommandResult(handled=True, error=msgs.FSET_UNKNOWN.said(name=name))
    if entry is not None:
        rows += _choice_lines(setting_choices.fset_listing(
            entry, current=_fset.lookup(entry) or "", width=_listing_width(columns)))
    return CommandResult(handled=True, lines=rows)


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
            lines.append(f"on {prefix}{hook.event} {hook.quoted}{hook.handler}")
    return lines


def confined_line(line: str) -> msgs.Said | None:
    """Why ``line`` of a jsrc in DIR does not run under `js -C DIR`, None for
    one that does: a setting, a `load`, an `exec`, which runs in the jail, and
    an `on` (`on_command`). Any other command acts outside it."""
    verb, arg = jsrc_line.split_command(line) or ("load", "")
    if verb in ("load", "exec", "on") or config_owns(verb, arg):
        return None
    return msgs.JAIL_LINE_REFUSED.said(verb=verb, directory=paths.jail_dir, home=paths.home() / "jsrc")


# A quoted pattern before a handler, a `"` in it written `\"`.
_PATTERN = re.compile(r'"((?:\\"|[^"])*)"')


def on_command(hooks: _events.EventHooks, arg: str, *, confined: bool = False) -> CommandResult:
    """`on` lists handlers; `on [^]event ["pattern"] handler` registers one.
    A ``confined`` one, of a jsrc in DIR, runs `exec` alone: what a `set` or a
    `load` does when its event comes is no longer held to what DIR may set."""
    event, handler = jsrc_line.first_word(arg)
    if not event:
        return CommandResult(handled=True, lines=event_lines(hooks) or [msgs.line_for(msgs.NO_EVENT_HANDLERS)])
    if not handler:
        return CommandResult(handled=True, error=msgs.ON_NEEDS_TWO.said())
    if handler.startswith("="):
        handler = handler[1:].lstrip()
    pattern = None
    if handler.startswith('"'):
        quoted = _PATTERN.match(handler)
        if quoted is None:
            return CommandResult(handled=True, error=msgs.EVENT_HOOK_OPEN_QUOTE)
        pattern, handler = quoted[1].replace('\\"', '"'), handler[quoted.end():]
    for command in jsrc_line.handler_commands(handler.strip()) if confined else ():
        verb = (jsrc_line.split_command(command) or ("on",))[0]
        if verb != "exec":
            return CommandResult(handled=True, error=msgs.JAIL_LINE_REFUSED.said(
                verb=verb, directory=paths.jail_dir, home=paths.home() / "jsrc"))
    try:
        hook = hooks.add(event, handler, pattern, confined=confined)
    except ValueError as e:
        return CommandResult(handled=True, error=str(e))
    prefix = "^" if hook.suppress else ""
    return CommandResult(handled=True, changed=True, lines=[msgs.EVENT_HANDLER_REGISTERED.words(prefix=prefix, event=hook.event, handler=hook.quoted + hook.handler)])


# ---------------------------------------------------------------------------
# load paths
# ---------------------------------------------------------------------------

# What stands before a `# comment`: a `#` that starts a word, neither quoted nor escaped.
_COMMENTED = re.compile(r"""((?:\\.|'[^']*'|"(?:\\.|[^"\\])*"|[^\\'"])+?)\s+#.*""", re.DOTALL)

MAX_LOAD_DEPTH = 16


def load_path(arg: str, base: Path, stack: Sequence[Path]) -> tuple[Path | None, str | None]:
    """The file a `load` argument (one shell-quoted path, trailing `# comment`
    allowed) names, against ``base``, for the files of ``stack`` that load one
    another. Returns ``(path, error)``."""
    commented = _COMMENTED.fullmatch(arg)
    try:
        parts = shlex.split(commented[1] if commented else arg)
    except ValueError as e:
        return None, str(e)
    if len(parts) != 1:
        return None, msgs.LOAD_NEEDS_ONE_PATH.said()
    path = Path(parts[0]).expanduser()
    if not path.is_absolute():
        path = base / path
    path = path.resolve(strict=False)
    error = (msgs.LOAD_TOO_DEEP.said(max=MAX_LOAD_DEPTH) if len(stack) >= MAX_LOAD_DEPTH
             else msgs.LOAD_CYCLE.said(path=path) if path in stack
             else None if path.is_file() else msgs.LOAD_NOT_FOUND.said(path=path))
    return path, error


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
