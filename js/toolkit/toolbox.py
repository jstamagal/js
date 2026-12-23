"""A toolbox that outlives the session, so tools get polished instead of rewritten.

The kernel gives an agent tools for one session. This gives it tools forever:
qwen writes `parse_nginx_log` on Monday, fable finds the timezone bug on Tuesday
and saves a revision, and the next session starts with the fixed version already
loadable. Three properties make that a toolbox rather than a directory of
scripts.

PROVENANCE. Every tool carries who wrote each revision and why, as one
machine-readable comment line at the top of the file. "fable refined this" is
only useful if the next model can see what fable was fixing. The header is
parsed and regenerated, never hand-edited.

HISTORY. `save` never overwrites. It archives revision N to `.history/name.rN.py`
and writes N+1. A model that "improves" a working tool into a broken one is one
`restore` away from the version that worked. `restore` itself writes the old body
as a NEW revision, so history is append-only and nothing is ever lost.

ISOLATION. Every tool file is exec'd on its own inside the kernel with its own
try/except. A toolbox an agent writes to unsupervised will contain a broken file
eventually; that must cost one tool, not the whole box.

WHERE. A save of a name that exists revises the tool of that name the session
loads, where it lives. A new name is local unless the save says `global`: it
goes to the project the session is in, into that project's own `.js/bin`
when the owner made one, otherwise onto the project's shelf in the home `bin/`,
`<home>/bin/.shelves/<project path hash>/`; a linked git worktree uses its
repository's shelf. `scope=local` makes a
local copy of an existing name on purpose. `global` saves go flat at the top of
the home `bin/`. A session reads
the global tools, then its own shelf, then each project `.js/bin` from the
root down, nearer winning; another project's shelf is never read. A session
whose project is the user's home directory has the top of the home `bin/` as
its shelf. Under isolation nothing in the home is read or written: a local save
goes to the nearest project `.js/bin`, else the border's, and a `global`
save is refused.

JAIL. Under `js -C DIR` a save or a restore writes only where the jail's own
tools could (a project `.js/` that was there at the start is read-only to
them), else the jail's own toolbox,
`<home>/bin/.jails/<DIR hash>/`, which js writes for it as it writes its chat.
That toolbox is read last, by runs jailed at the same DIR and by no other, so
what a jailed agent saves is never exec'd outside a jail and never replaces
a tool another session loads. A `global` save is refused, a save of a name
that lives outside the jail makes the jail's own copy, and a restore of one
is refused.

This module sits ON TOP of `python_kernel`. It imports it to reach the live
session; the kernel never imports this. Remove `toolbox` from an agent's surface
and the kernel is unaffected.
"""

from __future__ import annotations

import ast
import builtins
import hashlib
import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .. import jail as _jail, messages as msgs, paths as _paths
from . import python_kernel
from .core import Tool, ToolContext, ToolOutput
from .descriptions import load_description
from .presentation import Presentation
from .python_kernel_bridge import ask
from .python_kernel_client import external_names
from .sanitize import int_or_default, text_or_default

_HEADER = re.compile(r"^#\s*js-toolbox:\s*(\{.*?\})\s*$", re.MULTILINE)
_SAFE_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_REVISION_SUFFIX = re.compile(r"\.r(\d+)\.py$")

ACTIONS = ("list", "save", "load", "history", "restore")

_BUILTIN_NAMES = frozenset(dir(builtins))


# Labels a listing shows: a tool flat in the home `bin/`, one on this project's
# shelf inside it, one in a project `.js/bin`, and one a jailed run saved.
GLOBAL = "global"
SHELF = "shelf"
PROJECT = "project"
JAIL = "jail"

# The `scope` a save takes: `local` is the project the session is in, `global`
# the top of the home `bin/`. Without one, a save revises the tool of that name
# this session loads, wherever it lives, and a new name is local.
SCOPES = ("local", "global")


@dataclass(frozen=True)
class Layer:
    label: str
    directory: Path


def shelf_dir(cwd: Path) -> Path:
    """The shelf keyed by the project's canonical path, shared by its worktrees."""
    namespace = _paths.project_namespace(Path(cwd))
    namespace = _paths.worktree_repository(namespace) or namespace
    if namespace == _paths.user_home().resolve(strict=False):
        return _paths.global_toolbox_dir()
    identity = hashlib.sha256(bytes(namespace)).hexdigest()
    return _paths.global_toolbox_dir() / ".shelves" / identity


