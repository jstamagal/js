"""`js --migrate-config`: settings out of the jsrc files and into the
settings file beside each (`js.settings_file`), and a legacy config.toml
into the home's settings.json.

A jsrc is for the commands js runs as it starts (`on`, `alias`, `exec`,
...). Its `set` and `fset` lines, and a setting's short verb (`model X`),
move into the layer's settings file: `jsrc` into `settings.json`,
`jsrc.local` into `settings.local.json`, `jsrc.NAME` into
`settings.NAME.json` (`target_of`). A `set -NAME` takes NAME out of that
file. A commented-out `#set NAME value` whose value is not the stock one is
kept as the `_NAME_commented_out` comment beside NAME, and the comment lines
right above a line that moves go with it, as `_NAME_note`. Every other line stays. Before a
file changes, it and the settings file are copied under
`~/.js/var/lib/migrate/<time>/`; after, the layer is loaded again, and if any
setting or /fset entry would come out different both files are put back.
"""

from __future__ import annotations

import json
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import (
    fset,
    jsrc_line,
    messages as msgs,
    paths as _paths,
    rename,
    setcmd,
    setting_layers,
    setting_values,
    settings as _s,
    settings_file,
)

# What a jsrc that held only settings keeps: a line saying what it is for now.
JSRC_HEADER = "# Commands js runs as it starts: on, alias, exec and the rest. Settings are in {target} beside this file."


def target_of(jsrc: Path) -> Path:
    """The settings file the settings lines of ``jsrc`` move into."""
    name = jsrc.name
    if name == "jsrc":
        return jsrc.with_name(settings_file.FILE_NAME)
    if name == "jsrc.local":
        return jsrc.with_name(settings_file.LOCAL_FILE_NAME)
    return jsrc.with_name(f"settings.{name.removeprefix('jsrc.')}.json")


@dataclass
class Split:
    """A jsrc taken apart: what its settings lines leave its layer with,
    the lines that stay, and the `load` lines among them."""

    values: dict[str, Any] = field(default_factory=dict)       # setting -> value, or settings_file.REMOVE
    entries: dict[str, Any] = field(default_factory=dict)      # /fset entry -> value, or settings_file.REMOVE
    notes: dict[str, tuple[str, Any]] = field(default_factory=dict)  # comment key -> (setting, value)
    kept: list[str] = field(default_factory=list)
    loads: list[tuple[int, str]] = field(default_factory=list)
    moved: int = 0


def _commented_setting(raw: str) -> tuple[str, Any] | None:
    """The setting and value of a commented-out `#set NAME value` line, when
    the value is one NAME takes and not its stock one; else None."""
    body = raw.strip()
    if not body.startswith("#"):
        return None
    parsed = jsrc_line.split_command(body.lstrip("#").strip())
    if parsed is None:
        return None
    verb, arg = parsed
    if verb != "set" and _s.alias_spec(verb) is None:
        return None
    name, value = jsrc_line.first_word(arg if verb == "set" else f"{verb} {arg}")
    spec = _s.SPEC_BY_KEY.get(name) or _s.spec_for(name)
    if spec is None or not value or name.startswith("-"):
        return None
    held, error = setting_values.coerce_value(spec, value)
    if error is not None:
        return None
    return spec.key, held


def _names_a_setting(raw: str) -> bool:
    """Whether ``raw`` is a commented-out `#set NAME ...` or `#fset NAME ...`
    of a setting or /fset entry js has; prose that starts with "set" is not."""
    body = raw.strip()
    if not body.startswith("#"):
        return False
    parsed = jsrc_line.split_command(body.lstrip("#").strip())
    if parsed is None or parsed[0] not in ("set", "fset"):
        return False
    name = jsrc_line.first_word(parsed[1])[0].lstrip("-")
    return (_s.spec_for(name) if parsed[0] == "set" else fset.name_for(name)) is not None


def is_settings_line(raw: str) -> bool:
    """Whether a jsrc line is one the settings layer applies: `set`, `fset`
    or a setting's short verb."""
    parsed = jsrc_line.split_command(raw)
    return parsed is not None and setcmd.config_owns(parsed[0])


def setting_lines(path: Path) -> int:
    """How many settings lines the jsrc at ``path`` holds; 0 for none or no file."""
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except (OSError, UnicodeError):
        return 0
    return sum(1 for line in lines if is_settings_line(line))


