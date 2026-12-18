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
from .core import Tool, ToolContext
from .descriptions import load_description
from .presentation import Presentation
from .python_kernel_client import external_names
from .sanitize import int_or_default, text_or_default

_HEADER = re.compile(r"^#\s*js-toolbox:\s*(\{.*?\})\s*$", re.MULTILINE)
_SAFE_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_REVISION_SUFFIX = re.compile(r"\.r(\d+)\.py$")

ACTIONS = ("list", "save", "load", "history", "restore")

_BUILTIN_NAMES = frozenset(dir(builtins))

# Recovers a definition's source from the KERNEL process, where it lives, AND
# works out what it needs from the surrounding namespace to still run tomorrow.
#
# The second half is not a nicety. A function saved bare is a function that
# NameErrors on load: `summarise` used `statistics.fmean`, `statistics` was
# imported in a different cell, the saved file had no import, and the tool was
# broken the moment the session that wrote it ended. So the probe resolves every
# free name against the live namespace: importable objects become lines prepended to
# the saved body. Whatever stays unbound in that body is what `save` refuses on
# (see `unbound_names`), because a name the file does not carry is a NameError
# waiting for the next session that loads it.
#
# `inspect.getsource` covers cells IPython registered with linecache and files a
# previous `load` exec'd. For interactive classes the kernel records the cell
# and source span when the class statement runs.
_SOURCE_PROBE = """
def __js_src(target_name):
    import ast, builtins, inspect, json, sys, textwrap
    from js_tools import external_names

    def _body():
        target = globals().get(target_name)
        if target_name in globals():
            kernel_client = sys.modules.get('js_tools')
            if inspect.isclass(target) and kernel_client is not None:
                source = kernel_client.class_sources.source(target)
                if source:
                    return source
            def owns_definition(wrapper):
                if not inspect.isfunction(wrapper):
                    return False
                # A raw exec can borrow an older definition's __wrapped__.
                inspect.findsource(wrapper.__code__)
                # A top-level definition stays authoritative when rebound.
                return wrapper.__code__.co_qualname == wrapper.__code__.co_name
            try:
                definition = inspect.unwrap(target, stop=owns_definition)
                subject = definition.__code__ if inspect.isfunction(definition) else definition
                return textwrap.dedent(inspect.getsource(subject))
            except (OSError, TypeError, ValueError):
                return ''
        history = globals().get('In')
        if isinstance(history, list):
            wanted = ('def ' + target_name, 'class ' + target_name)
            for cell in reversed(history):
                if not isinstance(cell, str) or not any(w in cell for w in wanted):
                    continue
                try:
                    tree = ast.parse(cell)
                except SyntaxError:
                    continue
                for node in tree.body:
                    kinds = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
                    if isinstance(node, kinds) and node.name == target_name:
                        start = min([node.lineno] + [d.lineno for d in node.decorator_list])
                        return ''.join(cell.splitlines(keepends=True)[start - 1:node.end_lineno])
        return ''

    def _from_imports(names):
        # A public re-export can live under a different name in its defining module.
        found = {}
        history = globals().get('In')
        if not isinstance(history, list):
            return found
        for cell in reversed(history):
            if not names:
                break
            if not isinstance(cell, str) or 'import' not in cell:
                continue
            try:
                statements = ast.parse(cell).body
            except SyntaxError:
                continue
            for node in reversed(statements):
                if not isinstance(node, ast.ImportFrom) or node.level or node.module == '__main__':
                    continue
                owner = sys.modules.get(node.module)
                if owner is None:
                    continue
                for alias in node.names:
                    name = alias.asname or alias.name
                    if name in names and vars(owner).get(alias.name, missing) is globals()[name]:
                        found[name] = 'from ' + node.module + ' import ' + ast.unparse(alias)
                        names.remove(name)
        return found

    source = _body()
    missing = object()
    names = [name for name in external_names(source) if name in globals()
             and globals()[name] is not vars(builtins).get(name, missing)]
    recorded = _from_imports(set(names))
    imports = []
    for name in names:
        if name in recorded:
            imports.append(recorded[name])
            continue
        value = globals()[name]
        if inspect.ismodule(value):
            exported = value.__name__
            statement = 'import ' + exported
        elif inspect.isclass(value) or inspect.isroutine(value):
            module = getattr(value, '__module__', None)
            exported = getattr(value, '__name__', '')
            owner = sys.modules.get(module)
            if module == '__main__' or owner is None or vars(owner).get(exported) is not value:
                continue
            # A loaded tool's imports are outside In. Prefer the public package
            # re-export when it carries the same object as the defining module.
            parent = module.rpartition('.')[0]
            while parent:
                package = sys.modules.get(parent)
                if package is not None and vars(package).get(exported) is value:
                    module = parent
                parent = parent.rpartition('.')[0]
            statement = 'from ' + module + ' import ' + exported
        else:
            continue
        imports.append(statement + ('' if exported == name else ' as ' + name))
    return json.dumps({'source': source, 'imports': imports})
print('__JS_SRC__' + __js_src(%(name)r))
del __js_src
"""