def jail_layer() -> Layer | None:
    """The toolbox of the jail this run is in (`js -C DIR`), keyed by DIR;
    None outside a jail."""
    active = _jail.active()
    if active is None:
        return None
    identity = hashlib.sha256(bytes(active.root)).hexdigest()
    return Layer(JAIL, _paths.global_toolbox_dir() / ".jails" / identity)


def _jail_writes(layer: Layer) -> bool:
    """Whether a run may write ``layer``: any layer outside a jail; in one,
    the jail's own toolbox and a directory the jail lets tools write (a
    project `.js/` that was there when the jail was entered is read-only)."""
    active = _jail.active()
    if active is None or layer.label == JAIL:
        return True
    try:
        active.confine(layer.directory, write=True)
    except _jail.JailError:
        return False
    return True


def layers(cwd: Path) -> tuple[Layer, ...]:
    """What a session in ``cwd`` reads, lowest first: the home `bin/`'s own
    tools, this project's shelf in it, then each project `.js/bin` from the
    root down to ``cwd``, then under `js -C` the jail's own toolbox. A nearer
    one wins on a name clash. Under isolation only the project ones and the
    jail's."""
    found: list[Layer] = []
    if _paths.uses_home(Path(cwd)):
        found.append(Layer(GLOBAL, _paths.global_toolbox_dir()))
        shelf = shelf_dir(cwd)
        if shelf != found[0].directory:
            found.append(Layer(SHELF, shelf))
    found.extend(Layer(PROJECT, directory / _paths.BIN_REL) for directory in _paths.project_dirs(Path(cwd)))
    jailed = jail_layer()
    if jailed is not None:
        found.append(jailed)
    return tuple(found)


def save_layer(cwd: Path, scope: str = "", name: str = "") -> Layer | str:
    """Where a save in ``cwd`` writes, or the ERROR saying why it cannot.

    `global` is the top of the home `bin/`. `local` is the nearest project
    `.js/bin` that exists, else this project's shelf in the home `bin/`;
    under isolation, where the home is not read, the border's `.js/bin`.
    No scope revises the tool called ``name`` that ``cwd`` loads, in the
    layer it lives in, and is `local` for a name that does not exist yet.
    Under `js -C` a save that would land outside the jail goes to the jail's
    own toolbox instead (`jail_layer`), and `global` is refused."""
    jailed = jail_layer()
    if jailed is not None and scope == "global":
        return (f"ERROR: this run is jailed (js -C {_jail.active().root}), so it has no global toolbox; "
                "save without scope to keep the tool in the jail's own")
    chosen = _save_layer(Path(cwd), scope, name)
    if jailed is not None and not isinstance(chosen, str) and not _jail_writes(chosen):
        return jailed
    return chosen


def _save_layer(cwd: Path, scope: str, name: str) -> Layer | str:
    if not scope:
        found = _tool_file(cwd, name)
        if found is not None:
            return found[0]
        scope = "local"
    home_read = _paths.uses_home(cwd)
    if scope == "global":
        if not home_read:
            return (f"ERROR: {cwd} is isolated from the home, so it has no global toolbox; "
                    "save without scope to keep the tool in this project")
        return Layer(GLOBAL, _paths.global_toolbox_dir())
    owned = [directory / _paths.BIN_REL for directory in _paths.project_dirs(cwd)
             if (directory / _paths.BIN_REL).is_dir()]
    if owned:
        return Layer(PROJECT, owned[-1])
    if home_read:
        shelf = shelf_dir(cwd)
        return Layer(GLOBAL if shelf == _paths.global_toolbox_dir() else SHELF, shelf)
    border = _paths.isolation(cwd)
    return Layer(PROJECT, border.layer / _paths.BIN_REL)


_EXAMPLES = Path(__file__).with_name("toolbox_examples")


def seed_examples(cwd: Path) -> list[str]:
    """Copy the shipped example tools into the global toolbox, once each.

    A fresh box lists nothing, which reads as a broken tool rather than an empty
    one. The copy lands in the same global directory `save` writes to; after that
    the file belongs to the owner. It is never overwritten — editing it, or
    deleting it, is not undone by the next run or by a reinstall: `.seeded` there
    names the examples that had their turn. A run isolated from the home seeds
    nothing.
    """
    if not _paths.uses_home(Path(cwd)):
        return []
    global_dir = _paths.global_toolbox_dir()
    record = global_dir / ".seeded"
    try:
        done = record.read_text(encoding="utf-8").split()
    except OSError:
        done = []
    seeded: list[str] = []
    for path in sorted(_EXAMPLES.glob("*.py")):
        if path.stem in done:
            continue
        target = global_dir / path.name
        try:
            global_dir.mkdir(parents=True, exist_ok=True)
            if not target.exists():
                target.write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
                seeded.append(path.stem)
            with record.open("a", encoding="utf-8") as names:
                names.write(path.stem + "\n")
        except OSError:
            continue
    return seeded


