#!/usr/bin/env python3
"""What a push changes for the person who uses js: what_changes.py [OLD [NEW]]

OLD (origin/main) is compared with NEW (HEAD) in two ways:
- what js offers and says: commands, flags, settings, keys, tools, texts;
- each test of OLD that NEW changed or dropped runs as it was, on NEW's js. One
  that fails means that js does something else now.
It prints an item for each commit that changes something, with the commits that
had decided it. With --push (scripts/hooks/pre-push) an item without a line in
the answers file, which lies in the git folder, stops the push. pytest loads
this file too, to run the old tests: that is the end of it.
"""

import ast
import builtins
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
from collections import defaultdict
from functools import cache
from pathlib import Path
from types import SimpleNamespace

import pytest


def git(*args: str) -> str:
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True, errors="replace").stdout


def short(text: str, width: int) -> str:
    return textwrap.shorten(text, width, placeholder=" …")


@cache
def decision(commit: str) -> str:
    return short(git("log", "-1", "--date=short", "--format=%h %ad %s", commit).strip(), 90)


def surface(tree: Path) -> dict[str, tuple[str, str, str, int]]:
    """What a person can type, set or read: its value, what the diff of a commit that changes it holds, and its file and line."""
    found = {}
    for path in (tree / "js").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            call = node.value if isinstance(node, ast.Assign) else node
            if not isinstance(call, ast.Call) or not call.args:
                continue
            kind = getattr(call.func, "id", None) or getattr(call.func, "attr", "")
            words = [arg.value for arg in call.args if isinstance(arg, ast.Constant) and isinstance(arg.value, str)]
            place = str(path.relative_to(tree)), node.lineno
            if kind == "Message" and node is not call:
                name = ast.unparse(node.targets[0])
                found[f"text {name}"] = " ".join(words) or ast.unparse(call.args[0]), f"{name} = ", *place
            elif kind == "add_argument":
                found |= {f"flag {word} ({path.stem})": ("", f'"{word}"', *place) for word in words if word.startswith("-")}
            elif kind == "Action" and words:
                keys = [ast.unparse(arg) for arg in call.args if isinstance(arg, ast.Tuple)]
                found[f"key for {words[0]}"] = " ".join(keys), f'Action("{words[0]}"', *place
            elif kind == "Command" and words:
                found[f"command {words[0].split()[0]}"] = words[0], f'Command("{words[0]}"', *place
    for kind, file, row, probe in (("setting", "defaults/settings.json", r'^ *"([A-Z][A-Z0-9_]+)": (.*?),?$', '"{}": '),
                                   ("text", "defaults/etc/fset", r"^fset (\w+) (.*)", "fset {} ")):
        for number, line in enumerate((tree / file).read_text().splitlines() if (tree / file).exists() else [], 1):
            if match := re.match(row, line):
                found[f"{kind} {match[1]}"] = match[2], probe.format(match[1]), file, number
    for path in (tree / "defaults/etc/tool_descriptions").glob("*.md"):
        found[f"tool {path.stem}"] = path.read_text(), f"tool_descriptions/{path.name}", str(path.relative_to(tree)), 1
    return found


@cache
def tests_of(ref: str, file: str) -> dict[str, tuple[str, int]]:
    """The code, with what it uses of its file, and the line of each test in a file, by its name for pytest."""
    shown = subprocess.run(["git", "show", f"{ref}:{file}"], capture_output=True, text=True)
    named, found = {}, {}
    for node in ast.parse(shown.stdout).body:
        for name in [node.name] if hasattr(node, "name") else [ast.unparse(target) for target in getattr(node, "targets", [])]:
            named[name] = node
    for name, node in named.items():
        if name.startswith("test") and isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            parts = {name: node}
            for part in (queue := [node]):
                used = {each.id for each in ast.walk(part) if isinstance(each, ast.Name)} & named.keys() - parts.keys()
                parts |= {each: named[each] for each in used}
                queue += [named[each] for each in used]
            found[f"{file}::{name}"] = "".join(ast.dump(parts[each]) for each in sorted(parts)), node.lineno
    return found


