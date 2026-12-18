"""Tool Mark: every tool in the registry called the way a turn calls it,
with no model, through the turn's own dispatcher (`turn_dispatch.dispatch_batch`:
argument repair, the readers-writer batching, the result caps and the spill)
and the per-turn batch cap after it, as `runtime` applies it.

Runs inside the js under test. ``cases(env)`` builds every case; the tools
come from `registry.build_default_registry` of that js, so a tool added to it
is a test with no case until one is written here, and the completeness test
fails until then.

The subagent tool (`task`) is Agent Mark's: it fires it with a scripted
model. Every other registry tool is a test here,
named for the tool (``tool.read``), plus ``tool.batches``, ``tool.results``
and ``tool.refusals``.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from .. import data
from ..cases import Case, slug

# Tools Agent Mark covers.
AGENT_MARK_TOOLS = ("task",)


def agent_mark_tool(tool) -> bool:
    return tool.name in AGENT_MARK_TOOLS


@dataclass
class Env:
    """What a case runs against: the js modules, the settled config, the
    full registry and the workspace."""

    ws: Path
    work: Path
    http: int                  # the stand-in web service's port
    cfg: Any
    registry: Any
    loop: asyncio.AbstractEventLoop
    js: Any                    # namespace of js modules
    contexts: dict = field(default_factory=dict)
    surface: Any = None        # the turn surface over the full registry, as a turn holds it
    chats: int = 0

    def __post_init__(self) -> None:
        if self.surface is None:
            self.surface = self.registry.lazy_surface(self.ws)

    def context(self, **fields):
        ctx = self.js.ToolContext(cwd=self.ws, config=self.cfg)
        self.js.turn_settings.install(ctx, self.cfg)     # as a turn starts
        ctx.tool_registry = self.surface
        # Attached to a chat of its own, as a turn's context is: the chat
        # keeps its undo store, its read ledger and its spilled results.
        self.chats += 1
        chat = self.work / "chats" / str(self.chats)
        chat.mkdir(parents=True, exist_ok=True)
        ctx.configure_snapshot_store(chat / "session.jsonl")
        for name, value in fields.items():
            setattr(ctx, name, value)
        return ctx

    def url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.http}{path}"


def result_text(js, result: Any) -> str:
    text, _is_error = js.tool_screen.result_text(js.tool_screen.for_model(result))
    return text


@dataclass
class ToolCase:
    """One case: a batch of calls (one call is a batch of one), what each
    call's outcome must be, and text the first result must hold."""

    test: str
    name: str
    calls: Callable[[Env], list[tuple[str, dict]]]
    expect: str | tuple[str, ...] = "ok"           # ok, no or error; one per call or one for all
    contains: str | tuple[str, ...] = ""
    absent: str = ""
    prepare: Callable[[Env, Any], None] | None = None     # before each sample, untimed, with the context
    fresh: bool = True                             # a new ToolContext each sample
    shared: str = ""                               # one ToolContext of this name for every case naming it
    context: Callable[[Env], dict] | None = None   # ToolContext fields
    registry: Callable[[Env], Any] | None = None
    samples_min: int = 5
    samples_max: int = 30
    warm: bool = True
    check: Callable[[Env, list], str] | None = None


def _sample(env: Env, case: ToolCase, state: dict) -> tuple[float, str]:
    js = env.js
    ctx = state.get("ctx")
    calls = case.calls(env)
    pcs = [js.PendingToolCall(id=f"jsmark-{i}", name=name, arg_chunks=[json.dumps(args)])
           for i, (name, args) in enumerate(calls)]
    registry = state["registry"]
    dispatch_registry = registry.dispatch_registry() if hasattr(registry, "dispatch_registry") else registry
    pcs, _stats = js.tool_calls.normalize_tool_call_batch(pcs, dispatch_registry, 64, ctx)
    tracker = js.tool_errors.ToolErrorTracker()

    async def run():
        records = await js.turn_dispatch.dispatch_batch(
            pcs, state["telemetry"], env.cfg.max_tool_result_bytes, False, tracker, dispatch_registry, ctx,
            env.loop)
        return js.result_caps.cap_batch_results([r for _, _, r in records],
                                                getattr(env.cfg, "max_tool_results_per_turn_bytes", 0)), records

    started = time.perf_counter_ns()
    results, records = env.loop.run_until_complete(run())
    ms = (time.perf_counter_ns() - started) / 1e6
    if len(records) != len(calls):
        return ms, f"{len(calls)} calls gave {len(records)} results"
    expects = case.expect if isinstance(case.expect, tuple) else (case.expect,) * len(calls)
    for (pc, args, _raw), result, want in zip(records, results, expects, strict=True):
        got = js.tool_screen.outcome_of(pc.name, result, args).state
        if want != "any" and got != want:
            return ms, f"{pc.name} came out {got}, not {want}: {result_text(js, result)[:160]!r}"
    first = result_text(js, results[0]) if results else ""
    for needle in (case.contains if isinstance(case.contains, tuple) else (case.contains,)):
        if needle and needle not in first:
            return ms, f"result lacks {needle!r}: {first[:160]!r}"
    if case.absent and case.absent in first:
        return ms, f"result holds {case.absent!r}"
    if case.check is not None:
        wrong = case.check(env, results)
        if wrong:
            return ms, wrong
    return ms, ""


def to_case(env: Env, case: ToolCase) -> Case:
    state: dict = {"telemetry": env.js.runtime.Telemetry(debug_log=None)}
    state["registry"] = case.registry(env) if case.registry else env.surface

    def new_context():
        fields = case.context(env) if case.context else {}
        if case.shared:
            if case.shared not in env.contexts:
                env.contexts[case.shared] = env.context(**fields)
            state["ctx"] = env.contexts[case.shared]
            return
        state["ctx"] = env.context(**fields)

    new_context()

    def prepare():
        if case.fresh:
            new_context()
        if case.prepare:
            case.prepare(env, state["ctx"])

    calls = case.calls(env)
    covers = {"calls": [[name, sorted(args), _values(args)] for name, args in calls],
              "expect": list(case.expect) if isinstance(case.expect, tuple) else [case.expect] * len(calls)}
    return Case(f"tool.{test_name(case.test)}/{case.name}", lambda: _sample(env, case, state), prepare,
                samples_min=case.samples_min, samples_max=case.samples_max, warm=case.warm, covers=covers)


def _values(args: dict) -> dict:
    """The scalar values a call gives, for the completeness check of enum
    and boolean parameters."""
    return {k: v for k, v in args.items() if isinstance(v, (str, bool, int)) and not isinstance(v, float)}


# ------------------------------------------------------------------ cases

def _p(env: Env, name: str) -> str:
    return str(env.ws / name)


class _Flip:
    """A file whose marker line flips between two values, so every patch
    applies."""

    def __init__(self) -> None:
        self.n = 0

    def pair(self) -> tuple[str, str]:
        self.n += 1
        return ("alpha_marker = 1", "alpha_marker = 2") if self.n % 2 else ("alpha_marker = 2", "alpha_marker = 1")


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _read_first(env: Env, ctx, path: str, **extra) -> None:
    """A read of ``path`` on ``ctx``, as the model would have made before an edit."""
    tool = env.registry.resolve("read")
    env.js.call_tool(tool, {"file_path": path, **extra}, ctx)