def split(lines: list[str]) -> Split:
    """``lines`` of a jsrc taken apart (`Split`). Each settings line is
    applied in order, as config load applies it, so a later line wins and a
    `$NAME` reads what the lines before it set. A line that does not apply
    stays, so its warning stays too."""
    result = Split()
    layer = _s.seed_defaults()
    stock = _s.package_settings()
    drop: set[int] = set()
    owner: dict[int, str] = {}  # a dropped line -> the setting or entry it names
    with fset.held():
        for index, raw in enumerate(lines):
            expanded = setcmd.expand_line(raw, layer)
            parsed = jsrc_line.split_command(expanded)
            if parsed is not None and parsed[0] in setcmd.LOAD_VERBS:
                result.loads.append((index + 1, raw.strip()))
            if parsed is None or not setcmd.config_owns(parsed[0]):
                found = _commented_setting(raw)
                if found is not None:
                    drop.add(index)
                    owner[index] = found[0]
                    result.moved += 1
                    if found[1] != _s.default_value(found[0]):
                        result.notes[settings_file.commented_out(found[0])] = found
                elif _names_a_setting(raw):
                    drop.add(index)  # a value no setting takes: the copy keeps it
                    result.moved += 1
                continue
            applied = setcmd.apply_config_line(layer, expanded, baseline=stock)
            if applied.error:
                continue
            verb, arg = parsed
            word = jsrc_line.first_word(arg)[0] if verb in ("set", "fset") else verb
            unset = word.startswith("-") and not jsrc_line.first_word(arg)[1]
            word = word.lstrip("-") if unset else word
            if verb == "fset":
                name = fset.name_for(word) or word
                result.entries[name] = settings_file.REMOVE if unset else fset.overrides().get(name, settings_file.REMOVE)
            else:
                spec = _s.spec_for(word) or _s.parent_spec(word)
                child = _s.spec_for(word) is None
                if unset and not child:
                    result.values[spec.key] = settings_file.REMOVE
                else:
                    result.values[spec.key] = _s.get_dotted(layer, spec.path)
                name = spec.key
            result.moved += 1
            drop.add(index)
            owner[index] = name
    # The comment lines right above a line that moves describe it: they go
    # with it, into its note when the settings file gets that setting.
    for index in sorted(drop):
        above, block = index - 1, []
        while above >= 0 and above not in drop and lines[above].strip().startswith("#"):
            block.insert(0, lines[above].strip().lstrip("#").strip())
            drop.add(above)
            above -= 1
        text = " ".join(line for line in block if line)
        written = index in owner and (owner[index] in result.values or owner[index] in result.entries
                                      or settings_file.commented_out(owner[index]) in result.notes)
        if text and written:
            key = settings_file.note_of(owner[index])
            previous = result.notes.get(key, (owner[index], ""))[1]
            result.notes[key] = (owner[index], f"{previous} {text}".strip())
    kept = [line for index, line in enumerate(lines) if index not in drop]
    # No run of blank lines, nor blank lines at either end, is left behind.
    tidy: list[str] = []
    for line in kept:
        if not line.strip() and (not tidy or not tidy[-1].strip()):
            continue
        tidy.append(line)
    while tidy and not tidy[-1].strip():
        tidy.pop()
    result.kept = tidy
    return result


def _layer_settings(files: list[Path]) -> tuple[dict, dict[str, str], list[str]]:
    """What ``files`` give, over the stock settings: the settings, the /fset
    entries and the warnings. The live /fset entries and banner are left as
    they are."""
    settings = _s.seed_defaults()
    banner = msgs.BANNER
    try:
        with fset.held():
            warnings = setting_layers.load_config_files(files, settings)
            entries = fset.overrides()
    finally:
        # A BANNER line speaks the banner as it loads; the live one stays.
        msgs.set_banner(banner)
    return settings, entries, warnings


def _differences(before: tuple[dict, dict[str, str], list[str]],
                 after: tuple[dict, dict[str, str], list[str]]) -> list[str]:
    keys = [spec.key for spec in _s.REGISTRY if _s.knob(before[0], spec.key) != _s.knob(after[0], spec.key)]
    names = sorted(name for name in set(before[1]) | set(after[1]) if before[1].get(name) != after[1].get(name))
    return keys + names


def backup_dir() -> Path:
    """A new directory under `paths.migrate_backup_dir` for this run's copies."""
    stamp = time.strftime("%Y%m%d-%H%M%S")
    root = _paths.migrate_backup_dir()
    found = root / stamp
    number = 1
    while found.exists():
        number += 1
        found = root / f"{stamp}-{number}"
    return found


def _copy_into(backup: Path, path: Path) -> Path:
    """``path`` copied under ``backup`` at its own path, the home's relative to the home."""
    resolved = path.resolve(strict=False)
    try:
        relative = resolved.relative_to(_paths.home().resolve(strict=False))
    except ValueError:
        relative = Path(*resolved.parts[1:])
    copy = backup / relative
    copy.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(path, copy)
    return copy


@dataclass
class Moved:
    """One jsrc migrated: how many lines moved, where to, and its `load` lines."""

    jsrc: Path
    target: Path
    moved: int
    loads: list[tuple[int, str]]


class MigrateError(ValueError):
    pass


