r"""Inline directives in js's prompts (docs/inline-directives.md).

  {{NAME}}                    environment variable NAME
  %%NAME%%                    a js built-in (`session_variables`)
  !{subsystem args}           a subsystem's output; braces that balance inside args are part of them
  ```!subsystem <body> ```    the same with a fenced body
  \ before any of them, or a markdown code span around an inline one, shows it instead

Single pass: expanded output is not rescanned, which is what stops injection.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
import time
from collections import ChainMap
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from functools import cache
from pathlib import Path

from . import jail, messages as msgs, paths, session_store, settings
from .capped_process import run_capped, truncation_marker


@dataclass
class Directive:
    start: int
    end: int
    source: str
    kind: str               # fenced, inline, env, variable or span
    name: str
    # ok, empty, exited (non-zero, its output was used), failed, off (inline code is),
    # missing (a file), unset (an environment variable), unknown (a built-in) or literal
    status: str = "ok"
    output: str = ""
    reason: str = ""
    exit_code: int | None = None
    stderr: str = ""
    seconds: float = 0.0
    out_start: int = 0
    out_end: int = 0
    unknown: tuple[str, ...] = ()


class _Failed(Exception):
    """Why a directive expands to nothing, or to ``rest``: the part of its match that is prompt."""

    def __init__(self, reason: str, rest: str = "") -> None:
        super().__init__(reason)
        self.rest = rest


@dataclass
class Confinement:
    """How the directives in ``spans`` of a prompt are resolved: under `js -C`,
    inside the jail for the parts its tools can write."""
    spans: Sequence[tuple[int, int]]
    environ: Mapping[str, str]
    wrap: Callable[[list[str]], list[str]] = lambda argv: argv
    readable: Callable[[Path], Path] = lambda path: path    # may raise jail.JailError
    scratch: Path | None = None


class Values(ChainMap):
    """Names and what they stand for. A value that is a function is called
    when it is first read: a prompt names few of the variables it could."""

    def __getitem__(self, name: str) -> str:
        value = super().__getitem__(name)
        if callable(value):
            value = self[name] = value()
        return value


def session_variables(cfg, more: Mapping[str, str] | None = None) -> Values:
    @cache
    def project() -> Path:
        return paths.project_namespace(Path(cfg.project_dir))

    def agent_dir() -> str:
        found = cfg.prompts_dir if isinstance(cfg.prompts_dir, tuple) else (cfg.prompts_dir,)
        return str(next((path for path in found if path.is_dir()), found[0]).absolute())

    return Values({
        "JS_HOME": lambda: str(paths.home()),
        "JS_WORK": lambda: str(session_store.work_dir(cfg.agent_id, cfg.session_file)),
        "CURRENT_DIR": lambda: str(cfg.project_dir),
        "CURRENT_AGENT_DIR": agent_dir,
        "JAIL_DIR": lambda: str(active.root) if (active := jail.active()) else "",
        "CURRENT_PROJECT": lambda: project().name or str(project()),
        "CURRENT_PROJECT_ROOT": lambda: str(project()),
        "CURRENT_SESSION": lambda: "" if cfg.session_file == Path(os.devnull) else session_store.display_name(cfg.session_file),
        "CURRENT_SESSION_FULLPATH": lambda: str(cfg.session_file),
        "CURRENT_SESSION_AGENT": lambda: cfg.agent_id,
        "CURRENT_SESSION_MODEL": lambda: cfg.model,
        **(more or {}),
    })


_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_VARIABLE = re.compile(rf"(?P<escape>\\)?(?P<tick>`)?%%(?P<variable>{_NAME.pattern})%%(?(tick)`)")
# Alternatives are tried in order, so an explicit fence wins over a code span.
# A fence opens a line: prose that mentions ```!sub would swallow the paragraphs
# after it. Inline args run to the first } that closes no brace opened inside them
# (two deep), or to the first } when they do not balance.
_DIRECTIVE = re.compile(
    r"(?<![^\n])(?P<indent>[ ]{0,3})(?P<fence_escape>\\)?```!(?P<fenced>[A-Za-z0-9_+-]+)[^\n]*\n"
    r"(?:(?P<body>.*?)\n)??[ ]{0,3}```[ \t]*(?=\r?\n|\Z)"
    r"|(?P<span>(?<![\\`])(?:\\\\)*(?P<ticks>`+)(?!`)[^\n]*?(?<!`)(?P=ticks)(?!`))"
    r"|(?P<escape>\\)?(?P<tick>`)?(?:"
    r"!\{(?P<inline>[A-Za-z0-9_+-]+)(?:[ \t]+(?P<args>(?:[^{}]|\{(?:[^{}]|\{[^{}]*\})*\})*|[^}]*))?\}"
    rf"|\{{\{{(?P<env>[^{{}}]*?)\}}\}}|%%(?P<variable>{_NAME.pattern})%%)(?(tick)`)",
    re.DOTALL,
)
# Where _DIRECTIVE can match, an indented fence by the newline before it. Searching
# prose with this is about 100 times faster.
_START = re.compile(r"`|!\{|\{\{|%%|\\[\\`!{%]|\n[ ]{1,3}\\?```!")
_INTERPRETERS = {"python": (sys.executable, "py"), "py": (sys.executable, "py"), "node": ("node", "js"), "js": ("node", "js")}
_SUBSYSTEMS = ("env", "file", "sh", "bash", "c", *_INTERPRETERS)


def has_directives(text: str) -> bool:
    # Looks redundant, but ruling out one character is over 100 times faster than a pair.
    return any(char in text and mark in text for char, mark in (("{", "{{"), ("{", "!{"), ("%", "%%"), ("`", "```!")))


def _directives(text: str) -> Iterator[re.Match]:
    at, start = -1, True    # no newline stands before a fence that opens the text
    while start:
        if m := _DIRECTIVE.match(text, at):
            yield m
        start = _START.search(text, m.end() if m else at + 1)
        at = start and start.start() + (start[0][0] == "\n")


def _shown(m: re.Match) -> bool:
    return any(m.group("span", "fence_escape", "escape", "tick"))


def names_variable(text: str, name: str, *, prose: bool = False) -> bool:
    """Whether a directive of ``text`` that expands takes built-in ``name``.
    Without ``prose``, a name in a directive's code also counts; its use there is not checked."""
    return any(variable["variable"] == name and not any(variable.group("escape", "tick"))
               for m in _directives(text) if not _shown(m) and (m["variable"] or not prose)
               for variable in _VARIABLE.finditer(m[0]))