def file_cases(env: Env) -> list[ToolCase]:
    L = data.line_count(data.SIZES["1m"])
    out = [
        # read
        ToolCase("read", "whole-1k", lambda e: [("read", {"file_path": _p(e, "text-1k.txt")})],
                 contains=data.code_line(3).strip()),
        ToolCase("read", "whole-100k-spilled", lambda e: [("read", {"file_path": _p(e, "text-100k.txt")})],
                 contains=data.code_line(3).strip()),
        ToolCase("read", "whole-over-read-max", lambda e: [("read", {"file_path": _p(e, "text-1m.txt")})],
                 expect="error"),
        ToolCase("read", "line-range", lambda e: [("read", {"file_path": _p(e, "text-1m.txt"), "start_line": 5000,
                                                            "end_line": 5100})], contains=data.code_line(5050).strip()),
        ToolCase("read", "line-range-to-end", lambda e: [("read", {"file_path": _p(e, "text-1m.txt"),
                                                                   "start_line": L - 20})],
                 contains=data.code_line(L - 5).strip()),
        ToolCase("read", "byte-range", lambda e: [("read", {"file_path": _p(e, "text-1m.txt"), "start_byte": 500_000,
                                                            "end_byte": 520_000})], contains="jsmark line"),
        ToolCase("read", "line-and-byte-range", lambda e: [("read", {"file_path": _p(e, "text-1m.txt"),
                                                                     "start_line": 10, "end_line": 30,
                                                                     "start_byte": 0, "end_byte": 4000})],
                 contains=data.code_line(20).strip()),
        ToolCase("read", "long-lines", lambda e: [("read", {"file_path": _p(e, "long-lines.txt")})], contains="wide wide"),
        ToolCase("read", "no-line-breaks", lambda e: [("read", {"file_path": _p(e, "one-line.txt"), "start_byte": 0,
                                                                "end_byte": 60_000})], contains="no line break"),
        ToolCase("read", "pdf", lambda e: [("read", {"file_path": _p(e, "doc.pdf")})], contains="jsmark pdf line 7"),
        ToolCase("read", "image", lambda e: [("read", {"file_path": _p(e, "image.png")})],
                 context=lambda e: {"vision_enabled": True}),
        ToolCase("read", "image-without-vision", lambda e: [("read", {"file_path": _p(e, "image.png")})]),
        ToolCase("read", "notebook", lambda e: [("read", {"file_path": _p(e, "book.ipynb")})], contains="jsmark cell 4"),
        ToolCase("read", "notebook-line-range", lambda e: [("read", {"file_path": _p(e, "book.ipynb"), "start_line": 1,
                                                                     "end_line": 40})]),
        ToolCase("read", "without-line-numbers", lambda e: [("read", {"file_path": _p(e, "text-100k.txt"),
                                                                      "show_line_numbers": False, "start_line": 1,
                                                                      "end_line": 200})],
                 contains=data.code_line(100).strip()),
        ToolCase("read", "with-line-numbers", lambda e: [("read", {"file_path": _p(e, "text-100k.txt"),
                                                                   "show_line_numbers": True, "start_line": 1,
                                                                   "end_line": 200})], contains="100|"),
        ToolCase("read", "same-lines-again", lambda e: [("read", {"file_path": _p(e, "text-100k.txt")})],
                 prepare=lambda e, ctx: _read_first(e, ctx, _p(e, "text-100k.txt"))),
        ToolCase("read", "too-large-whole", lambda e: [("read", {"file_path": _p(e, "text-30m.txt")})],
                 expect="error"),
        ToolCase("read", "range-of-30m", lambda e: [("read", {"file_path": _p(e, "text-30m.txt"),
                                                              "start_line": 300_000, "end_line": 300_100})],
                 contains=data.code_line(300_050).strip()),
        ToolCase("read", "byte-range-of-30m", lambda e: [("read", {"file_path": _p(e, "text-30m.txt"),
                                                                   "start_byte": 25_000_000, "end_byte": 25_040_000})]),
        ToolCase("read", "binary", lambda e: [("read", {"file_path": _p(e, "data.bin")})], expect="error"),
        ToolCase("read", "directory", lambda e: [("read", {"file_path": _p(e, "tree")})], expect="error"),
        ToolCase("read", "missing-path", lambda e: [("read", {"file_path": _p(e, "no/such/file.txt")})], expect="error"),
    ]
    flip = _Flip()
    edit = lambda e: e.ws / "scratch" / "edit.py"  # noqa: E731

    def edit_file(e: Env, ctx, *, read: bool = True) -> None:
        _write(edit(e), "".join(data.code_line(n) for n in range(1, 400)) + "alpha_marker = 1\n" * 3)
        flip.n = 0
        if read:
            _read_first(e, ctx, str(edit(e)))

    counter = [0]

    def fresh_name(stem: str, suffix: str = ".txt") -> str:
        counter[0] += 1
        return str(env.ws / "scratch" / f"{stem}-{counter[0]}{suffix}")

    held_state: dict = {}

    def held_prepare(e: Env, ctx) -> None:
        # A write refused for want of a read holds its content: the case
        # finishes it from the held id.
        target = e.ws / "scratch" / "held.txt"
        _write(target, "existing\n")
        tool = e.registry.resolve("write")
        refused = e.js.call_tool(tool, {"file_path": str(target), "content": "held content " * 50}, ctx)
        text = result_text(e.js, refused)
        held_state["id"] = next((w.strip("`(),.:") for w in text.split() if w.strip("`(),.:").startswith("h")
                                 and w.strip("`(),.:")[1:].isdigit()), "h1")
        _read_first(e, ctx, str(target))

    def hash_prepare(e: Env, ctx) -> None:
        target = e.ws / "scratch" / "hashed.txt"
        _write(target, "hashed content\n")
        held_state["hash"] = _file_hash(e, ctx, str(target))

    out += [
        # write
        ToolCase("write", "new-file-1k", lambda e: [("write", {"file_path": fresh_name("w1k"), "content": "x" * 1000})]),
        ToolCase("write", "new-file-1m", lambda e: [("write", {"file_path": fresh_name("w1m"),
                                                               "content": data.text_of(1_000_000).decode()})]),
        ToolCase("write", "new-file-10m", lambda e: [("write", {"file_path": fresh_name("w10m"),
                                                                "content": data.text_of(10_000_000).decode()})],
                 samples_min=3, samples_max=3, warm=False),
        ToolCase("write", "new-directories", lambda e: [("write", {"file_path": fresh_name("deep/a/b/c/new"),
                                                                   "content": "nested\n"})]),
        ToolCase("write", "replace-after-read", lambda e: [("write", {"file_path": str(edit(e)), "content": "replaced\n"})],
                 prepare=edit_file),
        ToolCase("write", "replace-unread", lambda e: [("write", {"file_path": str(edit(e)), "content": "replaced\n"})],
                 prepare=lambda e, ctx: edit_file(e, ctx, read=False), expect="error"),
        ToolCase("write", "overwrite", lambda e: [("write", {"file_path": str(edit(e)), "content": "replaced\n",
                                                             "overwrite": True})],
                 prepare=edit_file, context=lambda e: {"write_require_overwrite": True}),
        ToolCase("write", "require-overwrite", lambda e: [("write", {"file_path": str(edit(e)),
                                                                     "content": "replaced\n"})],
                 prepare=edit_file, context=lambda e: {"write_require_overwrite": True}, expect="error"),
        ToolCase("write", "expected-hash", lambda e: [("write", {"file_path": _p(e, "scratch/hashed.txt"),
                                                                 "content": "new\n",
                                                                 "expected_hash": held_state.get("hash", "")})],
                 prepare=hash_prepare),
        ToolCase("write", "expected-hash-mismatch", lambda e: [("write", {"file_path": _p(e, "scratch/hashed.txt"),
                                                                          "content": "new\n",
                                                                          "expected_hash": "0000000000000000"})],
                 prepare=hash_prepare, expect="error"),
        ToolCase("write", "append", lambda e: [("write", {"file_path": _p(e, "scratch/append.txt"), "content": "more\n",
                                                          "append": True})],
                 prepare=lambda e, ctx: _write(e.ws / "scratch" / "append.txt", "start\n")),
        ToolCase("write", "from-held", lambda e: [("write", {"file_path": _p(e, "scratch/held.txt"),
                                                             "from_held": held_state.get("id", "h1")})],
                 prepare=held_prepare),
        ToolCase("write", "from-held-append", lambda e: [("write", {"file_path": _p(e, "scratch/held.txt"),
                                                                    "from_held": held_state.get("id", "h1"),
                                                                    "append": True, "content": " the rest"})],
                 prepare=held_prepare),
        # patch
        ToolCase("patch", "one-edit", lambda e: [("patch", {"file_path": str(edit(e)), "old_string": data.code_line(200),
                                                            "new_string": "# patched line\n"})], prepare=edit_file),
        ToolCase("patch", "replace-all", lambda e: [("patch", {"file_path": str(edit(e)), "old_string": "alpha_marker = 1",
                                                               "new_string": "alpha_marker = 2", "replace_all": True})],
                 prepare=edit_file),
        ToolCase("patch", "edits", lambda e: [("patch", {"file_path": str(edit(e)), "edits": [
            {"old_string": data.code_line(n), "new_string": f"# edit {n}\n"} for n in range(10, 210, 20)]})],
                 prepare=edit_file),
        ToolCase("patch", "long-match-unread", lambda e: [("patch", {"file_path": str(edit(e)),
                                                                     "old_string": data.code_line(300),
                                                                     "new_string": "# patched\n"})],
                 prepare=lambda e, ctx: edit_file(e, ctx, read=False)),
        ToolCase("patch", "short-match-unread", lambda e: [("patch", {"file_path": str(edit(e)),
                                                                      "old_string": "handler_300(",
                                                                      "new_string": "h300("})],
                 prepare=lambda e, ctx: edit_file(e, ctx, read=False), expect="error"),
        ToolCase("patch", "smart-quote-fallback", lambda e: [("patch", {"file_path": _p(e, "scratch/quotes.py"),
                                                                        "old_string": "say(\u201cjsmark quoted text here\u201d)",
                                                                        "new_string": "say('done')"})],
                 prepare=lambda e, ctx: (_write(e.ws / "scratch" / "quotes.py", 'say("jsmark quoted text here")\n'),
                                         _read_first(e, ctx, _p(e, "scratch/quotes.py")))),
        ToolCase("patch", "no-match", lambda e: [("patch", {"file_path": str(edit(e)),
                                                            "old_string": "this text is not in the file at all",
                                                            "new_string": "x"})], prepare=edit_file, expect="error"),
        ToolCase("patch", "ambiguous", lambda e: [("patch", {"file_path": str(edit(e)), "old_string": "alpha_marker = 1",
                                                             "new_string": "y"})], prepare=edit_file, expect="error"),
        ToolCase("patch", "large-file", lambda e: [("patch", {"file_path": _p(e, "scratch/big.txt"),
                                                              "old_string": data.code_line(100_000),
                                                              "new_string": "# patched\n"})],
                 prepare=lambda e, ctx: shutil.copyfile(e.ws / "text-10m.txt", e.ws / "scratch" / "big.txt"),
                 samples_max=5),
        # remove
        ToolCase("remove", "to-trash", lambda e: [("remove", {"path": _p(e, "scratch/doomed.txt")})],
                 prepare=lambda e, ctx: _write(e.ws / "scratch" / "doomed.txt", "gone\n")),
        ToolCase("remove", "permanent", lambda e: [("remove", {"path": _p(e, "scratch/doomed.txt"), "permanent": True})],
                 prepare=lambda e, ctx: _write(e.ws / "scratch" / "doomed.txt", "gone\n")),
        ToolCase("remove", "directory", lambda e: [("remove", {"path": _p(e, "scratch/doomed-dir"), "permanent": True})],
                 prepare=lambda e, ctx: [_write(e.ws / "scratch" / "doomed-dir" / f"f{n}.txt", "x\n")
                                         for n in range(50)]),
        ToolCase("remove", "missing", lambda e: [("remove", {"path": _p(e, "scratch/never-there.txt")})], expect="error"),
        # undo
        ToolCase("undo", "after-patch", lambda e: [("undo", {"path": str(edit(e))})], fresh=True,
                 prepare=lambda e, ctx: (edit_file(e, ctx), e.js.call_tool(
                     e.registry.resolve("patch"), {"file_path": str(edit(e)), "old_string": data.code_line(50),
                                                   "new_string": "# undo me\n"}, ctx))),
        ToolCase("undo", "after-remove", lambda e: [("undo", {"path": _p(e, "scratch/undone.txt")})],
                 prepare=lambda e, ctx: (_write(e.ws / "scratch" / "undone.txt", "back\n"), e.js.call_tool(
                     e.registry.resolve("remove"), {"path": _p(e, "scratch/undone.txt"), "permanent": True}, ctx))),
        ToolCase("undo", "nothing-to-undo", lambda e: [("undo", {"path": _p(e, "text-1k.txt")})], expect="error"),
    ]
    return out


