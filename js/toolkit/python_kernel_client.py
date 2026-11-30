"""The `tools` object a kernel cell calls js tools through.

This file runs inside the kernel process. python_kernel.py sends its source to the
kernel as a cell, which builds the `js_tools` module from it, registers
the class source recorder, and binds `tools` in the cell namespace. It imports
only the standard library: the kernel under `js -C` runs in the jail, where
the js package is not importable.

Each call is one connection to the unix socket python_kernel_bridge.py serves in the
js process: the request is one JSON document, the connection is half-closed,
and the reply is one JSON document. js runs the tool and answers.
"""

from __future__ import annotations

import ast
import dis
import hashlib
import inspect
import json
import linecache
import socket
import sys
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


class ToolError(Exception):
    """The js tool refused the call or reported a failure. The message is the
    ERROR text the same call would have returned to the model."""


class Tools:
    """`tools.<name>(...)` calls the js tool `<name>` and returns its result.

    Keyword arguments are the tool's parameters. Positional arguments fill the
    tool's parameters in the order its schema lists them, so
    `tools.read("setup.py")` is `tools.read(file_path="setup.py")`.
    `tools.call(name, ...)` does the same for a name that is not an identifier.
    """

    ToolError = ToolError

    def __init__(self, socket_path: str, token: str) -> None:
        self._socket_path = socket_path
        self._token = token

    def call(self, name: str, /, *args, **kwargs):
        reply = self._request({"op": "call", "tool": name, "args": list(args), "kwargs": kwargs})
        if reply.get("error") is not None:
            raise ToolError(reply["error"])
        return reply.get("value")

    def names(self) -> list[str]:
        """The tools a cell can call now."""
        reply = self._request({"op": "names"})
        if reply.get("error") is not None:
            raise ToolError(reply["error"])
        return list(reply.get("value") or [])

    def __getattr__(self, name: str):
        if name.startswith("_"):
            raise AttributeError(name)

        def call(*args, **kwargs):
            return self.call(name, *args, **kwargs)

        call.__name__ = call.__qualname__ = name
        return call

    def __dir__(self) -> list[str]:
        try:
            names = self.names()
        except (OSError, ToolError, ValueError):
            names = []
        return sorted({*names, "call", "names", "ToolError"})

    def __repr__(self) -> str:
        return "<js tools: tools.<name>(...) calls a js tool; tools.names() lists them>"

    def _request(self, payload: dict) -> dict:
        payload["token"] = self._token
        data = json.dumps(payload, default=str).encode("utf-8")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.connect(self._socket_path)
            conn.sendall(data)
            conn.shutdown(socket.SHUT_WR)
            chunks = []
            while True:
                chunk = conn.recv(1 << 16)
                if not chunk:
                    break
                chunks.append(chunk)
        if not chunks:
            raise ToolError("ERROR: js closed the tool bridge without an answer")
        reply = json.loads(b"".join(chunks).decode("utf-8"))
        if not isinstance(reply, dict):
            raise ToolError("ERROR: the js tool bridge sent a malformed reply")
        return reply