def _history_model(entry: dict) -> str:
    model = entry.get("model")
    return model if isinstance(model, str) and model else "unknown"


@dataclass
class ToolRecord:
    name: str
    path: Path
    scope: str                      # GLOBAL, SHELF, PROJECT or JAIL
    revision: int = 1
    history: list[dict] = field(default_factory=list)
    text: str = ""                  # the whole file
    error: str = ""

    @property
    def authors(self) -> list[str]:
        seen: list[str] = []
        for entry in self.history:
            who = _history_model(entry)
            if who not in seen:
                seen.append(who)
        return seen

    def summary(self) -> str:
        chain = " -> ".join(self.authors) or "unknown"
        line = f"{self.name} r{self.revision} [{self.scope}] {chain}"
        return line + (f"  BROKEN: {self.error}" if self.error else "")


def _parse_header(text: str) -> tuple[int, list[dict]]:
    """The revision and the history a tool file's header records."""
    match = _HEADER.search(text)
    try:
        meta = json.loads(match.group(1)) if match else {}
    except json.JSONDecodeError:
        meta = {}
    history = meta.get("history")
    return (int_or_default(meta.get("revision"), 1, minimum=1),
            [entry for entry in history if isinstance(entry, dict)] if isinstance(history, list) else [])


def _render_header(meta: dict) -> str:
    return "# js-toolbox: " + json.dumps(meta, separators=(",", ":"), sort_keys=True)


def discover(cwd: Path) -> dict[str, ToolRecord]:
    """Index every tool file. A file that will not parse is recorded, never raised."""
    return _discover_layers(layers(cwd))


def _discover_layers(visible: tuple[Layer, ...]) -> dict[str, ToolRecord]:
    # A nearer layer overwrites by ordering.
    return {path.stem: _read_record(layer, path)
            for layer in visible
            for path in sorted(layer.directory.glob("*.py")) if _SAFE_NAME.match(path.stem)}


def _read_record(layer: Layer, path: Path) -> ToolRecord:
    record = ToolRecord(path.stem, path, layer.label)
    try:
        record.text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        record.error = f"unreadable: {exc}"
        return record
    record.revision, record.history = _parse_header(record.text)
    try:
        ast.parse(record.text, filename=str(path))
    except SyntaxError as exc:
        record.error = f"syntax error line {exc.lineno}: {exc.msg}"
    return record


def _tool_file(cwd: Path, name: str, scope: str = "") -> tuple[Layer, Path] | None:
    """The file ``cwd`` loads the tool ``name`` from, and its layer. With a
    ``scope``, the copy there when that scope has one: a nearer copy hides it."""
    if not _SAFE_NAME.match(name):
        return None
    found = [(layer, path) for layer in reversed(layers(cwd))
             if (path := layer.directory / f"{name}.py").exists()]
    scoped = [copy for copy in found if scope and (copy[0].label == GLOBAL) == (scope == "global")]
    return next(iter(scoped or found), None)


def describe(cwd: Path) -> str:
    """The listing the model reads to know what it already has."""
    records = discover(cwd)
    if not records:
        return "TOOLBOX (empty)"
    lines = [record.summary() for record in sorted(records.values(), key=lambda r: r.name)]
    return "TOOLBOX\n" + "\n".join(lines)


def _archived_revisions(path: Path) -> list[int]:
    """The revisions of the tool at ``path`` kept in its directory's .history."""
    return sorted(
        int(match.group(1))
        for kept in (path.parent / ".history").glob(f"{path.stem}.r*.py")
        if (match := _REVISION_SUFFIX.search(kept.name))
    )