def _file_hash(env: Env, ctx, path: str) -> str:
    """The hash a read result prints for ``path``."""
    result = result_text(env.js, env.js.call_tool(env.registry.resolve("read"), {"file_path": path}, ctx))
    for word in result.replace("(", " ").replace(")", " ").replace(",", " ").split():
        if len(word) == 16 and all(c in "0123456789abcdef" for c in word):
            return word
    return ""


def search_cases(env: Env) -> list[ToolCase]:
    tree = lambda e: str(e.ws / "tree")  # noqa: E731
    S = "fs_search"
    return [
        ToolCase(S, "files-with-matches", lambda e: [(S, {"pattern": "needle_marker", "path": tree(e)})],
                 contains="file0."),
        ToolCase(S, "files-with-matches-named", lambda e: [(S, {"pattern": "needle_marker", "path": tree(e),
                                                                "output_mode": "files_with_matches"})],
                 contains="file0."),
        ToolCase(S, "content", lambda e: [(S, {"pattern": "needle_marker", "path": tree(e), "output_mode": "content"})],
                 contains="needle_marker found"),
        ToolCase(S, "content-without-line-numbers", lambda e: [(S, {"pattern": "needle_marker", "path": tree(e),
                                                                    "output_mode": "content",
                                                                    "show_line_numbers": False})]),
        ToolCase(S, "count", lambda e: [(S, {"pattern": "handler_", "path": tree(e), "output_mode": "count"})]),
        ToolCase(S, "files-glob", lambda e: [(S, {"pattern": "file1*.py", "path": tree(e), "output_mode": "files"})],
                 contains="file1"),
        ToolCase(S, "glob-filter", lambda e: [(S, {"pattern": "needle_marker", "path": tree(e), "glob": "*.py"})]),
        ToolCase(S, "file-type", lambda e: [(S, {"pattern": "needle_marker", "path": tree(e), "file_type": "md"})]),
        ToolCase(S, "context-lines", lambda e: [(S, {"pattern": "needle_marker", "path": tree(e),
                                                     "output_mode": "content", "context_lines": 3})]),
        ToolCase(S, "before-after", lambda e: [(S, {"pattern": "needle_marker", "path": tree(e),
                                                    "output_mode": "content", "before_context": 2,
                                                    "after_context": 5})]),
        ToolCase(S, "case-insensitive", lambda e: [(S, {"pattern": "needle_MARKER", "path": tree(e),
                                                        "case_insensitive": True})], contains="file0."),
        ToolCase(S, "head-limit-offset", lambda e: [(S, {"pattern": "handler_", "path": tree(e), "head_limit": 50,
                                                         "offset": 100, "output_mode": "content"})]),
        ToolCase(S, "multiline", lambda e: [(S, {"pattern": "found in file 0\\nNEEDLE", "path": tree(e),
                                                 "multiline": True, "output_mode": "content"})], contains="NEEDLE"),
        ToolCase(S, "many-results-capped", lambda e: [(S, {"pattern": "handler_", "path": tree(e),
                                                           "output_mode": "content"})]),
        ToolCase(S, "one-file", lambda e: [(S, {"pattern": "handler_77", "path": _p(e, "text-1m.txt"),
                                                "output_mode": "content"})], contains="handler_77"),
        ToolCase(S, "no-match", lambda e: [(S, {"pattern": "zz_not_anywhere_zz", "path": tree(e)})], expect=("ok",)),
        ToolCase(S, "bad-regex", lambda e: [(S, {"pattern": "(unclosed", "path": tree(e)})], expect="error"),
        ToolCase(S, "missing-path", lambda e: [(S, {"pattern": "x", "path": _p(e, "no-such-dir")})], expect="error"),
    ]