# One round trip, per-file isolation preserved: the loop lives in the kernel so
# a tool whose module-level code raises costs exactly that tool.
# Every file execs into the same globals, so a tool may call a sibling. A file
# whose module level needs one that has not loaded yet fails with NameError on
# the first pass and is retried once the rest are in — the tool's own name never
# decides whether it loads.
_LOAD_PROBE = """
def __js_load(payload):
    import json
    from js_tools import class_sources
    loaded, problems = [], []
    remaining = list(json.loads(payload))
    while remaining:
        failed = []
        for item_name, item_path, item_source in remaining:
            try:
                exec(class_sources.compile(item_source, item_path), globals())
            except NameError as exc:
                failed.append((item_name, item_path, item_source, str(exc)))
                continue
            except BaseException as exc:
                problems.append(item_name + ': ' + type(exc).__name__ + ': ' + str(exc))
                continue
            loaded.append(item_name)
        if len(failed) == len(remaining):
            # A whole round with nothing loaded: no sibling is coming, so these
            # NameErrors are the tool's own.
            for item_name, item_path, item_source, message in failed:
                problems.append(item_name + ': NameError: ' + message)
            break
        remaining = [(name, path, source) for name, path, source, _ in failed]
    return json.dumps({'loaded': loaded, 'problems': problems})
print('__JS_LOAD__' + __js_load(%(payload)r))
del __js_load
"""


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