def write_revision(
    cwd: Path,
    name: str,
    body: str,
    *,
    model: str = "",
    note: str = "",
    scope: str = "",
    stamp: float | None = None,
    layer: Layer | None = None,
) -> str:
    """Promote a body to disk as revision N+1, archiving revision N first.
    It goes to ``layer``, else to where ``scope`` saves ``name`` from ``cwd``."""
    if not _SAFE_NAME.match(name):
        return f"ERROR: {name!r} is not a valid tool name"
    body = body.strip()
    if not body:
        return f"ERROR: no source for {name!r}"
    try:
        tree = ast.parse(body)
    except SyntaxError as exc:
        return f"ERROR: {name!r} does not parse: line {exc.lineno}: {exc.msg}"
    definitions = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
    if not any(isinstance(node, definitions) and node.name == name for node in tree.body):
        return f"ERROR: source must define a top-level function or class named {name!r}"

    if layer is None:
        resolved = save_layer(cwd, scope, name)
        if isinstance(resolved, str):
            return resolved
        layer = resolved
    if not _jail_writes(layer):
        return (f"ERROR: {layer.directory} is outside the jail (js -C {_jail.active().root}), "
                "so this run cannot save there")
    directory, label = layer.directory, layer.label
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return f"ERROR: could not create {directory}: {exc}"
    target = directory / f"{name}.py"

    # Read the file we are about to write, not discover()'s view of it. discover()
    # lets a nearer layer shadow a lower one by name, so its record for a name
    # saved global while a local copy exists is the local one. Each layer keeps
    # its own revisions and .history; a `scope=local` save of a global tool's name starts
    # a local copy that shadows it in this project, and a global save over a
    # shadowed name refines the global file.
    archived = _archived_revisions(target)
    revision = max(archived, default=0) + 1
    history: list[dict] = []
    previous = ""
    if target.is_file():
        try:
            previous = target.read_text(encoding="utf-8")
        except OSError as exc:
            return f"ERROR: could not read {target}: {exc}"
    if previous:
        prior, history = _parse_header(previous)
        revision = max(revision, prior + 1)
        archive = directory / ".history" / f"{name}.r{prior}.py"
        try:
            archive.parent.mkdir(parents=True, exist_ok=True)
            with archive.open("x", encoding="utf-8") as saved:
                saved.write(previous)
        except OSError as exc:
            return f"ERROR: could not archive revision {prior}: {exc}"

    when = time.strftime("%Y-%m-%d", time.localtime(stamp if stamp is not None else time.time()))
    history.append({"revision": revision, "model": model or "unknown",
                    "date": when, "note": note})
    meta = {"name": name, "revision": revision, "history": history}
    try:
        target.write_text(_render_header(meta) + "\n\n" + body.rstrip() + "\n", encoding="utf-8")
    except OSError as exc:
        return f"ERROR: could not write {target}: {exc}"

    verb = "saved" if revision == 1 else "refined"
    chain = " -> ".join(_history_model(entry) for entry in history)
    return f"{verb} {name} r{revision} [{label}] {target}\nauthors: {chain}"


def history_of(cwd: Path, name: str, scope: str = "") -> str:
    found = _tool_file(cwd, name, scope)
    if found is None:
        return f"ERROR: no tool named {name!r}"
    record = _read_record(*found)
    lines = [f"{record.name} r{record.revision} [{record.scope}] {record.path}"]
    for entry in record.history:
        note = entry.get("note") or "(no note)"
        lines.append(f"  r{entry.get('revision', '?')} {entry.get('date', '?')} "
                     f"{entry.get('model', 'unknown')}: {note}")
    archived = _archived_revisions(record.path)
    lines.append("  restorable: " + (", ".join(f"r{n}" for n in archived) or "none"))
    return "\n".join(lines)


def restore(cwd: Path, name: str, revision: int, *, scope: str = "", model: str = "") -> str:
    """Roll back by writing the archived body as a NEW revision. Append-only."""
    found = _tool_file(cwd, name, scope)
    if found is None:
        return f"ERROR: no tool named {name!r}"
    layer, path = found
    if not _jail_writes(layer):
        return (f"ERROR: {name} [{layer.label}] lives outside the jail (js -C {_jail.active().root}), "
                "so this run cannot change it; a save of that name makes the jail's own copy")
    archive = path.parent / ".history" / f"{name}.r{revision}.py"
    if not archive.is_file():
        available = _archived_revisions(path)
        have = ", ".join(f"r{n}" for n in available) or "none"
        return f"ERROR: no revision {revision} of {name!r}; restorable: {have}"
    try:
        text = archive.read_text(encoding="utf-8")
    except OSError as exc:
        return f"ERROR: could not read {archive}: {exc}"
    body = _HEADER.sub("", text).strip()
    return write_revision(cwd, name, body, model=model or "restore",
                          note=f"rolled back to r{revision}", layer=layer)