def shell_cases(env: Env) -> list[ToolCase]:
    jobs: dict = {}

    def start_job(e: Env, ctx, command: str = "sleep 30", key: str = "handle") -> None:
        tool = e.registry.resolve("shell")
        jobs[key] = _handle_of(result_text(e.js, e.js.call_tool(tool, {"command": command, "timeout": 1}, ctx)))

    sh = "shell"
    return [
        ToolCase(sh, "true", lambda e: [(sh, {"command": "true"})]),
        ToolCase(sh, "echo", lambda e: [(sh, {"command": "echo jsmark-echo"})], contains="jsmark-echo"),
        ToolCase(sh, "pipeline", lambda e: [(sh, {"command": f"cat {_p(e, 'text-1m.txt')} | grep -c handler"})]),
        ToolCase(sh, "output-1m", lambda e: [(sh, {"command": f"cat {_p(e, 'text-1m.txt')}"})]),
        ToolCase(sh, "stderr", lambda e: [(sh, {"command": "echo out; echo jsmark-err >&2"})], contains="jsmark-err"),
        ToolCase(sh, "exit-error", lambda e: [(sh, {"command": "exit 3"})], expect="error"),
        ToolCase(sh, "exit-answer", lambda e: [(sh, {"command": f"grep -q zz_nothing_zz {_p(e, 'text-1k.txt')}"})],
                 expect="no"),
        ToolCase(sh, "cwd", lambda e: [(sh, {"command": "pwd", "cwd": str(e.ws / "tree")})], contains="tree"),
        ToolCase(sh, "env", lambda e: [(sh, {"command": "echo $JSMARK_PASSED", "env": ["JSMARK_PASSED"]})],
                 contains="through"),
        ToolCase(sh, "keep-ansi", lambda e: [(sh, {"command": "printf '\\033[31mred\\033[0m'", "keep_ansi": True})]),
        ToolCase(sh, "description", lambda e: [(sh, {"command": "echo described", "description": "a described command"})]),
        ToolCase(sh, "handle", lambda e: [(sh, {"command": "sleep 5; echo late", "timeout": 1})],
                 samples_min=3, samples_max=3, warm=False),
        # one running job polled again and again
        ToolCase(sh, "poll", lambda e: [(sh, {"action": "poll", "handle": jobs.get("poll", "1")})],
                 prepare=lambda e, ctx: jobs.get("poll") or start_job(e, ctx, "sleep 60", key="poll"),
                 fresh=False),
        ToolCase(sh, "wait", lambda e: [(sh, {"action": "wait", "handle": jobs.get("handle", "1"), "timeout": 5})],
                 prepare=lambda e, ctx: start_job(e, ctx, "sleep 1.2; echo waited"), samples_min=3, samples_max=3,
                 warm=False),
        ToolCase(sh, "kill", lambda e: [(sh, {"action": "kill", "handle": jobs.get("handle", "1")})],
                 prepare=start_job, samples_min=3, samples_max=3, warm=False),
        ToolCase(sh, "action-run", lambda e: [(sh, {"action": "run", "command": "echo run"})]),
        ToolCase(sh, "poll-unknown-handle", lambda e: [(sh, {"action": "poll", "handle": "999"})], expect="error"),
        ToolCase(sh, "command-not-found", lambda e: [(sh, {"command": "jsmark-no-such-program"})], expect="error"),
        # pi's bash
        ToolCase("pi_bash", "echo", lambda e: [("pi_bash", {"command": "echo pi-bash"})], contains="pi-bash"),
        ToolCase("pi_bash", "timeout", lambda e: [("pi_bash", {"command": "echo t", "timeout": 5})]),
        ToolCase("pi_bash", "exit-error", lambda e: [("pi_bash", {"command": "exit 2"})], expect="error"),
    ]


def pi_cases(env: Env) -> list[ToolCase]:
    def edit_file(e, ctx):
        _write(e.ws / "scratch" / "pi.txt", "".join(data.code_line(n) for n in range(1, 300)))
        _read_first(e, ctx, str(e.ws / "scratch" / "pi.txt"))

    return [
        ToolCase("pi_read", "whole", lambda e: [("pi_read", {"path": _p(e, "text-100k.txt")})],
                 contains=data.code_line(10).strip()),
        ToolCase("pi_read", "offset-limit", lambda e: [("pi_read", {"path": _p(e, "text-1m.txt"), "offset": 1000,
                                                                    "limit": 50})], contains=data.code_line(1020).strip()),
        ToolCase("pi_read", "missing", lambda e: [("pi_read", {"path": _p(e, "nope.txt")})], expect="error"),
        ToolCase("pi_write", "new-file", lambda e: [("pi_write", {"path": _p(e, "scratch/pi-new.txt"),
                                                                  "content": "pi\n" * 100})]),
        ToolCase("pi_edit", "edits", lambda e: [("pi_edit", {"path": _p(e, "scratch/pi.txt"), "edits": [
            {"oldText": data.code_line(n), "newText": f"# pi {n}\n"} for n in (10, 20, 30)]})], prepare=edit_file),
        ToolCase("pi_edit", "no-match", lambda e: [("pi_edit", {"path": _p(e, "scratch/pi.txt"), "edits": [
            {"oldText": "not there at all", "newText": "x"}]})], prepare=edit_file, expect="error"),
    ]


def web_cases(env: Env) -> list[ToolCase]:
    F = "fetch"
    out = [
        ToolCase(F, "html-page", lambda e: [(F, {"url": e.url("/page.html")})], contains="jsmark-page-body"),
        ToolCase(F, "raw", lambda e: [(F, {"url": e.url("/page.html"), "raw": True})], contains="<h1>"),
        ToolCase(F, "text", lambda e: [(F, {"url": e.url("/text")})], contains="jsmark plain text"),
        ToolCase(F, "json", lambda e: [(F, {"url": e.url("/json")})], contains="jsmark"),
        ToolCase(F, "large-body", lambda e: [(F, {"url": e.url("/bytes/2000000")})]),
        ToolCase(F, "image", lambda e: [(F, {"url": e.url("/image.png")})], context=lambda e: {"vision_enabled": True}),
        ToolCase(F, "post-body", lambda e: [(F, {"url": e.url("/echo"), "method": "POST", "body": "jsmark-body",
                                                 "headers": {"Content-Type": "text/plain"}})], contains="jsmark-body"),
        ToolCase(F, "json-body", lambda e: [(F, {"url": e.url("/echo"), "method": "PUT",
                                                 "json_body": {"jsmark": "json-body"}})], contains="json-body"),
        ToolCase(F, "headers", lambda e: [(F, {"url": e.url("/echo"), "headers": {"X-Jsmark": "header-value"}})],
                 contains="header-value"),
        ToolCase(F, "save", lambda e: [(F, {"url": e.url("/bytes/500000"), "save": _p(e, "scratch/saved.txt")})]),
        ToolCase(F, "save-binary", lambda e: [(F, {"url": e.url("/binary"), "save": _p(e, "scratch/saved.bin")})]),
        ToolCase(F, "file-url", lambda e: [(F, {"url": "file://" + _p(e, "text-1k.txt")})], contains="handler_1"),
        ToolCase(F, "not-found", lambda e: [(F, {"url": e.url("/missing")})], expect="error"),
        ToolCase(F, "refused-connection", lambda e: [(F, {"url": "http://127.0.0.1:9/nothing"})], expect="error"),
        ToolCase(F, "bad-url", lambda e: [(F, {"url": "not a url"})], expect="error"),
    ]
    B = "browse"
    for dump in env.js.schema_enum(env.registry, B, "dump"):
        out.append(ToolCase(B, f"dump-{dump}", lambda e, d=dump: [(B, {"url": e.url("/page.html"), "dump": d})],
                            samples_min=3, samples_max=5))
    out += [
        ToolCase(B, "screenshot", lambda e: [(B, {"url": e.url("/page.html"), "screenshot": _p(e, "scratch/shot.png")})],
                 samples_min=3, samples_max=5),
        ToolCase(B, "file-url", lambda e: [(B, {"url": "file://" + _p(e, "page.html")})], samples_min=3, samples_max=5),
        ToolCase(B, "not-found", lambda e: [(B, {"url": e.url("/missing")})], expect="error", samples_min=3,
                 samples_max=5),
    ]
    P = "browser_probe"
    out += [
        ToolCase(P, "page", lambda e: [(P, {"target": e.url("/page.html"), "output_dir": _p(e, "scratch/probe")})],
                 samples_min=3, samples_max=3, warm=False),
        ToolCase(P, "file", lambda e: [(P, {"target": _p(e, "page.html"), "output_dir": _p(e, "scratch/probe")})],
                 samples_min=3, samples_max=3, warm=False),
        ToolCase(P, "click-press-hold", lambda e: [(P, {"target": _p(e, "page.html"), "click": "#go", "press": "Tab",
                                                        "hold_ms": 50, "settle_ms": 50,
                                                        "output_dir": _p(e, "scratch/probe")})],
                 samples_min=3, samples_max=3, warm=False),
        ToolCase(P, "viewport", lambda e: [(P, {"target": _p(e, "page.html"), "viewport_width": 400,
                                                "viewport_height": 300, "output_dir": _p(e, "scratch/probe")})],
                 samples_min=3, samples_max=3, warm=False),
        ToolCase(P, "missing-target", lambda e: [(P, {"target": _p(e, "no-such.html")})], expect="error",
                 samples_min=3, samples_max=3, warm=False),
    ]
    out += [
        ToolCase("serper_search", "query", lambda e: [("serper_search", {"query": "jsmark"})], contains="jsmark hit 0"),
        ToolCase("serper_search", "num", lambda e: [("serper_search", {"query": "jsmark", "num": 50})],
                 contains="jsmark hit 49"),
        ToolCase("tavily_search", "query", lambda e: [("tavily_search", {"query": "jsmark"})], contains="jsmark hit 0"),
        ToolCase("tavily_search", "max-results", lambda e: [("tavily_search", {"query": "jsmark", "max_results": 20})],
                 contains="jsmark hit 19"),
        ToolCase("grok_search", "question", lambda e: [("grok_search", {"question": "jsmark"})],
                 contains="jsmark grok answer"),
        ToolCase("grok_search", "domains-no-x", lambda e: [("grok_search", {
            "question": "jsmark", "allowed_domains": ["example.com"], "x_search": False})],
                 contains='"allowed_domains": ["example.com"]', absent="x_search"),
        ToolCase("grok_search", "excluded-domains", lambda e: [("grok_search", {
            "question": "jsmark", "excluded_domains": ["example.org"]})],
                 contains=('"excluded_domains": ["example.org"]', "x_search")),
        ToolCase("exa_search", "query", lambda e: [("exa_search", {"query": "jsmark"})], contains="jsmark hit 0"),
        ToolCase("exa_search", "num-text-chars", lambda e: [("exa_search", {"query": "jsmark", "num": 30,
                                                                            "text_chars": 300})],
                 contains="jsmark hit 29"),
        ToolCase("docs_search", "library", lambda e: [("docs_search", {"library": "prompt-toolkit"})],
                 contains="jsmark docs line"),
        ToolCase("docs_search", "topic-tokens", lambda e: [("docs_search", {"library": "prompt-toolkit",
                                                                            "topic": "keys", "tokens": 20000})],
                 contains="topic: keys"),
        ToolCase("docs_search", "no-library", lambda e: [("docs_search", {"library": "nothing-at-all"})]),
        ToolCase("jev", "noul", lambda e: [("jev", {"state": '{"claim": "x"}', "questions": [{"question": "Is it?"}]})],
                 contains="noul"),
        ToolCase("jev", "choice-score", lambda e: [("jev", {"state": "plain text state", "questions": [
            {"question": "Which?", "kind": "choice", "options": ["a=first", "b=second", "c"]},
            {"question": "How good?", "kind": "score", "options": ["bad", "fair", "good"]}]})], contains="choice a"),
        ToolCase("jev", "check-order", lambda e: [("jev", {"state": "s", "check_order": True, "questions": [
            {"question": "Which?", "kind": "choice", "options": ["a", "b"]}]})], contains="reversed"),
        ToolCase("jev", "bad-question", lambda e: [("jev", {"state": "s", "questions": [
            {"question": "Which?", "kind": "choice", "options": ["only"]}]})], expect="error"),
    ]
    return out