def toolbox_dirs(cwd: Path) -> tuple[Path, ...]:
    return tuple(layer.directory for layer in layers(cwd))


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
        record = discover(cwd).get(name) if name else None
        if record is not None:
            return Layer(record.scope, record.path.parent)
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
    deleting it, is not undone by the next run or by a reinstall. A run isolated
    from the home seeds nothing.
    """
    if not _EXAMPLES.is_dir() or not _paths.uses_home(Path(cwd)):
        return []
    global_dir = _paths.global_toolbox_dir()
    seeded: list[str] = []
    for path in sorted(_EXAMPLES.glob("*.py")):
        target = global_dir / path.name
        if target.exists():
            continue
        try:
            global_dir.mkdir(parents=True, exist_ok=True)
            target.write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
        except OSError:
            continue
        seeded.append(path.stem)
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


def _parse_header(text: str) -> dict:
    match = _HEADER.search(text)
    if not match:
        return {}
    try:
        loaded = json.loads(match.group(1))
    except json.JSONDecodeError:
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _render_header(meta: dict) -> str:
    return "# js-toolbox: " + json.dumps(meta, separators=(",", ":"), sort_keys=True)


def discover(cwd: Path) -> dict[str, ToolRecord]:
    """Index every tool file. A file that will not parse is recorded, never raised."""
    return _discover_layers(layers(cwd))


def _discover_layers(visible: tuple[Layer, ...]) -> dict[str, ToolRecord]:
    found: dict[str, ToolRecord] = {}
    for layer in visible:
        directory, scope = layer.directory, layer.label
        if not directory.is_dir():
            continue
        for path in sorted(directory.glob("*.py")):
            name = path.stem
            if not _SAFE_NAME.match(name):
                continue
            record = ToolRecord(name=name, path=path, scope=scope)
            try:
                text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                record.error = f"unreadable: {exc}"
                found[name] = record
                continue
            meta = _parse_header(text)
            record.revision = int_or_default(meta.get("revision"), 1, minimum=1)
            raw_history = meta.get("history")
            record.history = (
                [entry for entry in raw_history if isinstance(entry, dict)]
                if isinstance(raw_history, list) else []
            )
            try:
                ast.parse(text, filename=str(path))
            except SyntaxError as exc:
                record.error = f"syntax error line {exc.lineno}: {exc.msg}"
            found[name] = record       # a nearer layer overwrites by ordering
    return found


def describe(cwd: Path) -> str:
    """The listing the model reads to know what it already has."""
    records = discover(cwd)
    if not records:
        return "TOOLBOX (empty)"
    lines = [record.summary() for record in sorted(records.values(), key=lambda r: r.name)]
    return "TOOLBOX\n" + "\n".join(lines)


def _archived_revisions(record: ToolRecord) -> list[int]:
    history_dir = record.path.parent / ".history"
    if not history_dir.is_dir():
        return []
    return sorted(
        int(match.group(1))
        for path in history_dir.glob(f"{record.name}.r*.py")
        if (match := _REVISION_SUFFIX.search(path.name))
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
    archived = _archived_revisions(ToolRecord(name, target, label))
    revision = max(archived, default=0) + 1
    history: list[dict] = []
    previous = ""
    if target.is_file():
        try:
            previous = target.read_text(encoding="utf-8")
        except OSError as exc:
            return f"ERROR: could not read {target}: {exc}"
    if previous:
        prior_meta = _parse_header(previous)
        prior = int_or_default(prior_meta.get("revision"), 1, minimum=1)
        raw_history = prior_meta.get("history")
        revision = max(revision, prior + 1)
        history = (
            [entry for entry in raw_history if isinstance(entry, dict)]
            if isinstance(raw_history, list) else []
        )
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


def history_of(cwd: Path, name: str) -> str:
    record = discover(cwd).get(name)
    if record is None:
        return f"ERROR: no tool named {name!r}"
    lines = [f"{record.name} r{record.revision} [{record.scope}] {record.path}"]
    for entry in record.history:
        note = entry.get("note") or "(no note)"
        lines.append(f"  r{entry.get('revision', '?')} {entry.get('date', '?')} "
                     f"{entry.get('model', 'unknown')}: {note}")
    archived = _archived_revisions(record)
    lines.append("  restorable: " + (", ".join(f"r{n}" for n in archived) or "none"))
    return "\n".join(lines)


def restore(cwd: Path, name: str, revision: int, *, model: str = "") -> str:
    """Roll back by writing the archived body as a NEW revision. Append-only."""
    record = discover(cwd).get(name)
    if record is None:
        return f"ERROR: no tool named {name!r}"
    layer = Layer(record.scope, record.path.parent)
    if not _jail_writes(layer):
        return (f"ERROR: {name} [{record.scope}] lives outside the jail (js -C {_jail.active().root}), "
                "so this run cannot change it; a save of that name makes the jail's own copy")
    archive = record.path.parent / ".history" / f"{name}.r{revision}.py"
    if not archive.is_file():
        available = _archived_revisions(record)
        have = ", ".join(f"r{n}" for n in available) or "none"
        return f"ERROR: no revision {revision} of {name!r}; restorable: {have}"
    try:
        text = archive.read_text(encoding="utf-8")
    except OSError as exc:
        return f"ERROR: could not read {archive}: {exc}"
    body = _HEADER.sub("", text).strip()
    return write_revision(cwd, name, body, model=model or "restore",
                          note=f"rolled back to r{revision}", layer=layer)


@dataclass
class Extracted:
    """A definition lifted out of the kernel, plus the imports it needs to run alone."""

    source: str = ""
    imports: list[str] = field(default_factory=list)

    def body(self) -> str:
        """The self-contained file body: hoisted imports, then the definition."""
        if not self.source.strip():
            return ""
        prefix = "\n".join(self.imports) + "\n\n" if self.imports else ""
        return prefix + self.source.strip()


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


def source_from_kernel(session: Any, name: str) -> Extracted:
    probe = _SOURCE_PROBE % {"name": name}
    result = python_kernel.run_cell(session, probe, timeout=30,
                              store_history=False, marker="__JS_SRC__")
    if not result.marker:
        return Extracted()
    try:
        value = json.loads(result.marker)
    except json.JSONDecodeError:
        return Extracted()
    if not isinstance(value, dict):
        return Extracted()
    return Extracted(
        source=str(value.get("source") or ""),
        imports=[str(item) for item in value.get("imports", [])],
    )


def load_into_kernel(session: Any, cwd: Path) -> tuple[list[str], list[str]]:
    """Exec every healthy tool file into the kernel. (loaded names, problem lines)."""
    payload: list[list[str]] = []
    problems: list[str] = []
    for name, record in sorted(discover(cwd).items()):
        if record.error:
            problems.append(f"{name}: {record.error}")
            continue
        try:
            payload.append([name, str(record.path), record.path.read_text(encoding="utf-8")])
        except OSError as exc:
            problems.append(f"{name}: unreadable: {exc}")
    if not payload:
        return [], problems
    probe = _LOAD_PROBE % {"payload": json.dumps(payload)}
    result = python_kernel.run_cell(session, probe, timeout=120,
                              store_history=False, marker="__JS_LOAD__")
    if not result.marker:
        detail = (result.error or result.stderr).strip() or "no report from the kernel"
        return [], [*problems, f"load failed: {detail}"]
    try:
        report = json.loads(result.marker)
    except json.JSONDecodeError:
        return [], [*problems, "load failed: unparseable report from the kernel"]
    return list(report.get("loaded", [])), [*problems, *report.get("problems", [])]


# --------------------------------------------------------------------------
# The tool
# --------------------------------------------------------------------------


def _busy_refusal(session: Any, verb: str) -> str:
    """The ERROR for a `load` or `save` that would queue behind a running cell.

    Both run a cell of their own; behind the agent's cell it would wait out that
    cell, and on its timeout the interrupt would stop the agent's cell instead."""
    live = python_kernel.busy_handle(session)
    if live is not None:
        python_kernel.collect_until(session, live, time.monotonic() + python_kernel.DRAIN_SLICE)
        live = python_kernel.busy_handle(session)
    if live is None:
        return ""
    return (f"ERROR: kernel cell {live.id} is still running ({live.first_line()}); "
            f"toolbox {verb} runs in the kernel and needs it idle. Wait for that cell "
            "or interrupt it with the kernel tool, then call again.\n"
            f"HANDLE {live.id} RUNNING")


