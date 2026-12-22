#!/usr/bin/env python3
"""Print the test files a change touches, one per line (`just test` runs them).

The change is everything this checkout has that main does not: commits since
the merge base, uncommitted edits and untracked files. `--since REV` compares
with REV instead.

Tests are picked by name, from the source, with nothing recorded beforehand:

- a changed test file is picked; a changed test helper picks the test files
  that import it;
- in a changed module, the functions, methods and top-level names whose code
  differs are found, and the test files that use the module and name one of
  them are picked. A name no test mentions stands for the functions of its
  module that use it, then for the modules that do;
- any other file (a prompt, a script, a fixture) picks the test files that
  name it; a Rust crate, those of the modules that run its binary.

This finds the tests written for the code that changed. It does not find every
test that could break, which is what `just test-all` is for, once, before a
change lands.
"""

from __future__ import annotations

import argparse
import ast
import re
import subprocess
import sys
from collections.abc import Callable, Iterable
from functools import cache
from pathlib import PurePosixPath

_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
Read = Callable[[str], str]


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True,
                          errors="replace").stdout


def _parse(source: str) -> ast.Module:
    try:
        return ast.parse(source)
    except SyntaxError:
        return ast.Module(body=[], type_ignores=[])


def _names(node: ast.AST) -> frozenset[str]:
    """Every identifier the code uses: names, attributes, imports, keywords."""
    found: set[str] = set()
    for part in ast.walk(node):
        if isinstance(part, ast.Name):
            found.add(part.id)
        elif isinstance(part, ast.Attribute):
            found.add(part.attr)
        elif isinstance(part, ast.alias):
            found.update(part.name.split("."))
    return frozenset(found)


def definitions(source: str) -> dict[str, tuple[str, frozenset[str]]]:
    """Each function, method and top-level name of a module: its code, with
    comments, layout and docstrings left out, and the identifiers it uses."""
    found: dict[str, tuple[str, frozenset[str]]] = {}

    def add(name: str, node: ast.AST) -> None:
        code, names = found.get(name, ("", frozenset()))
        found[name] = (code + ast.dump(node), names | _names(node))

    def visit(body: list[ast.stmt], owner: str) -> None:
        for node in body:
            if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
                continue
            if isinstance(node, ast.ClassDef):
                visit(node.body, node.name)
                node.body = []
                add(node.name, node)
            elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                if ast.get_docstring(node) is not None:
                    node.body = node.body[1:]
                # A dunder has no name of its own that a test would use.
                add(owner if owner and node.name.startswith("__") else node.name, node)
            elif isinstance(node, ast.Assign | ast.AnnAssign | ast.AugAssign):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                for target in targets:
                    for part in ast.walk(target):
                        if isinstance(part, ast.Name):
                            add(part.id, node)
            elif not isinstance(node, ast.Import | ast.ImportFrom):
                add(owner, node)

    visit(_parse(source).body, "")
    return found


def _module(path: str) -> str:
    """`js/toolkit/fs.py` -> `fs`; a package's `__init__.py` -> the package."""
    at = PurePosixPath(path)
    return at.parent.name if at.name == "__init__.py" else at.stem


class Tree:
    """The files as they are now: what each test file and module names."""

    def __init__(self, files: Iterable[str], read: Read) -> None:
        self.files = sorted(files)
        self.read = cache(read)
        self.tests = [f for f in self.files if re.fullmatch(r"tests/(.+/)?test_[^/]+\.py", f)]
        self.modules = [f for f in self.files if f.startswith("js/") and f.endswith(".py")]
        self.words = cache(lambda path: frozenset(_WORD.findall(self.read(path))))
        self.definitions = cache(lambda path: definitions(self.read(path)))

    def naming(self, word: str, among: Iterable[str]) -> set[str]:
        return {f for f in among if word in self.words(f)}

    def of_module(self, path: str, changed: set[str]) -> set[str]:
        """The tests for `changed`, names defined in the module at `path`."""
        module = _module(path)
        users = self.naming(module, self.tests)
        own = self.definitions(path)
        picked: set[str] = set()
        seen: set[str] = set()
        queue = sorted(changed - {""})
        unnamed: set[str] = set()
        while queue:
            name = queue.pop()
            if name in seen:
                continue
            seen.add(name)
            tests = self.naming(name, users)
            if tests:
                picked |= tests
                continue
            callers = {caller for caller, (_, names) in own.items() if name in names and caller != name}
            queue.extend(callers - {""})
            if not callers:
                unnamed.add(name)
        for name in unnamed:
            for other in self.modules:
                if other == path or name not in self.words(other) or module not in self.words(other):
                    continue
                callers = {c for c, (_, names) in self.definitions(other).items() if name in names}
                near = self.naming(_module(other), self.tests)
                for caller in callers - {""}:
                    picked |= self.naming(caller, near)
        # The module's own test file, whatever it calls the thing.
        picked |= {t for t in users if PurePosixPath(t).stem == f"test_{module}"}
        if picked or not changed:
            return picked
        # No test names the module: those of the modules that use it.
        near = {t for other in self.modules if other != path and module in self.words(other)
                for t in self.tests if PurePosixPath(t).stem == f"test_{_module(other)}"}
        return users or near


def affected(tree: Tree, changes: dict[str, str]) -> set[str]:
    """The test files for `changes`: each changed path and its old text
    (empty for a new file)."""
    picked: set[str] = set()
    for path, before in changes.items():
        at = PurePosixPath(path)
        exists = path in tree.files
        if path in tree.tests:
            picked.add(path)
        elif path.startswith("tests/") and at.suffix == ".py":
            if at.name != "conftest.py":
                picked |= tree.naming(at.stem, tree.tests)
        elif path.startswith("js/") and at.suffix == ".py":
            old = definitions(before)
            new = tree.definitions(path) if exists else {}
            changed = {n for n in old.keys() | new.keys() if old.get(n, ("",))[0] != new.get(n, ("",))[0]}
            picked |= tree.of_module(path, changed) if exists else tree.naming(at.stem, tree.tests)
        elif path.startswith("rust/") and len(at.parts) > 2:
            binary = f"js-{at.parts[1]}"
            for module in tree.modules:
                if binary in tree.read(module):
                    picked |= tree.naming(_module(module), tree.tests)
        else:
            picked |= {t for t in tree.tests if at.name in tree.read(t)}
    return picked


def _read_file(path: str) -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            return handle.read()
    except (FileNotFoundError, IsADirectoryError):
        return ""


def _old(rev: str, path: str) -> str:
    shown = subprocess.run(["git", "show", f"{rev}:{path}"], capture_output=True, text=True,
                           errors="replace")
    return shown.stdout if shown.returncode == 0 else ""


def main() -> int:
    parser = argparse.ArgumentParser(description="Print the test files this checkout's change touches.")
    parser.add_argument("--since", metavar="REV", help="compare with REV (default: where this branch left main)")
    since = parser.parse_args().since or _git("merge-base", "HEAD", "main").strip()
    untracked = _git("ls-files", "-z", "--others", "--exclude-standard").split("\0")
    changed = {p for p in [*_git("diff", "--name-only", "--no-renames", "-z", since).split("\0"), *untracked] if p}
    files = {p for p in [*_git("ls-files", "-z").split("\0"), *untracked] if p}
    tree = Tree((f for f in files if _read_file(f) or f not in changed), _read_file)
    picked = affected(tree, {path: _old(since, path) for path in changed})
    print(f"{len(changed)} changed files, {len(picked)} test files", file=sys.stderr)
    print("\n".join(sorted(picked)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