def meta_cases(env: Env) -> list[ToolCase]:
    skills = env.js.skill_names()
    nb = lambda e: _p(e, "scratch/book.ipynb")  # noqa: E731

    def notebook(e, ctx):
        shutil.copyfile(e.ws / "book.ipynb", e.ws / "scratch" / "book.ipynb")
        _read_first(e, ctx, nb(e))

    counter = [0]

    def version() -> str:
        counter[0] += 1
        return str(counter[0])

    out = [
        ToolCase("plan", "new", lambda e: [("plan", {"plan_name": "jsmark", "version": version(),
                                                     "content": "# plan\n\n" + "- step\n" * 200})]),
        ToolCase("plan", "overwrite", lambda e: [("plan", {"plan_name": "jsmark-fixed", "version": "1",
                                                           "content": "# again\n", "overwrite": True})]),
        ToolCase("plan", "exists", lambda e: [("plan", {"plan_name": "jsmark-fixed", "version": "1",
                                                        "content": "# again\n"})],
                 prepare=lambda e, ctx: e.js.call_tool(e.registry.resolve("plan"), {
                     "plan_name": "jsmark-fixed", "version": "1", "content": "#\n", "overwrite": True}, ctx),
                 expect="error"),
        ToolCase("notebook_edit", "replace", lambda e: [("notebook_edit", {"file_path": nb(e), "cell_id": "c1",
                                                                           "new_source": "x = 'replaced'\n"})],
                 prepare=notebook),
        ToolCase("notebook_edit", "replace-markdown", lambda e: [("notebook_edit", {
            "file_path": nb(e), "cell_id": "m2", "new_source": "# new heading\n", "cell_type": "markdown",
            "edit_mode": "replace"})], prepare=notebook),
        ToolCase("notebook_edit", "insert-code", lambda e: [("notebook_edit", {
            "file_path": nb(e), "cell_id": "c4", "new_source": "y = 1\n", "cell_type": "code", "edit_mode": "insert"})],
                 prepare=notebook),
        ToolCase("notebook_edit", "insert-raw", lambda e: [("notebook_edit", {
            "file_path": nb(e), "cell_id": "c4", "new_source": "raw text\n", "cell_type": "raw", "edit_mode": "insert"})],
                 prepare=notebook),
        ToolCase("notebook_edit", "delete", lambda e: [("notebook_edit", {"file_path": nb(e), "cell_id": "c7",
                                                                          "edit_mode": "delete"})], prepare=notebook),
        ToolCase("notebook_edit", "missing-cell", lambda e: [("notebook_edit", {"file_path": nb(e), "cell_id": "zz",
                                                                                "new_source": "x"})],
                 prepare=notebook, expect="error"),
    ]
    for name in skills:
        out.append(ToolCase("skill", f"load-{slug(name)}", lambda e, n=name: [("skill", {"name": n})]))
    out.append(ToolCase("skill", "missing", lambda e: [("skill", {"name": "no-such-skill-at-all"})], expect="error"))
    # tool_discovery, on a surface whose lazy tools are every tool but read
    D = "tool_discovery"
    surface = lambda e: e.js.lazy_surface(e)  # noqa: E731
    out += [
        ToolCase("tool-discovery", "index", lambda e: [(D, {})], registry=surface, fresh=True),
        ToolCase("tool-discovery", "query", lambda e: [(D, {"query": "edit a notebook cell"})], registry=surface),
        ToolCase("tool-discovery", "kind-native", lambda e: [(D, {"query": "search", "kind": "native"})],
                 registry=surface),
        ToolCase("tool-discovery", "kind-skill", lambda e: [(D, {"kind": "skill"})], registry=surface),
        ToolCase("tool-discovery", "kind-mcp", lambda e: [(D, {"kind": "mcp"})], registry=surface),
        ToolCase("tool-discovery", "source", lambda e: [(D, {"source": "fs"})], registry=surface),
        ToolCase("tool-discovery", "offset", lambda e: [(D, {"offset": 5})], registry=surface),
        ToolCase("tool-discovery", "load", lambda e: [(D, {"load": "native:notebook_edit"})], registry=surface),
        ToolCase("tool-discovery", "load-missing", lambda e: [(D, {"load": "native:zz_nothing"})], registry=surface,
                 expect="error"),
        ToolCase("tool-discovery", "bad-kind", lambda e: [(D, {"kind": "zz"})], registry=surface, expect="error"),
    ]
    return out


def _handle_of(text: str) -> str:
    """The job handle a result names (`handle 3`, `handle="3"`, `HANDLE 3`)."""
    words = text.replace("=", " ").replace('"', " ").replace(",", " ").replace("(", " ").replace(")", " ").split()
    for index, word in enumerate(words[:-1]):
        if word.lower() == "handle" and words[index + 1].isdigit():
            return words[index + 1]
    return "1"