def unbound_names(source: str) -> list[str]:
    """Names a file body reads that nothing in the body defines.

    The save-time lint. A name the definition reads but the file does not carry —
    a session constant, a client built in an earlier cell — is a NameError the
    next time a session loads the tool, so `save` refuses instead of writing the
    file and warning about it afterwards. Builtins are not free names; imports,
    definitions, arguments and assignments in the body bind theirs. An
    already-saved tool is not a free name to the caller of this function: every
    tool file execs into one namespace at load, so callers filter those out.
    """
    return [name for name in external_names(source) if name not in _BUILTIN_NAMES]


def source_from_kernel(session: Any, name: str) -> tuple[str, list[str]]:
    """The live definition ``name`` and the imports it needs to run alone, from
    the KERNEL process where it lives (`python_kernel_client.export`)."""
    found = python_kernel.run_cell(session, "", timeout=30, store_history=False,
                                   ask=ask("export", name)).answer
    return (found["source"].strip(), found["imports"]) if found else ("", [])


def load_into_kernel(session: Any, records: dict[str, ToolRecord]) -> tuple[list[str], list[str]]:
    """Exec every healthy tool file into the kernel in one round trip
    (`python_kernel_client.load`). (loaded names, problem lines)."""
    problems = [f"{name}: {record.error}" for name, record in sorted(records.items()) if record.error]
    files = [(name, str(record.path), record.text)
             for name, record in sorted(records.items()) if not record.error]
    if not files:
        return [], problems
    result = python_kernel.run_cell(session, "", timeout=120, store_history=False, ask=ask("load", files))
    if result.answer is None:
        return [], [*problems, f"load failed: {result.error.strip() or 'no report from the kernel'}"]
    return result.answer["loaded"], problems + result.answer["problems"]


# --------------------------------------------------------------------------
# The tool
# --------------------------------------------------------------------------


def _busy_refusal(session: Any, verb: str) -> str:
    """The ERROR for a `load` or `save` that would queue behind a running cell.

    Both run a cell of their own; behind the agent's cell it would wait out that
    cell, and on its timeout the interrupt would stop the agent's cell instead."""
    live = python_kernel.busy_handle(session)
    if live is not None:
        # It may have ended since the last call read its output.
        python_kernel.collect_until(session, live, time.monotonic() + 0.02)
        live = python_kernel.busy_handle(session)
    if live is None:
        return ""
    return (f"ERROR: kernel cell {live.id} is still running ({live.first_line()}); "
            f"toolbox {verb} runs in the kernel and needs it idle. Wait for that cell "
            "or interrupt it with the kernel tool, then call again.\n"
            f"HANDLE {live.id} RUNNING")


def _shown(context: ToolContext, level: str, report: str, style: str = "") -> str | ToolOutput:
    """``report`` drawn for the operator, and as the model gets it."""
    python_kernel.render_event(context, level, report,
                               style=style or ("COLOR_ERROR" if report.startswith("ERROR") else "COLOR_OK"))
    return python_kernel.cap_for_model(report, context)


def toolbox(
    action: str = "list",
    name: str = "",
    note: str = "",
    scope: str = "",
    revision: int = 0,
    source: str = "",
    verbosity: str = "",
    context: ToolContext | None = None,
) -> str | ToolOutput:
    if context is None:
        return "ERROR: missing ToolContext"
    verb = text_or_default(action, "list").strip().lower()
    name = text_or_default(name).strip()
    scope = text_or_default(scope).strip().lower()
    # The call's own verbosity; each render resolves it as it is drawn.
    level = text_or_default(verbosity)
    cwd = Path(context.cwd)

    if verb not in ACTIONS:
        return f"ERROR: action must be one of {', '.join(ACTIONS)}"
    if scope and scope not in SCOPES:
        return f"ERROR: scope must be one of {', '.join(SCOPES)}"
    if verb in ("save", "history", "restore") and not name:
        return f"ERROR: {verb} needs a tool name"

    # Both actions that show the box seed it first, so a fresh install lists the
    # shipped example instead of nothing.
    if context.toolbox_seed_examples and verb in ("list", "load"):
        seed_examples(cwd)

    if verb == "list":
        return _shown(context, level, describe(cwd), "COLOR_ACCENT")
    if verb == "history":
        return _shown(context, level, history_of(cwd, name, scope), "COLOR_ACCENT")
    if verb == "restore":
        target = int_or_default(revision, 0, minimum=1)
        if target == 0:
            return "ERROR: restore needs revision=<n>; call history first to see what exists"
        return _shown(context, level, restore(cwd, name, target, scope=scope, model=context.model or "unknown"))
    if verb == "save":
        return _save(context, level, cwd, name, text_or_default(note), scope, text_or_default(source))
    return _load(context, level, cwd)