def migrate_jsrc(jsrc: Path, backup: Path) -> Moved | None:
    """Move the settings lines of ``jsrc`` into its settings file
    (`target_of`), each file copied under ``backup`` first. None when it has
    no settings line. Raises `MigrateError` when the layer would not load the
    same after the move, with both files as they were, or when the settings
    file is one js cannot use."""
    target = target_of(jsrc)
    text = jsrc.read_text(encoding="utf-8-sig")
    lines = text.splitlines()
    parts = split(lines)
    if not parts.moved and not parts.notes and len(parts.kept) == len(lines):
        return None
    try:
        settings_file.read(target)
    except settings_file.SettingsFileError as exc:
        raise MigrateError(str(exc)) from None
    before = _layer_settings([target, jsrc])
    backup.mkdir(parents=True, exist_ok=True)
    jsrc_copy = _copy_into(backup, jsrc)
    target_copy = _copy_into(backup, target) if target.exists() else None
    kept = parts.kept or [JSRC_HEADER.format(target=target.name)]
    try:
        settings_file.update(target, {**parts.values, **parts.entries}, parts.notes)
        settings_file.write_text(jsrc, "\n".join(kept) + "\n")
        after = _layer_settings([target, jsrc])
        changed = _differences(before, after)
        if changed:
            raise MigrateError(msgs.MIGRATE_WOULD_CHANGE.said(path=settings_file.shown(jsrc), keys=", ".join(changed)))
    except BaseException:
        shutil.copy2(jsrc_copy, jsrc)
        if target_copy is not None:
            shutil.copy2(target_copy, target)
        else:
            target.unlink(missing_ok=True)
        raise
    return Moved(jsrc, target, parts.moved, parts.loads)


def jsrc_files(cwd: Path | None = None) -> list[Path]:
    """Every jsrc a run here reads, presets included: the home's, then each
    project `.js/` from the root down to ``cwd``."""
    directories = ([_paths.home()] if _paths.uses_home(cwd) else []) + list(_paths.project_dirs(cwd))
    found: list[Path] = []
    for directory in directories:
        candidates = [directory / "jsrc", directory / "jsrc.local",
                      *sorted(directory.glob("jsrc.*"))]
        found.extend(path for path in dict.fromkeys(candidates)
                     if path.is_file() and not path.name.endswith((".tmp", "~")))
    return found


def say_moved(moved: Moved, backup: Path) -> None:
    msgs.say(msgs.MIGRATE_MOVED, path=settings_file.shown(moved.jsrc),
             count=msgs.plural(moved.moved, "settings line"), target=settings_file.shown(moved.target),
             backup=settings_file.shown(backup))
    for lineno, line in moved.loads:
        msgs.say(msgs.MIGRATE_LOAD_KEPT, location=f"{settings_file.shown(moved.jsrc)}:{lineno}", line=line)


def _flatten_toml(data: dict, prefix: str = "") -> list[tuple[str, str]]:
    """Flatten a nested TOML dict into (dotted_key, scalar_str) set-line pairs.
    Tables recurse; lists / arrays-of-tables become a JSON value."""
    out: list[tuple[str, str]] = []
    for key, value in data.items():
        dotted = f"{prefix}{key}"
        if isinstance(value, dict):
            out.extend(_flatten_toml(value, prefix=f"{dotted}."))
        elif isinstance(value, bool):
            out.append((dotted, "on" if value else "off"))
        elif isinstance(value, (list, tuple)):
            out.append((dotted, json.dumps(value)))
        else:
            out.append((dotted, str(value)))
    return out


def _migrate_toml() -> int | None:
    """A legacy config.toml into the home's settings.json; None when there
    is no config.toml."""
    import tomllib

    legacy = _paths.legacy_global_config_file()
    target = _paths.global_settings_file()
    if not legacy.exists():
        return None
    if target.exists():
        msgs.warn(msgs.MIGRATE_TARGET_EXISTS, path=target)
        return 1
    with legacy.open("rb") as fp:
        data = tomllib.load(fp)
    lines = []
    deleted = []
    for key, value in _flatten_toml(data):
        if rename.is_deleted(key):
            deleted.append(key)
            continue
        new = rename.renamed_key(key) or key
        verb = "fset" if rename.is_fset(new) else "set"
        lines.append(f"{verb} {new} {setting_values.jsrc_text(new, rename.renamed_value(key, str(value)))}")
    parts = split(lines)
    settings_file.update(target, {**parts.values, **parts.entries})
    msgs.say(msgs.MIGRATE_WROTE, path=target, legacy=legacy)
    for key in deleted:
        msgs.warn(msgs.MIGRATE_DELETED, key=key)
    return 1 if deleted else 0


def run_migrate_config() -> int:
    """One-shot: each jsrc a run here reads has its settings lines moved into
    its settings file, and a legacy config.toml becomes the home's
    settings.json; then exit."""
    status = _migrate_toml() or 0
    backup = backup_dir()
    moved_any = False
    for jsrc in jsrc_files():
        try:
            moved = migrate_jsrc(jsrc, backup)
        except MigrateError as exc:
            msgs.warn(msgs.MIGRATE_FAILED, error=str(exc))
            status = 1
            continue
        if moved is not None:
            say_moved(moved, backup)
            moved_any = True
    if not moved_any and status == 0:
        msgs.say(msgs.MIGRATE_NOTHING)
    return status