def toolbox(
    action: str = "list",
    name: str = "",
    note: str = "",
    scope: str = "",
    revision: int = 0,
    source: str = "",
    verbosity: str = "",
    context: ToolContext | None = None,
) -> str:
    if context is None:
        return "ERROR: missing ToolContext"
    verb = text_or_default(action, "list").strip().lower()
    name = text_or_default(name).strip()
    scope = text_or_default(scope).strip().lower()
    # The call's own verbosity; each render resolves it as it is drawn.
    level = text_or_default(verbosity)
    cwd = Path(context.cwd)
    model = context.model or "unknown"

    if verb not in ACTIONS:
        return f"ERROR: action must be one of {', '.join(ACTIONS)}"
    if scope and scope not in SCOPES:
        return f"ERROR: scope must be one of {', '.join(SCOPES)}"

    # Both actions that show the box seed it first, so a fresh install lists the
    # shipped example instead of nothing.
    if context.toolbox_seed_examples and verb in ("list", "load"):
        seed_examples(cwd)

    if verb == "list":
        listing = describe(cwd)
        python_kernel.render_event(context, level, listing)
        return python_kernel.cap_for_model(listing, context)

    if verb == "history":
        if not name:
            return "ERROR: history needs a tool name"
        report = history_of(cwd, name)
        python_kernel.render_event(context, level, report)
        return python_kernel.cap_for_model(report, context)

    if verb == "restore":
        if not name:
            return "ERROR: restore needs a tool name"
        target = int_or_default(revision, 0, minimum=1)
        if target == 0:
            return "ERROR: restore needs revision=<n>; call history first to see what exists"
        report = restore(cwd, name, target, model=model)
        python_kernel.render_event(context, level, report,
                             style="COLOR_ERROR" if report.startswith("ERROR") else "COLOR_OK")
        return python_kernel.cap_for_model(report, context)

    if verb == "save":
        if not name:
            return "ERROR: save needs a tool name"
        body = text_or_default(source)
        warnings: list[str] = []
        if not body.strip():
            session, problem, started = python_kernel.get_session(context)
            if session is None:
                return (f'{problem}\nWithout a kernel, save needs the definition passed explicitly in `source`.')
            if started and session.replaced:
                return (f'ERROR: no source found for {name!r}. {python_kernel.started_note(session)}. '
                        'Define it in the kernel first, or pass the definition in `source`.')
            busy = _busy_refusal(session, verb)
            if busy:
                python_kernel.render_event(context, level, busy, style="COLOR_ERROR")
                return busy
            extracted = source_from_kernel(session, name)
            body = extracted.body()
            if extracted.imports:
                warnings.append('hoisted into the file: ' + "; ".join(extracted.imports))
        if not body.strip():
            return (f'ERROR: no source found for {name!r}. Define it in the kernel first, or pass the definition in `source`.')
        # A saved sibling is carried: load execs every tool file into one
        # namespace and retries a file whose module level needs one not yet
        # loaded, so a call to another tool resolves there. `tools`, the js
        # tool bridge, is bound in every kernel that namespace lives in.
        destination = save_layer(cwd, scope, name)
        if isinstance(destination, str):
            python_kernel.render_event(context, level, destination, style="COLOR_ERROR")
            return destination
        # A tool can load from the directory that owns its layer, where
        # narrower layers from the caller's directory may be absent.
        visible = layers(cwd)
        destination_layers = visible[:visible.index(destination) + 1] if destination in visible else ()
        reachable = _discover_layers(destination_layers)
        provided = {key for key, record in reachable.items() if key != name and not record.error}
        provided.add("tools")
        missing = [free for free in unbound_names(body) if free not in provided]
        if missing and context.toolbox_require_bound_names:
            message = (
                f'ERROR: {name!r} uses ' + ", ".join(missing)
                + ', which the file would not carry: a later session that loads it would NameError. Save them as their own tools, inline them into this definition, or pass the whole definition in `source`.'
            )
            python_kernel.render_event(context, level, message, style="COLOR_ERROR")
            return python_kernel.cap_for_model(message, context)
        report = "\n".join([write_revision(cwd, name, body, model=model,
                                           note=text_or_default(note), layer=destination),
                            *warnings])
        python_kernel.render_event(context, level, report,
                             style="COLOR_ERROR" if report.startswith("ERROR") else "COLOR_OK")
        return python_kernel.cap_for_model(report, context)

    # load
    session, problem, started_now = python_kernel.get_session(context)
    if session is None:
        python_kernel.render_event(context, level, problem, style="COLOR_ERROR")
        return problem
    if started_now:
        python_kernel.render_entry(context, level, msgs.KERNEL_STARTED.body_runs(cwd=session.cwd),
                             verbose_only=True)
    busy = _busy_refusal(session, verb)
    if busy:
        python_kernel.render_event(context, level, busy, style="COLOR_ERROR")
        return busy
    loaded, problems = load_into_kernel(session, cwd)
    if loaded:
        python_kernel.refresh_namespace(session)
    records = discover(cwd)
    lines: list[str] = [python_kernel.started_note(session)] if started_now else []
    if loaded:
        lines.append("TOOLBOX loaded " + ", ".join(
            records[item].summary() if item in records else item for item in loaded))
    else:
        lines.append("TOOLBOX loaded nothing" + (" (the toolbox is empty)"
                                                 if not records else ""))
    for problem_line in problems:
        lines.append(f"TOOLBOX BROKEN {problem_line}")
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
