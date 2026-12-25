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
        # keeps its read ledger and its spilled results.
        self.chats += 1
        chat = self.work / "chats" / str(self.chats)
        chat.mkdir(parents=True, exist_ok=True)
        self.js.attach_chat(ctx, chat / "session.jsonl")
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


# A tool's name in the js of an older commit (`--against`, `--record-reference`).
_NAMED_BEFORE = {"context7": "docs_search"}


def _sample(env: Env, case: ToolCase, state: dict) -> tuple[float, str]:
    js = env.js
    ctx = state.get("ctx")
    named = state["registry"].by_name
    calls = [(name if name in named else _NAMED_BEFORE.get(name, name), args) for name, args in case.calls(env)]
    pcs = [js.PendingToolCall(id=f"jsmark-{i}", name=name, arg_chunks=[json.dumps(args)])
           for i, (name, args) in enumerate(calls)]
    registry = state["registry"]
    dispatch_registry = registry.dispatch_registry() if hasattr(registry, "dispatch_registry") else registry
    pcs, _stats = js.tool_calls.normalize_tool_call_batch(pcs, dispatch_registry, ctx)
    tracker = js.tool_errors.ToolErrorTracker()

    async def run():
        records = await js.turn_dispatch.dispatch_batch(
            pcs, state["telemetry"], env.cfg.max_tool_result_bytes, False, tracker, dispatch_registry, ctx,
            env.loop)
        return js.result_caps.cap_batch_results([r for _, _, r in records],
                                                getattr(env.cfg, "max_tool_results_per_turn_bytes", 0),
                                                context=ctx), records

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
    state: dict = {"telemetry": env.js.telemetry()}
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


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _read_first(env: Env, ctx, path: str) -> None:
    """A read of ``path`` on ``ctx``, as the model would have made before an edit."""
    env.js.call_tool(env.registry.resolve("read"), {"path": path}, ctx)