def kernel_cases(env: Env) -> list[ToolCase]:
    """One live kernel serves every kernel case (the `kernel` shared
    context); ``start`` restarts it each sample, the cold start."""
    K = "kernel"
    jobs: dict = {}

    def job(e, ctx, code="import time; time.sleep(30)"):
        text = result_text(e.js, e.js.call_tool(e.registry.resolve(K), {"code": code, "timeout": 1}, ctx))
        jobs["handle"] = _handle_of(text)

    def k(name, calls, **kw):
        return ToolCase(K, name, calls, shared="kernel", **kw)

    cases = [
        k("start", lambda e: [(K, {"code": "1 + 1", "restart": True})], samples_min=3, samples_max=3, warm=False),
        k("expression", lambda e: [(K, {"code": "21 * 2"})], contains="42"),
        k("print", lambda e: [(K, {"code": "for i in range(100): print('jsmark-out', i)"})], contains="jsmark-out 99"),
        k("error", lambda e: [(K, {"code": "1 / 0"})], expect="any", contains="ZeroDivisionError"),
        k("state-kept", lambda e: [(K, {"code": "jsmark_value"})], contains="7",
          prepare=lambda e, ctx: e.js.call_tool(e.registry.resolve(K), {"code": "jsmark_value = 7"}, ctx)),
        k("large-output", lambda e: [(K, {"code": "print('x' * 500000)"})]),
        k("action-run", lambda e: [(K, {"action": "run", "code": "2"})]),
        k("handle", lambda e: [(K, {"code": "import time; time.sleep(3)", "timeout": 1})], samples_min=3,
          samples_max=3, prepare=lambda e, ctx: e.js.call_tool(e.registry.resolve(K), {"code": "1", "restart": True},
                                                               ctx)),
        k("poll", lambda e: [(K, {"action": "poll", "handle": jobs.get("handle", "1")})], prepare=job,
          samples_min=3, samples_max=3, warm=False),
        k("wait", lambda e: [(K, {"action": "wait", "handle": jobs.get("handle", "1"), "timeout": 5})],
          prepare=lambda e, ctx: job(e, ctx, "import time; time.sleep(1.2); print('waited')"),
          samples_min=3, samples_max=3, warm=False),
        k("interrupt", lambda e: [(K, {"action": "interrupt", "handle": jobs.get("handle", "1")})],
          prepare=job, samples_min=3, samples_max=3, warm=False),
    ]
    for level in env.js.schema_enum(env.registry, K, "verbosity"):
        cases.append(k(f"verbosity-{level}", lambda e, v=level: [(K, {"code": "print('v'); 5", "verbosity": v})]))
    return cases


def toolbox_cases(env: Env) -> list[ToolCase]:
    T = "toolbox"
    def source(name: str) -> str:
        return (f'def {name}(text: str) -> dict:\n    """JS Mark saved tool: count the words of text."""\n'
                "    words = text.split()\n    return {'words': len(words), 'first': words[:3]}\n")

    def saved(e, ctx):
        e.js.call_tool(e.registry.resolve(T), {"action": "save", "name": "jsmark_tool", "source": source("jsmark_tool"),
                                               "note": "first", "scope": "local"}, ctx)
        e.js.call_tool(e.registry.resolve(T), {"action": "save", "name": "jsmark_tool", "source": source("jsmark_tool") + "# 2\n",
                                               "note": "second"}, ctx)

    out = [
        ToolCase(T, "list", lambda e: [(T, {"action": "list"})], prepare=saved),
        ToolCase(T, "save-local", lambda e: [(T, {"action": "save", "name": "jsmark_local", "source": source("jsmark_local"),
                                                  "note": "a note", "scope": "local"})]),
        ToolCase(T, "save-global", lambda e: [(T, {"action": "save", "name": "jsmark_global", "source": source("jsmark_global"),
                                                   "scope": "global"})]),
        ToolCase(T, "load", lambda e: [(T, {"action": "load", "name": "jsmark_tool"})], prepare=saved, shared="kernel"),
        ToolCase(T, "history", lambda e: [(T, {"action": "history", "name": "jsmark_tool"})], prepare=saved),
        ToolCase(T, "restore", lambda e: [(T, {"action": "restore", "name": "jsmark_tool", "revision": 1})],
                 prepare=saved),
        # A name no saved tool has loads every saved tool (as of this writing).
        ToolCase(T, "load-unknown-name", lambda e: [(T, {"action": "load", "name": "zz_no_tool"})], expect="any",
                 shared="kernel"),
    ]
    for level in env.js.schema_enum(env.registry, T, "verbosity"):
        out.append(ToolCase(T, f"list-{level}", lambda e, v=level: [(T, {"action": "list", "verbosity": v})],
                            prepare=saved))
    return out


def lsp_cases(env: Env) -> list[ToolCase]:
    L = "lsp"
    mod = lambda e: _p(e, "mod.py")  # noqa: E731
    out = []
    for op in env.js.schema_enum(env.registry, L, "operation"):
        args = {"operation": op, "file_path": None}
        if op != "diagnostics":
            args.update(line=3, character=6)
        out.append(ToolCase(L, op, lambda e, a=args: [(L, {**a, "file_path": mod(e)})], fresh=False))
    out += [
        ToolCase(L, "by-symbol", lambda e: [(L, {"operation": "references", "file_path": mod(e), "line": 9,
                                                 "symbol": "handler_5"})], fresh=False),
        ToolCase(L, "no-server", lambda e: [(L, {"operation": "hover", "file_path": _p(e, "text-1k.txt"), "line": 1,
                                                 "character": 1})], expect="error"),
    ]
    return out


def terminal_cases(env: Env) -> list[ToolCase]:
    TS, SN = "terminal_session", "terminal_snapshot"
    sessions: dict = {}
    counter = [0]

    def started(e, ctx):
        if sessions.get("name"):
            e.js.call_tool(e.registry.resolve(TS), {"action": "stop", "session": sessions["name"]}, ctx)
        counter[0] += 1
        name = f"s{counter[0]}"
        sessions["name"] = name
        e.js.call_tool(e.registry.resolve(TS), {"action": "start", "session": name, "command": "bash --norc",
                                                "wait_ms": 100, "cwd": str(e.ws)}, ctx)

    def stop_all(e, results):
        return ""

    s = lambda: sessions.get("name", "s1")  # noqa: E731
    cases = [
        ToolCase(TS, "start-stop", lambda e: [(TS, {"action": "start", "session": "fresh", "command": "bash --norc",
                                                    "wait_ms": 100, "cols": 100, "rows": 30, "cwd": str(e.ws)}),
                                              (TS, {"action": "stop", "session": "fresh"})],
                 samples_min=3, samples_max=5),
        ToolCase(TS, "send-text", lambda e: [(TS, {"action": "send", "session": s(), "text": "echo jsmark-term\n",
                                                   "wait_ms": 100})], prepare=started, samples_min=3, samples_max=5),
        ToolCase(TS, "send-keys", lambda e: [(TS, {"action": "send", "session": s(), "keys": "C-c", "wait_ms": 50})],
                 prepare=started, samples_min=3, samples_max=5),
        ToolCase(TS, "look", lambda e: [(TS, {"action": "look", "session": s(), "wait_ms": 0})], prepare=started,
                 samples_min=3, samples_max=5),
        ToolCase(TS, "list", lambda e: [(TS, {"action": "list"})], prepare=started, samples_min=3, samples_max=5),
        ToolCase(TS, "send-wait-for", lambda e: [(TS, {"action": "send", "session": s(), "text": "echo jsmark-done\n",
                                                       "wait_for": "^jsmark-done", "wait_ms": 2000})],
                 prepare=started, samples_min=3, samples_max=5),
        ToolCase(TS, "resize", lambda e: [(TS, {"action": "resize", "session": s(), "cols": 100, "rows": 30,
                                                "wait_ms": 50})], prepare=started, samples_min=3, samples_max=5),
        ToolCase(TS, "stop", lambda e: [(TS, {"action": "stop", "session": s()})], prepare=started, samples_min=3,
                 samples_max=5),
        ToolCase(TS, "look-missing", lambda e: [(TS, {"action": "look", "session": "zz-none"})], expect="error"),
        ToolCase(SN, "snapshot", lambda e: [(SN, {"session": s(), "wait_ms": 0})], prepare=started, samples_min=3,
                 samples_max=5, check=stop_all),
        ToolCase(SN, "snapshot-to-file", lambda e: [(SN, {"session": s(), "output_path": _p(e, "scratch/term.png"),
                                                          "wait_ms": 0})], prepare=started, samples_min=3,
                 samples_max=5),
        ToolCase(SN, "missing-session", lambda e: [(SN, {"session": "zz-none"})], expect="error"),
    ]
    return [replace(case, shared="terminal") for case in cases]


