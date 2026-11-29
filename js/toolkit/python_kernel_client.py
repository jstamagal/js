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
import hashlib
import json
import linecache
import socket
import symtable
import sys
import weakref


def external_names(source):
    """Collect reads that resolve outside the file using Python's scope rules."""
    try:
        module = symtable.symtable(source, "<toolbox>", "exec")
    except SyntaxError:
        return []
    bound = {symbol.get_name() for symbol in module.get_symbols()
             if symbol.is_assigned() or symbol.is_imported()}
    names = {}

    def collect(scope):
        for symbol in scope.get_symbols():
            name = symbol.get_name()
            if symbol.is_referenced() and symbol.is_global() and name not in bound:
                names[name] = None
        for child in scope.get_children():
            collect(child)

    collect(module)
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