def file_cases(env: Env) -> list[ToolCase]:
    L = data.line_count(data.SIZES["1m"])

    def read(name: str, file: str, contains: str = "", **more) -> ToolCase:
        args = {key: more.pop(key) for key in ("offset", "limit") if key in more}
        return ToolCase("read", name, lambda e: [("read", {"path": _p(e, file), **args})], contains=contains, **more)

    out = [
        # read
        read("whole-1k", "text-1k.txt", data.code_line(3).strip()),
        read("whole-100k", "text-100k.txt", (data.code_line(3).strip(), "offset=")),
        read("whole-1m", "text-1m.txt", (data.code_line(3).strip(), "offset=")),
        read("whole-30m", "text-30m.txt", (data.code_line(3).strip(), "offset=")),
        read("line-range", "text-1m.txt", data.code_line(5050).strip(), offset=5000, limit=101),
        read("line-range-to-end", "text-1m.txt", data.code_line(L - 5).strip(), offset=L - 20),
        read("range-of-30m", "text-30m.txt", data.code_line(300_050).strip(), offset=300_000, limit=101),
        read("long-lines", "long-lines.txt"),
        read("no-line-breaks", "one-line.txt", "Line 1 is "),
        read("pdf", "doc.pdf", "jsmark pdf line 7"),
        read("image", "image.png", context=lambda e: {"vision_enabled": True}),
        read("image-without-vision", "image.png"),
        read("notebook", "book.ipynb", "jsmark cell 4"),
        read("notebook-line-range", "book.ipynb", offset=1, limit=40),
        read("same-lines-again", "text-100k.txt",
             prepare=lambda e, ctx: _read_first(e, ctx, _p(e, "text-100k.txt"))),
        read("binary", "data.bin", expect="error"),
        read("directory", "tree", expect="error"),
        read("missing-path", "no/such/file.txt", expect="error"),
        read("past-the-end", "text-1k.txt", offset=100_000, expect="error"),
    ]
    target = env.ws / "scratch" / "edit.py"

    def edit_file(e: Env, ctx, *, seen: bool = True, changed: bool = False) -> None:
        text = "".join(data.code_line(n) for n in range(1, 400)) + "alpha_marker = 1\n" * 3
        _write(target, text)
        if seen:
            _read_first(e, ctx, str(target))
        if changed:
            _write(target, "# changed\n" + text)

    counter = [0]

    def fresh_name(stem: str, suffix: str = ".txt") -> str:
        counter[0] += 1
        return str(env.ws / "scratch" / f"{stem}-{counter[0]}{suffix}")

    def write(name: str, path: Callable[[], str], content: str, **more) -> ToolCase:
        return ToolCase("write", name, lambda e: [("write", {"path": path(), "content": content})], **more)

    def edit(name: str, *changes: tuple[str, str], file: Path = target, **more) -> ToolCase:
        edits = [{"oldText": old, "newText": new} for old, new in changes]
        return ToolCase("edit", name, lambda e: [("edit", {"path": str(file), "edits": edits})],
                        **{"prepare": edit_file, **more})

    quotes, big = env.ws / "scratch" / "quotes.py", env.ws / "scratch" / "big.txt"
    out += [
        # write
        write("new-file-1k", lambda: fresh_name("w1k"), "x" * 1000),
        write("new-file-1m", lambda: fresh_name("w1m"), data.text_of(1_000_000).decode()),
        write("new-file-10m", lambda: fresh_name("w10m"), data.text_of(10_000_000).decode(),
              samples_min=3, samples_max=3, warm=False),
        write("new-directories", lambda: fresh_name("deep/a/b/c/new"), "nested\n"),
        write("replace-after-read", lambda: str(target), "replaced\n", prepare=edit_file),
        write("replace-unread", lambda: str(target), "replaced\n",
              prepare=lambda e, ctx: edit_file(e, ctx, seen=False)),
        write("changed-since-read", lambda: str(target), "replaced\n",
              prepare=lambda e, ctx: edit_file(e, ctx, changed=True), expect="error", contains="+# changed"),
        # edit
        edit("one-edit", (data.code_line(200), "# edited line\n")),
        edit("edits", *((data.code_line(n), f"# edit {n}\n") for n in range(10, 210, 20))),
        edit("long-match-unread", (data.code_line(300), "# edited\n"),
             prepare=lambda e, ctx: edit_file(e, ctx, seen=False)),
        edit("changed-since-read", ("handler_300(", "h300("),
             prepare=lambda e, ctx: edit_file(e, ctx, changed=True), expect="error", contains="+# changed"),
        edit("smart-quote-fallback", ("say(\u201cjsmark quoted text here\u201d)", "say('done')"), file=quotes,
             prepare=lambda e, ctx: (_write(quotes, 'say("jsmark quoted text here")\n'),
                                     _read_first(e, ctx, str(quotes)))),
        edit("no-match", ("this text is not in the file at all", "x"), expect="error"),
        edit("ambiguous", ("alpha_marker = 1", "y"), expect="error"),
        edit("large-file", (data.code_line(100_000), "# edited\n"), file=big,
             prepare=lambda e, ctx: shutil.copyfile(e.ws / "text-10m.txt", big), samples_max=5),
        # remove
        ToolCase("remove", "delete", lambda e: [("remove", {"path": _p(e, "scratch/doomed.txt")})],
                 prepare=lambda e, ctx: _write(e.ws / "scratch" / "doomed.txt", "gone\n")),
        ToolCase("remove", "directory", lambda e: [("remove", {"path": _p(e, "scratch/doomed-dir")})],
                 prepare=lambda e, ctx: [_write(e.ws / "scratch" / "doomed-dir" / f"f{n}.txt", "x\n")
                                         for n in range(50)]),
        ToolCase("remove", "missing", lambda e: [("remove", {"path": _p(e, "scratch/never-there.txt")})], expect="error"),
    ]
    return out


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
        ToolCase("grok_search", "question", lambda e: [("grok_search", {"question": "jsmark"})],
                 contains="jsmark grok answer"),
        ToolCase("grok_search", "domains-no-x", lambda e: [("grok_search", {
            "question": "jsmark", "allowed_domains": ["example.com"], "x_search": False})],
                 contains='"allowed_domains": ["example.com"]', absent="x_search"),
        ToolCase("grok_search", "excluded-domains", lambda e: [("grok_search", {
            "question": "jsmark", "excluded_domains": ["example.org"]})],
                 contains=('"excluded_domains": ["example.org"]', "x_search")),
        ToolCase("context7", "library", lambda e: [("context7", {"library": "prompt-toolkit"})],
                 contains="jsmark docs line"),
        ToolCase("context7", "topic-tokens", lambda e: [("context7", {"library": "prompt-toolkit",
                                                                         "topic": "keys", "tokens": 20000})],
                 contains="topic: keys"),
        ToolCase("context7", "no-library", lambda e: [("context7", {"library": "nothing-at-all"})]),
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
    out: list[ToolCase] = []
    for name in skills:
        out.append(ToolCase("skill", f"load-{slug(name)}", lambda e, n=name: [("skill", {"name": n})]))
    out.append(ToolCase("skill", "missing", lambda e: [("skill", {"name": "no-such-skill-at-all"})], expect="error"))
    # tool_discovery, on a surface whose lazy tools are every tool but read
    D = "tool_discovery"
    surface = lambda e: e.js.lazy_surface(e)  # noqa: E731
    out += [
        ToolCase("tool-discovery", "index", lambda e: [(D, {})], registry=surface, fresh=True),
        ToolCase("tool-discovery", "query", lambda e: [(D, {"query": "run python in a kernel"})], registry=surface),
        ToolCase("tool-discovery", "kind-native", lambda e: [(D, {"query": "search", "kind": "native"})],
                 registry=surface),
        ToolCase("tool-discovery", "kind-skill", lambda e: [(D, {"kind": "skill"})], registry=surface),
        ToolCase("tool-discovery", "kind-mcp", lambda e: [(D, {"kind": "mcp"})], registry=surface),
        ToolCase("tool-discovery", "source", lambda e: [(D, {"source": "fs"})], registry=surface),
        ToolCase("tool-discovery", "offset", lambda e: [(D, {"offset": 5})], registry=surface),
        ToolCase("tool-discovery", "load", lambda e: [(D, {"load": "native:jev"})], registry=surface),
        ToolCase("tool-discovery", "load-missing", lambda e: [(D, {"load": "native:zz_nothing"})], registry=surface,
                 expect="error"),
        ToolCase("tool-discovery", "bad-kind", lambda e: [(D, {"kind": "zz"})], registry=surface, expect="error"),
        # A turn runs a `call` as the loaded tool's own call; the dispatcher
        # alone has no turn, so only the refusal reaches the handler.
        ToolCase("tool-discovery", "call-self", lambda e: [(D, {"call": D, "arguments": {}})], registry=surface,
                 expect="error"),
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
        # The one the case before left running.
        e.js.call_tool(e.registry.resolve(K), {"action": "interrupt"}, ctx)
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
        ToolCase(TS, "send-until-quiet", lambda e: [(TS, {"action": "send", "session": s(), "text": "echo jsmark\n",
                                                          "until": "quiet:50", "wait_ms": 2000})],
                 prepare=started, samples_min=3, samples_max=5),
        ToolCase(TS, "send-actions-full", lambda e: [(TS, {"action": "send", "session": s(), "view": "full",
                                                           "actions": [{"text": "echo jsmark"}, {"key": "enter"}],
                                                           "wait_ms": 2000})],
                 prepare=started, samples_min=3, samples_max=5),
        ToolCase(TS, "look-diff", lambda e: [(TS, {"action": "look", "session": s(), "view": "diff"})],
                 prepare=started, samples_min=3, samples_max=5),
        ToolCase(TS, "look-scrollback", lambda e: [(TS, {"action": "look", "session": s(), "view": "scrollback",
                                                         "search": "jsmark"})],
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


def swarm_cases(env: Env) -> list[ToolCase]:
    """The bus tools on a bus of four agents in the run's work directory,
    and each of them off a bus."""
    room = env.work / "swarm"
    counter = [0]

    def on_bus(e):
        counter[0] += 1
        return {"seat": e.js.swarm_agent(room / f"agent{counter[0] % 4}")}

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


def board_cases(env: Env) -> list[ToolCase]:
    """A subagent's post and ask, from a seat that reports to another on a
    bus in the run's work directory, and each from a seat that reports to
    no one."""
    room = env.work / "board"

    def seat(e):
        worker = e.js.swarm_agent(room / "t1.1")
        e.js.swarm_agent(room / "main")
        worker.up = "main"
        return {"seat": worker}

    def answered(e, ctx):
        # The answer waits in its inbox already, so the ask returns at once.
        ctx.seat.room.send("main", ctx.seat.name, "jsmark answer")

    return [
        ToolCase("post", "post", lambda e: [("post", {"text": "jsmark milestone"})], context=seat),
        ToolCase("post", "empty-text", lambda e: [("post", {"text": " "})], context=seat, expect="error"),
        ToolCase("post", "no-parent", lambda e: [("post", {"text": "jsmark"})], context=_bus_context, expect="error"),
        ToolCase("ask", "answered", lambda e: [("ask", {"question": "jsmark question?"})], context=seat,
                 prepare=answered),
        ToolCase("ask", "empty-question", lambda e: [("ask", {"question": ""})], context=seat, expect="error"),
        ToolCase("ask", "no-parent", lambda e: [("ask", {"question": "jsmark?"})], context=_bus_context,
                 expect="error"),
    ]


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
            ("read", {"path": _p(e, files[i % 3]), "offset": 1, "limit": 200 + 50 * i})
            for i in range(n)]))
    out.append(ToolCase("batches", f"read-only-{2 * width}", lambda e: [
        ("fs_search", {"pattern": f"handler_{i}\\b", "path": _p(e, "tree")}) for i in range(2 * width)]))
    out.append(ToolCase("batches", "search-and-read", lambda e: [
        ("fs_search", {"pattern": "needle_marker", "path": _p(e, "tree")}),
        ("read", {"path": _p(e, "text-100k.txt")}),
        ("fs_search", {"pattern": "handler_9", "path": _p(e, "text-1m.txt"), "output_mode": "count"}),
        ("read", {"path": _p(e, "book.ipynb")})]))
    out.append(ToolCase("batches", "mixed-read-write", lambda e: [
        ("read", {"path": _p(e, "text-1k.txt")}),
        ("read", {"path": _p(e, "text-100k.txt")}),
        ("write", {"path": (out := fresh_batch(e)), "content": "x\n"}),
        ("read", {"path": out}),
        ("shell", {"command": "echo batch"}),
        ("read", {"path": _p(e, "text-1m.txt"), "limit": 10})]))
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
    out.append(ToolCase("results", "reads-over-turn-cap", lambda e: [
        ("read", {"path": _p(e, "text-30m.txt"), "offset": 1 + 1000 * i}) for i in range(8)],
        contains="offset="))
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
                                context=_bus_context if tool.source in ("swarm", "board") else None))
        typed = next(((k, v) for k, v in props.items() if v.get("type") in ("integer", "number", "boolean", "array", "object")),
                     None)
        if typed is not None:
            name, spec = typed
            bad = {"integer": "not a number", "number": "not a number", "boolean": "maybe", "array": 17, "object": 17}[spec["type"]]
            args = {k: _good_value(props[k]) for k in required}
            args[name] = bad
            out.append(ToolCase("refusals", f"{slug(tool.name)}-wrong-type-{slug(name)}",
                                lambda e, t=tool.name, a=args: [(t, a)], expect="error",
                                context=_bus_context if tool.source in ("swarm", "board") else None))
    out += [
        ToolCase("refusals", "unknown-tool", lambda e: [("zz_no_such_tool", {"x": 1})], expect="error"),
        ToolCase("refusals", "mistyped-tool", lambda e: [("raed", {"path": "x"})], expect="error"),
    ]
    return out


def _good_value(spec: dict) -> Any:
    kind = spec.get("type")
    if spec.get("enum"):
        return spec["enum"][0]
    return {"integer": 1, "number": 1, "boolean": False, "array": [], "object": {}}.get(kind, "jsmark")


def _bus_context(env: Env) -> dict:
    return {"seat": env.js.swarm_agent(env.work / "swarm" / "agent0")}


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
             contains="/gpt-image"),        # in media-agents/ up to 9d9fe389, now in media/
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


BUILDERS = (file_cases, search_cases, shell_cases, web_cases, meta_cases, kernel_cases, toolbox_cases,
            terminal_cases, swarm_cases, board_cases, batch_cases, result_cases, generate_cases)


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