def wiki_cases(env: Env) -> list[ToolCase]:
    vault = lambda e: _p(e, "scratch/vault")  # noqa: E731
    counter = [0]

    def fresh_vault(e, ctx):
        root = e.ws / "scratch" / "vault"
        if root.exists():
            shutil.rmtree(root)
        e.js.make_vault(root)

    def slugged() -> str:
        counter[0] += 1
        return f"jsmark-page-{counter[0]}"

    W = "wiki_write"
    out = [
        ToolCase("wiki_convert", "markdown", lambda e: [("wiki_convert", {"path": _p(e, "pages.md")})]),
        ToolCase("wiki_convert", "html", lambda e: [("wiki_convert", {"path": _p(e, "page.html")})]),
        ToolCase("wiki_convert", "pdf-into-vault", lambda e: [("wiki_convert", {"path": _p(e, "doc.pdf"),
                                                                                "vault": vault(e)})],
                 prepare=fresh_vault),
        ToolCase("wiki_convert", "missing", lambda e: [("wiki_convert", {"path": _p(e, "no.md")})], expect="error"),
    ]
    for kind in env.js.schema_enum(env.registry, W, "kind"):
        args = {"kind": kind, "body": "jsmark page body\n\n" + "Text of the page. " * 200, "title": f"JS Mark {kind}",
                "tags": "jsmark,bench"}
        if kind == "source":
            args.update(source="inbox/unit/source.md")
        if kind == "concept":
            args.update(confidence="medium", source_count=2)
        out.append(ToolCase(W, kind, lambda e, a=args: [(W, {**a, "vault": vault(e), "slug": slugged()})],
                            prepare=fresh_vault))
    out += [
        ToolCase(W, "overwrite", lambda e: [(W, {"vault": vault(e), "kind": "entity", "slug": "fixed", "body": "b",
                                                 "title": "Fixed", "overwrite": True})], prepare=fresh_vault),
        ToolCase(W, "override-dedup", lambda e: [(W, {"vault": vault(e), "kind": "entity", "slug": "fixed-2",
                                                      "body": "b", "title": "Fixed", "override_dedup": True})],
                 prepare=fresh_vault),
        ToolCase(W, "no-vault", lambda e: [(W, {"vault": _p(e, "scratch/not-a-vault"), "kind": "entity",
                                                "body": "b"})], expect="error"),
        ToolCase("wiki_finish_ingest", "unit", lambda e: [("wiki_finish_ingest", {
            "vault": vault(e), "unit": "unit", "title": "JS Mark source", "note": "pages written"})],
                 prepare=lambda e, ctx: (fresh_vault(e, ctx), e.js.inbox_unit(e.ws / "scratch" / "vault")),
                 samples_min=3, samples_max=5),
        ToolCase("wiki_finish_ingest", "missing-unit", lambda e: [("wiki_finish_ingest", {
            "vault": vault(e), "unit": "zz", "title": "t"})], prepare=fresh_vault, expect="error"),
    ]
    return out


def swarm_cases(env: Env) -> list[ToolCase]:
    """The bus tools on a bus of four agents in the run's work directory,
    and each of them off a bus."""
    room = env.work / "swarm"
    counter = [0]

    def on_bus(e):
        counter[0] += 1
        return {"swarm": e.js.swarm_agent(room / f"agent{counter[0] % 4}")}

    def posted(e, ctx):
        e.js.call_tool(e.registry.resolve("post_task"), {"title": "jsmark task"}, ctx)

    def taken(e, ctx):
        posted(e, ctx)
        e.js.call_tool(e.registry.resolve("take_task"), {"id": e.js.newest_task(ctx)}, ctx)

    cases = [
        ("send", "to-one", lambda e: {"to": "agent1", "text": "jsmark message"}, None, "ok"),
        ("send", "broadcast", lambda e: {"to": "*", "text": "jsmark to all", "kind": "say"}, None, "ok"),
        ("send", "empty-text", lambda e: {"to": "agent1", "text": " "}, None, "error"),
        ("who", "roster", lambda e: {}, None, "ok"),
        ("claim", "claim", lambda e: {"key": "jsmark-key", "ttl": 60}, None, "ok"),
        ("release", "release", lambda e: {"key": "jsmark-key"},
         lambda e, ctx: e.js.call_tool(e.registry.resolve("claim"), {"key": "jsmark-key"}, ctx), "ok"),
        ("subscribe", "on", lambda e: {"kind": "news"}, None, "ok"),
        ("subscribe", "off", lambda e: {"kind": "news", "off": True}, None, "ok"),
        ("wake_me", "in", lambda e: {"seconds": 30}, None, "ok"),
        ("post_task", "post", lambda e: {"title": "jsmark task", "body": "do the thing"}, None, "ok"),
        ("tasks", "board", lambda e: {}, posted, "ok"),
        ("take_task", "take", lambda e: {"id": e.js.newest_task(None)}, posted, "ok"),
        ("finish_task", "finish", lambda e: {"id": e.js.newest_task(None), "result": "done"}, taken, "ok"),
        ("take_task", "missing", lambda e: {"id": 99999}, None, "ok"),
        ("recruit", "recruit", lambda e: {"name": "recruit", "opener": "hello"}, None, "error"),
        ("retire", "retire", lambda e: {"handoff": "all done"}, None, "ok"),
    ]
    out = [ToolCase(tool, name, lambda e, t=tool, a=args: [(t, a(e))], context=on_bus, prepare=prep, expect=want)
           for tool, name, args, prep, want in cases]
    for tool in sorted({row[0] for row in cases}):
        args = next(row[2] for row in cases if row[0] == tool)
        out.append(ToolCase(tool, "off-bus", lambda e, t=tool, a=args: [(t, a(e))], expect="error"))
    return out


# --------------------------------------------------- batches, results, refusals

def batch_cases(env: Env) -> list[ToolCase]:
    made = [0]

    def fresh_batch(e: Env) -> str:
        made[0] += 1
        return _p(e, f"scratch/batch-out-{made[0]}.txt")

    width = int(getattr(env.js.STOCK_CONTEXT, "max_parallel_tools", 0) or 0) or env.js.setting("PARALLEL_TOOLS_MAX")
    files = [f"text-{name}.txt" for name in ("1k", "100k", "1m")]
    out = []
    for n in range(1, width + 1):
        out.append(ToolCase("batches", f"read-only-{n}", lambda e, n=n: [
            ("read", {"file_path": _p(e, files[i % 3]), "start_line": 1 + 50 * i, "end_line": 200 + 50 * i})
            for i in range(n)]))
    out.append(ToolCase("batches", f"read-only-{2 * width}", lambda e: [
        ("fs_search", {"pattern": f"handler_{i}\\b", "path": _p(e, "tree")}) for i in range(2 * width)]))
    out.append(ToolCase("batches", "search-and-read", lambda e: [
        ("fs_search", {"pattern": "needle_marker", "path": _p(e, "tree")}),
        ("read", {"file_path": _p(e, "text-100k.txt")}),
        ("fs_search", {"pattern": "handler_9", "path": _p(e, "text-1m.txt"), "output_mode": "count"}),
        ("read", {"file_path": _p(e, "book.ipynb")})]))
    out.append(ToolCase("batches", "mixed-read-write", lambda e: [
        ("read", {"file_path": _p(e, "text-1k.txt")}),
        ("read", {"file_path": _p(e, "text-100k.txt")}),
        ("write", {"file_path": (out := fresh_batch(e)), "content": "x\n"}),
        ("read", {"file_path": out}),
        ("shell", {"command": "echo batch"}),
        ("read", {"file_path": _p(e, "text-1m.txt"), "start_line": 1, "end_line": 10})]))
    out.append(ToolCase("batches", "shell-reads", lambda e: [
        ("shell", {"command": f"wc -l {_p(e, 'text-1m.txt')} # {i}"}) for i in range(width)]))
    return out


