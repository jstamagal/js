"""The toolbox's half inside the kernel process: the source of a live
definition with the imports it needs (`export`), and the saved files run there
(`load`). js itself reads `external_names` for the save-time lint.

It imports only the standard library: under `js -C` it runs in the jail, where
the js package is not importable.
"""

from __future__ import annotations

import ast
import builtins
import dis
import hashlib
import inspect
import linecache
import sys
import textwrap
import types
import weakref

_NAMESPACE_LOADS = {"LOAD_NAME", "LOAD_GLOBAL", "LOAD_FROM_DICT_OR_GLOBALS"}
_JUMPS = frozenset(dis.hasjump if hasattr(dis, "hasjump") else (*dis.hasjrel, *dis.hasjabs))


def _namespace_reads(bytecode, global_names, class_names, *, module):
    """Find name reads that may execute before a binding in this code block."""
    instructions = list(bytecode)
    next_offsets = {left.offset: right.offset for left, right in zip(instructions, instructions[1:])}
    by_offset = {instruction.offset: instruction for instruction in instructions}
    entry = instructions[0].offset
    bindings = {entry: (global_names, frozenset())}
    pending = [entry]
    names = {}

    def visit(offset, globals_here, locals_here):
        previous = bindings.get(offset)
        merged = (globals_here, locals_here) if previous is None else (
            previous[0] & globals_here, previous[1] & locals_here,
        )
        if merged != previous:
            bindings[offset] = merged
            pending.append(offset)

    while pending:
        offset = pending.pop()
        instruction = by_offset[offset]
        globals_here, locals_here = bindings[offset]
        op, name = instruction.opname, instruction.argval

        # A handler can run before an instruction has completed its write.
        for handler in bytecode.exception_entries:
            if handler.start <= offset < handler.end:
                visit(handler.target, globals_here, locals_here)

        if op in _NAMESPACE_LOADS:
            available = globals_here
            if op == "LOAD_NAME":
                available = available | locals_here
            elif op == "LOAD_FROM_DICT_OR_GLOBALS":
                available = available | class_names
            if name not in available:
                names[name] = None
        elif op == "STORE_GLOBAL" or (module and op == "STORE_NAME"):
            globals_here = globals_here | {name}
        elif op == "STORE_NAME":
            locals_here = locals_here | {name}
        elif op == "DELETE_GLOBAL" or (module and op == "DELETE_NAME"):
            globals_here = globals_here - {name}
        elif op == "DELETE_NAME":
            locals_here = locals_here - {name}
        elif op == "SETUP_ANNOTATIONS":
            if module:
                globals_here = globals_here | {"__annotations__"}
            else:
                locals_here = locals_here | {"__annotations__"}

        if instruction.opcode in _JUMPS:
            visit(name, globals_here, locals_here)
        if (offset in next_offsets
                and not op.startswith(("JUMP", "RETURN_VALUE", "RETURN_CONST"))
                and op not in {"RAISE_VARARGS", "RERAISE"}):
            visit(next_offsets[offset], globals_here, locals_here)
    return names, bindings


def external_names(source):
    """Collect names whose reads depend on bindings outside the file."""
    try:
        module = compile(source, "<toolbox>", "exec", dont_inherit=True)
    except SyntaxError:
        return []
    module_code = dis.Bytecode(module)
    module_bindings = frozenset(
        i.argval for i in module_code if i.opname in {"STORE_NAME", "STORE_GLOBAL"}
    )
    names = {}

    def collect(bytecode, global_names, class_names=frozenset()):
        code = bytecode.codeobj
        is_module = code is module
        is_class = not is_module and not code.co_flags & inspect.CO_OPTIMIZED
        reads, bindings = _namespace_reads(bytecode, global_names, class_names, module=is_module)
        names.update(reads)
        for instruction in bytecode:
            child = instruction.argval
            if not isinstance(child, types.CodeType) or instruction.offset not in bindings:
                continue
            globals_here, locals_here = bindings[instruction.offset]
            # Class bodies and generic parameter setup execute as part of the
            # definition. An ordinary function body runs after it has bound.
            class_body = not child.co_flags & inspect.CO_OPTIMIZED
            generic_setup = child.co_name.startswith("<generic parameters of ")
            available = globals_here if class_body or generic_setup else module_bindings
            # Annotation scopes can read the enclosing class dictionary.
            annotation_names = locals_here if is_class else class_names
            collect(dis.Bytecode(child), available, annotation_names)

    collect(module_code, frozenset())
    return list(names)


# Python source cannot bind this AST-only identifier.
CLASS_RECORDER = "<js class recorder>"


class ClassSources(ast.NodeTransformer):
    """Associate top-level IPython class definitions with their executed cell."""

    def __init__(self):
        self.classes = weakref.WeakValueDictionary()

    def visit_Module(self, node):
        statements = []
        for statement in node.body:
            statements.append(statement)
            if isinstance(statement, ast.ClassDef):
                start = min([statement.lineno, *(d.lineno for d in statement.decorator_list)])
                call = ast.Call(
                    func=ast.Name(id=CLASS_RECORDER, ctx=ast.Load()),
                    args=[ast.Name(id=statement.name, ctx=ast.Load()),
                          ast.Constant(start), ast.Constant(statement.end_lineno)],
                    keywords=[],
                )
                statements.append(ast.fix_missing_locations(
                    ast.copy_location(ast.Expr(value=call), statement)))
        node.body = statements
        return node

    def compile(self, source, path):
        # Keep each version's source available even after the shelf file changes.
        digest = hashlib.sha256(source.encode("utf-8")).hexdigest()
        filename = f"{path} [{digest}]"
        tree = self.visit_Module(ast.parse(source, filename))
        code = compile(tree, filename, "exec", dont_inherit=True)
        linecache.cache[filename] = (len(source), None, source.splitlines(keepends=True), filename)
        return code

    def record(self, cls, start, end):
        if isinstance(cls, type):
            filename = sys._getframe(1).f_code.co_filename
            self.classes[filename, start, end] = cls

    def source(self, cls):
        for (filename, start, end), recorded in self.classes.items():
            if recorded is cls:
                return "".join(linecache.getlines(filename)[start - 1:end])
        return ""