def run_tests(tree: Path, wanted: list[str]) -> dict[str, list[str]]:
    """How each test that ran ended: [] when it passed, else the error's type and words."""
    print(f"Running {len(wanted)} old tests; they wait while another test run is going.", file=sys.stderr, flush=True)
    (tree / "wanted").write_text("\n".join(wanted))
    here = Path(__file__).resolve()
    # A git hook has GIT_DIR set, and the tests make repositories of their own.
    env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")} | {"PYTHONPATH": f"{tree}:{here.parent}"}
    done = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", here.stem, "-p", "no:cacheprovider",
                           "-n", str(min(8, max(2, (os.cpu_count() or 2) // 4))), "--continue-on-collection-errors",
                           *sorted({name.split("::")[0] for name in wanted})], cwd=tree, env=env, capture_output=True, text=True, timeout=900)
    if done.returncode not in (0, 1):
        sys.exit(f"The old tests could not be run:\n{(done.stdout + done.stderr)[-2000:]}")
    ended: dict[str, list[str]] = {}
    for part in tree.glob("ended.*"):
        for name, *how in map(json.loads, part.read_text().splitlines()):
            ended[name] = ended.get(name) or how
    return ended


def compare(old: str, new: str, base: Path) -> dict[str, dict[str, list]]:
    """For each commit that changes something: what js `offers` otherwise, the old tests that `differ`, and those that are `unchecked`."""
    trees = base / "old", base / "new"
    for ref, tree in zip((old, new), trees):
        (tree / "tools/bin").mkdir(parents=True)
        subprocess.run(["tar", "-x", "-C", tree], check=True, input=subprocess.run(["git", "archive", ref], check=True, capture_output=True).stdout)
        for tool in Path("tools/bin").glob("*"):
            (tree / "tools/bin" / tool.name).symlink_to(tool.resolve())
    items: dict[str, dict[str, list]] = defaultdict(lambda: {"offers": [], "differ": [], "unchecked": []})
    diffs, changed_by = {}, {}
    for block in git("log", "--no-merges", "--reverse", "--date-order", "-U0", "-p", "--format=%x00%h", f"{old}..{new}",
                     "--", "js", "defaults", "tests").split("\0")[1:]:
        commit, _, diff = block.partition("\n")
        diffs[commit] = "\n".join(line for line in diff.splitlines() if line[:1] in "+-")
        for file in re.findall(r"^--- a/(tests/(?:.*/)?test_\w+\.py)$", diff, re.M):
            now = tests_of(commit, file)
            for name, (code, _) in tests_of(f"{commit}^", file).items():
                if now.get(name, ("",))[0] != code:
                    changed_by.setdefault(name, commit)

    blame = cache(lambda file: [line.split()[0].lstrip("^") for line in git("blame", "-s", "-w", old, "--", file).splitlines()])
    before, after = [surface(tree) for tree in trees]
    for name in sorted(before.keys() | after.keys()):
        was, _, file, line = before.get(name) or after[name]
        now, probe, *_ = after.get(name) or before[name]
        if name in before and name in after and was == now:
            continue
        same = next((i for i, (a, b) in enumerate(zip(was, now)) if a != b), min(len(was), len(now)))
        same = was.rfind(" ", 0, same) + 1  # from the first word that differs
        looked_at = list(diffs) if name not in before else reversed(diffs)
        commit = next((c for c in looked_at if probe in diffs[c]), None) or next(
            (c for c in reversed(diffs) if now[same:same + 30] and now[same:same + 30] in diffs[c]), new)
        items[commit]["offers"].append(f"new {name}" if name not in before else f"gone {name}" if name not in after
                                       else f"{name}: {short(was[same:], 80)} -> {short(now[same:], 80)}  <- {decision(blame(file)[line - 1])}")

    files = {ref: git("ls-tree", "-r", "--name-only", ref, "tests").splitlines() for ref in (old, new)}
    tests = {ref: {name: test for file in files[ref] if re.search(r"(^|/)test_\w+\.py$", file) for name, test in tests_of(ref, file).items()}
             for ref in files}
    where = {name: line for name, (code, line) in tests[old].items() if tests[new].get(name, ("",))[0] != code}
    still = {name.split("::")[1] for name in tests[new]}
    # The helpers stay NEW's, as they know NEW's js.
    for file in {name.split("::")[0] for name in where} | {*files[old]} - {*files[new]}:
        (trees[1] / file).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(trees[0] / file, trees[1] / file)
    ended = run_tests(trees[1], list(where)) if where else {}
    suspects = [name for name, how in ended.items() if how and how[0] in ("AssertionError", "Failed", "SystemExit")]
    # A test that fails on OLD too says nothing. Rust that OLD needs is not compiled for this.
    kept = subprocess.run(["sh", "scripts/rust-build.sh", "--kept"], cwd=trees[0], capture_output=True).returncode == 0
    lucky = {name for name, how in run_tests(trees[0], suspects).items() if how} if suspects and kept else set()
    for name, line in where.items():
        file, test_name = name.split("::")
        test = [blame(file)[line - 1], test_name.removeprefix("test_").replace("_", " ")]
        if name in suspects and name not in lucky:
            items[changed_by.get(name, new)]["differ"].append([*test, ended[name][1]])
        elif name not in suspects and ended.get(name) != [] and test_name not in still:
            items[changed_by.get(name, new)]["unchecked"].append([*test, ""])
    return items


def lines_of(item: dict[str, list], full: bool) -> list[str]:
    """What stands under an item: the tests, by the commit that had decided them, then what js offers. Not ``full``: cut to a few lines."""
    def few(lines: list[str], most: int) -> list[str]:
        return lines if full or len(lines) <= most else [*lines[:most], f"and {len(lines) - most} more"]

    tests = {"differ": [], "unchecked": []}
    for kind, found in tests.items():
        by = defaultdict(list)
        for decided, words, now in item[kind]:
            by[decided].append((words, now))
        for decided, each in sorted(by.items(), key=lambda pair: -len(pair[1])):
            words = short("; ".join(name for name, _ in each), 10**6 if full else 120)
            found.append(f"no longer so: {words} | {short(each[0][1], 60)}  <- {decision(decided)}" if kind == "differ" else
                         f"{decision(decided)} ({len(each)}{': ' + words if full else ''})")
    parts = {kind: [line.removeprefix(kind) for line in item["offers"] if line.startswith(kind)] for kind in ("gone ", "new ")}
    changed = [line for line in item["offers"] if not line.startswith(("gone ", "new "))]
    out = few(tests["differ"], 6) + few(changed, 4)
    out += [f"{kind.strip()}: {', '.join(few(names, 6))}" for kind, names in parts.items() if names]
    if tests["unchecked"]:
        lead = f"not checked, {len(item['unchecked'])} old tests cannot run now: "
        out.append(lead + ("\n        " if full else "; ").join(few(tests["unchecked"], 3)))
    return out


def main(args: list[str]) -> int:
    pushing = args[:1] == ["--push"]
    old, new = [*args, *("origin/main", "HEAD")[len(args):]] if not pushing else ("", "")
    if pushing:
        for _, local, ref, remote in map(str.split, sys.stdin):
            if ref == "refs/heads/main" and int(local, 16) and int(remote, 16):
                old, new = remote, local
        if not old:
            return 0
    os.nice(10)
    os.chdir(git("rev-parse", "--show-toplevel").strip())
    old, new = (git("rev-parse", "--short=8", ref).strip() for ref in (old, new))
    notes = Path(git("rev-parse", "--git-common-dir").strip()).resolve() / "what-changes"
    home = Path.home() / ".cache/js"
    for folder in notes, home:
        folder.mkdir(parents=True, exist_ok=True)
    kept, everything, answers = notes / f"{old}-{new}.json", notes / f"{old}-{new}.txt", notes / "answers"
    if not kept.exists():
        with tempfile.TemporaryDirectory(dir=home, prefix="what-changes-") as base:
            kept.write_text(json.dumps(compare(old, new, Path(base))))
    items = json.loads(kept.read_text())
    answers.touch()
    answered = {line.split()[0] for line in answers.read_text().splitlines() if len(line.split()) > 1}
    order = sorted(items, key=lambda c: (-len(items[c]["differ"]), -len(items[c]["offers"]), c))

    def listing(full: bool) -> str:
        out = []
        for commit in order:
            title = "in a merge, or in no one commit" if commit == new else git("log", "-1", "--format=%s", commit).strip()
            lines = lines_of(items[commit], full)
            out.append(("\n    " if len(lines) > 1 else " || ").join([f"{commit} {title}{' [answered]' if commit in answered else ''}", *lines]))
        return "\n".join(out)
    everything.write_text(listing(True) + "\n")
    print(listing(False))
    left = len({*items} - answered)
    print(f"\n{len(items)} items, {left} without an answer. All their lines: {everything}")
    if pushing and left:
        print("NOT PUSHED. Show the owner this list, and write what they say of each item into\n"
              f"{answers}, a line each: COMMIT THEIR WORDS. What they did not ask for comes out of the push.")
    return int(pushing and left > 0)


_import = builtins.__import__
# The words of an error that only a test which knows js from the inside runs into.
INSIDE = re.compile(r"has no attribute|unexpected keyword argument|positional arguments? but|missing \d+ required|a name of \S+ is gone")


def _import_what_is_there(name, globals=None, locals=None, fromlist=(), level=0):
    """In a test file, a name that js no longer has is a function that fails
    when it is used, so that the rest of the file loads and its tests run."""
    if not fromlist or not Path(str((globals or {}).get("__file__"))).name.startswith("test_"):
        return _import(name, globals, locals, fromlist, level)

    def gone(*args, **kwargs):
        raise ImportError(f"a name of {name} is gone")
    try:
        module = _import(name, globals, locals, fromlist, level)
    except ModuleNotFoundError:
        module = None
    return SimpleNamespace(**{each: getattr(module, each, gone) for each in fromlist})


def pytest_collection(session):
    builtins.__import__ = _import_what_is_there


def pytest_collection_modifyitems(config, items):
    builtins.__import__ = _import
    wanted = {*(config.rootpath / "wanted").read_text().split("\n")}
    items[:] = [item for item in items if item.nodeid.split("[")[0] in wanted]


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item, call):
    report = yield
    if report.failed or (report.passed and call.when == "call"):
        how = []
        if report.failed:
            shown = f"{call.excinfo.value} {report.capstdout} {report.capstderr}"
            words = str(call.excinfo.value).split("\n")[0]
            how = ["inside" if INSIDE.search(shown) else call.excinfo.typename, f"exit {words}" if call.excinfo.typename == "SystemExit" else words]
        with open(item.config.rootpath / f"ended.{os.getpid()}", "a") as file:
            file.write(json.dumps([item.nodeid.split("[")[0], *how]) + "\n")
    return report


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