def result_cases(env: Env) -> list[ToolCase]:
    inline = env.js.setting("TOOL_RESULT_INLINE_MAX")
    cap = env.js.setting("TOOL_RESULT_MAX")
    batch = getattr(env.cfg, "max_tool_results_per_turn_bytes", 0)
    sizes = {"1k": 1000, "below-inline": inline - 200, "above-inline": inline + 200,
             "below-cap": cap - 200, "above-cap": cap + 200, "4x-cap": 4 * cap, "10m": 10_000_000}
    out = []
    for name, size in sizes.items():
        out.append(ToolCase("results", f"shell-{name}", lambda e, s=size: [
            ("shell", {"command": f"head -c {s} {_p(e, 'text-30m.txt')}"})]))
    for name, size in sizes.items():
        if size <= 30_000_000:
            out.append(ToolCase("results", f"read-bytes-{name}", lambda e, s=size: [
                ("read", {"file_path": _p(e, "text-30m.txt"), "start_byte": 0, "end_byte": s})]))
    if batch:
        each = batch // 3
        out.append(ToolCase("results", "batch-over-turn-cap", lambda e: [
            ("shell", {"command": f"head -c {each} {_p(e, 'text-30m.txt')} # {i}"}) for i in range(5)]))
    return out


def refusal_cases(env: Env, tools) -> list[ToolCase]:
    """For every tool, what a model can get wrong about its schema: a
    required parameter left out, a parameter of the wrong type, and an
    argument the tool does not have; plus a call to a tool that does not
    exist and arguments that are not JSON."""
    out = []
    for tool in tools:
        schema = tool.openai_spec()["function"]["parameters"]
        props = schema.get("properties", {})
        required = list(schema.get("required") or [])
        if required:
            out.append(ToolCase("refusals", f"{slug(tool.name)}-missing-required",
                                lambda e, t=tool.name: [(t, {})], expect="error",
                                context=_bus_context if tool.source == "swarm" else None))
        typed = next(((k, v) for k, v in props.items() if v.get("type") in ("integer", "boolean", "array", "object")),
                     None)
        if typed is not None:
            name, spec = typed
            bad = {"integer": "not a number", "boolean": "maybe", "array": 17, "object": 17}[spec["type"]]
            args = {k: _good_value(props[k]) for k in required}
            args[name] = bad
            out.append(ToolCase("refusals", f"{slug(tool.name)}-wrong-type-{slug(name)}",
                                lambda e, t=tool.name, a=args: [(t, a)], expect="error",
                                context=_bus_context if tool.source == "swarm" else None))
    out += [
        ToolCase("refusals", "unknown-tool", lambda e: [("zz_no_such_tool", {"x": 1})], expect="error"),
        ToolCase("refusals", "mistyped-tool", lambda e: [("raed", {"file_path": "x"})], expect="error"),
    ]
    return out


def _good_value(spec: dict) -> Any:
    kind = spec.get("type")
    if spec.get("enum"):
        return spec["enum"][0]
    return {"integer": 1, "number": 1, "boolean": False, "array": [], "object": {}}.get(kind, "jsmark")


def _bus_context(env: Env) -> dict:
    return {"swarm": env.js.swarm_agent(env.work / "swarm" / "agent0")}


# ------------------------------------------------------------------ all

def generate_cases(env: Env) -> list[ToolCase]:
    """generate: every call a dry run, so the request is built through the
    `js generate` pipeline and checked, and nothing is sent or paid for."""
    url = "http://127.0.0.1:9/v1"

    def at(model: str) -> str:
        return url.replace("//", f"//{model}@", 1)

    def inputs(e, _ctx) -> None:
        media = e.ws / "media"
        media.mkdir(exist_ok=True)
        for name in ("a.png", "b.png", "mask.png", "markup.png"):
            (media / name).write_bytes(data.png())
        (media / "clip.mp4").write_bytes(b"\0" * 16)
        (media / "talk.mp3").write_bytes(b"\0" * 16)
        (media / "plan.json").write_text('{"sections": []}', encoding="utf-8")

    def case(name: str, args: dict, expect: str = "ok", contains: str = "") -> ToolCase:
        return ToolCase("generate", name, lambda e: [("generate", {**args, "dry_run": True})], expect=expect,
                        contains=contains, prepare=inputs)

    return [
        case("t2i-writer", {"operation": "t2i", "prompt": "owl", "model": "gpt-image-1.5", "url": url,
                            "output": "media/out.png", "format": "png", "count": 2, "size": "1024x1024",
                            "quality": "high", "background": "opaque", "params": {"seed": 7}, "enhance": True,
                            "writer": "gpt-image", "enhance_model": "m", "enhance_url": url},
             contains="media-agents/gpt-image"),
        case("t2i-diffusion", {"operation": "t2i", "prompt": "owl", "url": at("noct"), "width": 1024, "height": 768, "steps": 30, "cfg": 4.5,
                               "negative_prompt": "blurry", "seed": 42, "sampler": "euler", "scheduler": "karras",
                               "lora": ["ink=0.8"]},
             contains='"num_inference_steps": 30'),
        case("i2i-mask", {"operation": "i2i", "prompt": "owl", "url": at("gpt-image-1.5"), "image": "media/a.png",
                          "ref": ["media/b.png"], "mask": "media/mask.png"}),
        case("i2i-markup", {"operation": "i2i", "prompt": "owl", "url": at("gpt-image-1.5"), "image": "media/a.png",
                            "markup": "media/markup.png"}),
        case("t2v-submit", {"operation": "t2v", "prompt": "owl", "url": at("grok-imagine-video"), "aspect_ratio": "16:9",
                            "resolution": "720p", "duration": 4, "audio": True, "submit_only": True}),
        case("i2v", {"operation": "i2v", "prompt": "owl", "url": at("grok-imagine-video"), "first_frame": "media/a.png",
                     "last_frame": "media/b.png", "keyframe": ["1=media/b.png"]}),
        case("r2v", {"operation": "r2v", "prompt": "owl", "url": at("grok-imagine-video"), "ref": ["media/a.png"]}),
        case("v2v", {"operation": "v2v", "prompt": "owl", "url": at("grok-imagine-video"), "video": "media/clip.mp4"}),
        case("extend-video", {"operation": "extend-video", "prompt": "owl", "url": at("grok-imagine-video"),
                              "video": "media/clip.mp4"}),
        case("tts", {"operation": "tts", "prompt": "hello", "model": "gpt-4o-mini-tts", "url": url, "voice": "coral",
                     "instructions": "calm", "language": "en"}),
        case("voices", {"list_voices": True, "url": at("eleven")}),
        case("stt", {"operation": "stt", "url": at("whisper-1"), "audio_file": "media/talk.mp3", "timestamps": True,
                     "diarize": True, "language": "en"}),
        case("music", {"operation": "music", "prompt": "rain", "url": at("music_v1"), "lyrics": "la la",
                       "duration": 10}),
        case("music-plan", {"operation": "music", "url": at("music_v1"), "composition_plan": "media/plan.json"}),
        case("music-instrumental", {"operation": "music", "prompt": "rain", "url": at("music_v1"),
                                    "instrumental": True}),
        case("sfx", {"operation": "sfx", "prompt": "rain", "url": at("eleven_text_to_sound_v2"), "loop": True,
                     "duration": 3}),
        case("resume", {"resume": "job1", "url": at("grok-imagine-video")}),
        case("space", {"operation": "t2i", "prompt": "owl", "space": "owner/space", "api_name": "/generate"}),
        case("no-first-frame", {"operation": "i2v", "prompt": "owl", "url": at("grok-imagine-video")},
             expect="error"),
        case("writer-outside-media-agents", {"operation": "t2i", "prompt": "owl", "url": at("gpt-image-1.5"),
                                             "writer": "defaultagent"}, expect="error"),
    ]


BUILDERS = (file_cases, search_cases, shell_cases, pi_cases, web_cases, meta_cases, kernel_cases, toolbox_cases,
            lsp_cases, terminal_cases, wiki_cases, swarm_cases, batch_cases, result_cases, generate_cases)


def tool_cases(env: Env) -> list[ToolCase]:
    out = [case for build in BUILDERS for case in build(env)]
    out += refusal_cases(env, mark_tools(env.registry))
    return out


def mark_tools(registry) -> list:
    """The registry's tools Tool Mark covers."""
    return [tool for tool in registry.tools if not agent_mark_tool(tool)]


def test_name(tool_name: str) -> str:
    """A tool's test id within Tool Mark: ``fs_search`` is ``fs-search``."""
    return slug(tool_name)


def cases(env: Env) -> list[Case]:
    return [to_case(env, case) for case in tool_cases(env)]