class_sources = ClassSources()

_MISSING = object()


def install(shell):
    """Have the kernel's IPython ``shell`` record where each class of a cell came from."""
    shell.ast_transformers.append(class_sources)
    setattr(builtins, CLASS_RECORDER, class_sources.record)


def _live_source(value):
    """The source of a live function or class, "" when Python cannot name it.

    `inspect.getsource` covers cells IPython registered with linecache and files
    a previous `load` exec'd; `class_sources` covers classes made here."""
    source = class_sources.source(value) if inspect.isclass(value) else ""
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
        definition = inspect.unwrap(value, stop=owns_definition)
        subject = definition.__code__ if inspect.isfunction(definition) else definition
        return textwrap.dedent(inspect.getsource(subject))
    except (OSError, TypeError, ValueError):
        return ""


def _history(namespace, word):
    """The statements of each cell that holds ``word``, newest cell first."""
    cells = namespace.get("In")
    for cell in reversed(cells if isinstance(cells, list) else []):
        if isinstance(cell, str) and word in cell:
            try:
                yield cell, ast.parse(cell).body
            except SyntaxError:
                continue


def _cell_source(name, namespace):
    """The newest definition of ``name`` in the cells, decorators included."""
    for cell, statements in _history(namespace, name):
        for node in statements:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name == name:
                start = min([node.lineno, *(d.lineno for d in node.decorator_list)])
                return "".join(cell.splitlines(keepends=True)[start - 1:node.end_lineno])
    return ""


def _written_imports(wanted, namespace):
    """The `from` imports the cells bound ``wanted`` names with. A public
    re-export can live under a different name in its defining module."""
    found = {}
    for _, statements in _history(namespace, "import"):
        for node in reversed(statements):
            if not isinstance(node, ast.ImportFrom) or node.level or node.module in ("__main__", None):
                continue
            owner = sys.modules.get(node.module)
            for alias in node.names:
                name = alias.asname or alias.name
                if (name in wanted and name not in found
                        and getattr(owner, "__dict__", {}).get(alias.name, _MISSING) is namespace[name]):
                    found[name] = f"from {node.module} import {ast.unparse(alias)}"
        if len(found) == len(wanted):
            break
    return found


def _derived_import(name, value):
    """The import that binds ``name`` to ``value``, "" when none does."""
    if inspect.ismodule(value):
        exported = value.__name__
        statement = f"import {exported}"
    elif inspect.isclass(value) or inspect.isroutine(value):
        module, exported = getattr(value, "__module__", None), getattr(value, "__name__", "")
        owner = sys.modules.get(module)
        if module == "__main__" or owner is None or vars(owner).get(exported) is not value:
            return ""
        # A loaded tool's imports are outside In. Prefer the public package
        # re-export when it carries the same object as the defining module.
        parent = module.rpartition(".")[0]
        while parent:
            package = sys.modules.get(parent)
            if package is not None and vars(package).get(exported) is value:
                module = parent
            parent = parent.rpartition(".")[0]
        statement = f"from {module} import {exported}"
    else:
        return ""
    return statement if exported == name else f"{statement} as {name}"


def export(name, namespace):
    """``name``'s source, and the imports it needs to still run tomorrow.

    A function saved bare is a function that NameErrors on load: `summarise` used
    `statistics.fmean`, `statistics` was imported in a different cell, the saved
    file had no import, and the tool was broken the moment the session that wrote
    it ended. So every free name is looked up in the live namespace, and an
    importable one becomes a line of the file. Whatever stays unbound is what
    `save` refuses on (`toolbox.unbound_names`)."""
    source = _live_source(namespace[name]) if name in namespace else _cell_source(name, namespace)
    free = [name for name in external_names(source) if name in namespace
            and namespace[name] is not vars(builtins).get(name, _MISSING)]
    written = _written_imports(set(free), namespace) if free else {}
    imports = [written.get(name) or _derived_import(name, namespace[name]) for name in free]
    return {"source": source, "imports": [line for line in imports if line]}


def load(files, namespace):
    """Exec each ``(name, path, source)`` into ``namespace``: what loaded and
    what did not.

    A file whose module-level code raises costs exactly that tool. Every file
    execs into the same globals, so a tool may call a sibling. One whose module
    level needs a tool that has not loaded yet fails with NameError and is
    retried once the rest are in: the tool's own name never decides whether it
    loads. A round that loads nothing has no sibling coming."""
    loaded, problems, unnamed = [], [], {}
    while files:
        waiting = []
        for file in files:
            name, path, source = file
            try:
                exec(class_sources.compile(source, path), namespace)
            except NameError as exc:
                waiting.append(file)
                unnamed[name] = f"{name}: NameError: {exc}"
            except BaseException as exc:
                problems.append(f"{name}: {type(exc).__name__}: {exc}")
            else:
                loaded.append(name)
        if len(waiting) == len(files):
            problems += [unnamed[name] for name, _, _ in waiting]
            break
        files = waiting
    return {"loaded": loaded, "problems": problems}