class _Expansion:
    def __init__(self, *, allow_code: bool = False, env: Mapping[str, str] | None = None,
                 variables: Mapping[str, str] | None = None, timeout_s: int | None = None,
                 max_output_bytes: int | None = None, trace: list[Directive] | None = None,
                 confinement: Confinement | None = None) -> None:
        self.allow_code = allow_code
        self.variables = variables or {}
        self.timeout_s = settings.default_value("INLINE_CODE_TIMEOUT") if timeout_s is None else timeout_s
        self.max_output_bytes = settings.default_value("SHELL_OUTPUT_MAX") if max_output_bytes is None else max_output_bytes
        self.trace = trace
        self.confinement = confinement
        self.own = Confinement((), os.environ if env is None else env)

    def expand(self, m: re.Match, directive: Directive) -> str:
        confined = self.confinement
        self.place = confined if confined and any(a <= m.start() < b for a, b in confined.spans) else self.own
        try:
            return self.resolve(m, directive)
        except _Failed as exc:
            directive.reason = msgs.words_of(exc.args[0])
            if directive.status == "ok":
                directive.status = "failed"
            self.warn(msgs.DIRECTIVE_NOT_EXPANDED, error=exc)
            return exc.rest

    def warn(self, message: msgs.Message, **fields) -> None:
        if self.trace is None:
            msgs.warn(message, **fields)

    def resolve(self, m: re.Match, directive: Directive) -> str:
        name = directive.name
        if _shown(m) or directive.kind == "env" and not _NAME.fullmatch(name):
            directive.status = "literal"
            return m[0].replace("\\", "", 1) if m["fence_escape"] or m["escape"] else m[0]
        if directive.kind == "env":
            return self.lookup(directive, name)
        if directive.kind == "variable":
            if name not in self.variables:
                directive.status = "unknown"
            return self.variables.get(name, m[0])
        if directive.kind == "inline":
            return self.run(directive, (m["args"] or "").strip())
        indent, body = m["indent"], m["body"] or ""
        if fence := re.search(rf"(?m)^[ ]{{0,{len(indent) + 3}}}```", body):
            # The match ran past an unterminated directive into the next fence,
            # which is prompt: running the body would run half a script.
            raise _Failed(msgs.DIRECTIVE_FENCED_DIRECTIVE_BODY_CARRIES_A_LINE_THE.words(),
                          m[0][m.start("body") - m.start() + fence.start():])
        return indent + self.run(directive, "\n".join(
            line.removesuffix("\r").removeprefix(indent) for line in body.split("\n")))

    def lookup(self, directive: Directive, name: str) -> str:
        if name not in self.place.environ:
            directive.status = "unset"
        return self.place.environ.get(name, "")

    def run(self, directive: Directive, body: str) -> str:
        def variable(m: re.Match) -> str:
            if m["escape"] or m["tick"]:
                return m[0].removeprefix("\\")
            if m["variable"] not in self.variables:
                directive.unknown += (m[0],)
            return self.variables.get(m["variable"], m[0])

        body, name = _VARIABLE.sub(variable, body), directive.name.lower()
        label = f"!{{{name}}}"
        if name not in _SUBSYSTEMS:
            raise _Failed(msgs.DIRECTIVE_UNKNOWN_SUBSYSTEM.said(name=directive.name, known=", ".join(sorted(_SUBSYSTEMS))))
        if name == "env":
            if not _NAME.fullmatch(body.strip()):
                raise _Failed(msgs.DIRECTIVE_ENV_NEEDS_NAME.said(body=body))
            return self.lookup(directive, body.strip())
        if name == "file":
            return self.read(directive, Path(os.path.expanduser(body.strip())))
        if not self.allow_code:
            directive.status = "off"
            raise _Failed(msgs.DIRECTIVE_CODE_OFF.said(name=directive.name))
        try:
            if name in ("sh", "bash"):
                return self.capture(directive, [name, "-c", body], label)
            # The snippet runs where js was started; only its file lies in the scratch directory.
            with tempfile.TemporaryDirectory(dir=self.place.scratch or paths.tmp_dir()) as d:
                program, ext = _INTERPRETERS.get(name, ("cc", "c"))
                source = Path(d, f"snippet.{ext}")
                jail.named(source).write_text(body, encoding="utf-8")
                if name != "c":
                    return self.capture(directive, [program, str(source)], label)
                self.capture(directive, [program, str(source), "-o", f"{d}/snippet.out"], f"{label} compile", strict=True)
                return self.capture(directive, [f"{d}/snippet.out"], label)
        except (OSError, ValueError) as exc:
            raise _Failed(msgs.DIRECTIVE_.words(name=directive.name, __name__=type(exc).__name__, exc=exc)) from exc

    def read(self, directive: Directive, path: Path) -> str:
        try:
            path = self.place.readable(path)
            return jail.named(path).read_text(encoding="utf-8")
        except ValueError as exc:
            raise _Failed(msgs.DIRECTIVE_UNREADABLE_AS_TEXT.format(path=path, exc=exc)) from None
        except (jail.JailError, OSError) as exc:
            directive.status = "missing"
            directive.reason = f"{path}: {exc.strerror or exc}" if isinstance(exc, OSError) else str(exc)
            return ""

    def capture(self, directive: Directive, argv: list[str], label: str, *, strict: bool = False) -> str:
        """The stdout of ``argv``, unless ``strict`` also when it exits non-zero and printed some."""
        argv = self.place.wrap(argv)
        try:
            proc = run_capped(argv, None, cwd=None, env=dict(self.place.environ), timeout=self.timeout_s,
                              cap=self.max_output_bytes)
        except FileNotFoundError:
            raise _Failed(msgs.DIRECTIVE_NOT_ON_PATH.said(label=label, program=argv[0])) from None
        except subprocess.TimeoutExpired:
            raise _Failed(msgs.DIRECTIVE_TIMED_OUT.said(label=label, seconds=self.timeout_s)) from None

        def text(data: bytes, cut: bool) -> str:
            kept = data.decode("utf-8", errors="replace").rstrip("\n")
            return f"{kept}\n{truncation_marker(self.max_output_bytes)}" if cut else kept

        code, stderr = proc.returncode, text(proc.stderr, proc.stderr_truncated).strip()
        directive.exit_code, directive.stderr = code, stderr
        if code and (strict or not proc.stdout):
            raise _Failed(msgs.DIRECTIVE_EXITED.said(label=label, code=code, stderr=stderr) if stderr
                          else msgs.DIRECTIVE_EXITED_SILENT.said(label=label, code=code))
        if code:
            directive.status = "exited"
            directive.reason = msgs.DIRECTIVE_EXITED_OUTPUT_USED.words(label=label, code=code)
            self.warn(msgs.DIRECTIVE_EXITED_OUTPUT_USED, label=label, code=code)
        return text(proc.stdout, proc.stdout_truncated)


def expand_prompt(text: str, **options) -> str:
    """``text`` with its directives resolved; ``options`` are the fields of
    `_Expansion`. One that fails becomes empty with a warning on stderr; a missing
    file or an unset variable gives none. A ``trace`` list gets each `Directive`
    in place of the warnings."""
    expansion, out, end = _Expansion(**options), "", 0
    for m in _directives(text):
        out += text[end:m.start()]
        kind = {"body": "fenced", "args": "inline"}.get(m.lastgroup, m.lastgroup)
        directive = Directive(m.start(), m.end(), m[0], kind, "" if kind == "span" else m[kind].strip(),
                              out_start=len(out))
        started = time.perf_counter()
        directive.output = expansion.expand(m, directive)
        directive.seconds = time.perf_counter() - started
        if directive.status == "ok" and not directive.output:
            directive.status = "empty"
        out += directive.output
        directive.out_end, end = len(out), m.end()
        if expansion.trace is not None and (kind != "span" or any(mark in m[0] for mark in ("!{", "{{", "%%"))):
            expansion.trace.append(directive)
    return out + text[end:]