def _save(context: ToolContext, level: str, cwd: Path, name: str, note: str, scope: str,
          body: str) -> str | ToolOutput:
    """Save ``body``, or with none the definition ``name`` in the live kernel."""
    hoisted = ""
    if not body.strip():
        session, problem, started = python_kernel.get_session(context)
        if session is None:
            return (f'{problem}\nWithout a kernel, save needs the definition passed explicitly in `source`.')
        if started and session.replaced:
            return (f'ERROR: no source found for {name!r}. {python_kernel.started_note(session)}. '
                    'Define it in the kernel first, or pass the definition in `source`.')
        busy = _busy_refusal(session, "save")
        if busy:
            return _shown(context, level, busy)
        body, imports = source_from_kernel(session, name)
        if not body:
            return (f'ERROR: no source found for {name!r}. Define it in the kernel first, or pass the definition in `source`.')
        if imports:
            body = "\n".join(imports) + "\n\n" + body
            hoisted = "\nhoisted into the file: " + "; ".join(imports)
    destination = save_layer(cwd, scope, name)
    if isinstance(destination, str):
        return _shown(context, level, destination)
    missing = unbound_names(body) if context.toolbox_require_bound_names else []
    if missing:
        # A saved sibling is carried: load execs every tool file into one
        # namespace and retries a file whose module level needs one not yet
        # loaded, so a call to another tool resolves there. `tools`, the js
        # tool bridge, is bound in every kernel that namespace lives in.
        # A tool can load from the directory that owns its layer, where
        # narrower layers from the caller's directory may be absent.
        visible = layers(cwd)
        destination_layers = visible[:visible.index(destination) + 1] if destination in visible else ()
        reachable = _discover_layers(destination_layers)
        provided = {key for key, record in reachable.items() if key != name and not record.error}
        missing = [free for free in missing if free != "tools" and free not in provided]
    if missing:
        return _shown(context, level, (
            f'ERROR: {name!r} uses ' + ", ".join(missing)
            + ', which the file would not carry: a later session that loads it would NameError. Save them as their own tools, inline them into this definition, or pass the whole definition in `source`.'
        ))
    report = write_revision(cwd, name, body, model=context.model or "unknown", note=note, layer=destination)
    return _shown(context, level, report + hoisted)


def _load(context: ToolContext, level: str, cwd: Path) -> str | ToolOutput:
    session, problem, started_now = python_kernel.get_session(context)
    if session is None:
        return _shown(context, level, problem)
    if started_now:
        python_kernel.render_entry(context, level, msgs.KERNEL_STARTED.body_runs(cwd=session.cwd),
                             verbose_only=True)
    busy = _busy_refusal(session, "load")
    if busy:
        return _shown(context, level, busy)
    records = discover(cwd)
    loaded, problems = load_into_kernel(session, records)
    if loaded:
        python_kernel.refresh_namespace(session)
    lines: list[str] = [python_kernel.started_note(session)] if started_now else []
    if loaded:
        lines.append("TOOLBOX loaded " + ", ".join(records[item].summary() for item in loaded))
    else:
        lines.append("TOOLBOX loaded nothing" + (" (the toolbox is empty)" if not records else ""))
    lines.extend(f"TOOLBOX BROKEN {problem}" for problem in problems)
    if session.namespace:
        lines.append("NAMESPACE " + ", ".join(sorted(session.namespace)))
    for line in lines:
        python_kernel.render_event(context, level, line,
                             style="COLOR_ERROR" if "BROKEN" in line else "COLOR_OK")
    return python_kernel.cap_for_model("\n".join(lines), context)


def tools() -> tuple[Tool, ...]:
    return (
        Tool(
            "toolbox",
            load_description("toolbox"),
            toolbox,
            {
                "action": {"type": "string", "enum": list(ACTIONS)},
                "name": {"type": "string"},
                "note": {"type": "string"},
                "scope": {"type": "string", "enum": list(SCOPES)},
                "revision": {"type": "integer"},
                "source": {"type": "string"},
                "verbosity": {"type": "string", "enum": list(python_kernel.VERBOSITY_LEVELS)},
            },
            required=("action",),
            presentation=Presentation(key=("source",), body="source", lexer="python", kind="command"),
        ),
    )
