r"""Inline directive expansion for js system prompts.

Four forms are resolved before trusted prompt text reaches the model:

  {{NAME}}            -> value of environment variable NAME (unset -> "")
  %%NAME%%            -> value of a js built-in variable
  !{subsystem args}   -> inline: run a subsystem, inject its output; braces
                         that balance inside args (``${HOME}``) belong to args
  ```!subsystem       -> block: the fenced body is fed to the subsystem and the
  <body>                 whole fence is replaced by the subsystem's output
  ```

The token right after ``!`` names the SUBSYSTEM, so it is always unambiguous
what an inline is activating. Subsystems are a registry:

  env, file   -- always on; they only READ (env var value / file contents).
  sh, bash,   -- they EXECUTE arbitrary code embedded in the prompt file. They
  python, py,    run when ``allow_code`` is true, which is the DEFAULT
  c, node, js    (``INLINE_CODE``). Opt out with ``--im-a-pussy``
                 (or ``set INLINE_CODE off`` / ``JS_INLINE_CODE=0``);
                 a code directive then expands to nothing. Built-ins in its body
                 are substituted before execution.

Expansion is a SINGLE pass: a directive's output is never re-scanned, so a value
(or a command's stdout) that happens to contain another ``!{...}`` / ``{{...}}``
cannot trigger further expansion. That is the injection guard. A directive that
fails to resolve expands to nothing, with a one-line stderr warning, rather than
aborting the load or reaching the model as raw text.

Given a ``trace`` list, `expand_prompt` appends one `Directive` per directive
it met: where it stands, what it became, and why it became nothing (a missing
file, a non-zero exit and its stderr, code off, an unknown built-in left
literal), with the time it took. `js expand --trace` shows them.

Under `js -C DIR` the tools of the run can write some of the text a prompt
is assembled from: the project's AGENTS.md, an agent directory inside DIR.
`expand_prompt` takes a `Confinement` for it: the spans of the text that
came from such files, and how a directive there is resolved, which is
inside the jail. A code directive runs under the jail's bubblewrap, `!{file}`
reads only what the jail's file tools may, and a variable is looked up in
the environment a jailed command gets. A directive anywhere else is the
operator's own and runs as ever.

A prompt that documents the directive syntax to itself must be able to show a
directive without the loader running it. Two ways:

  * a backslash immediately before ANY form -- ``\!{sh ...}``, ``\{{VAR}}``,
    ``\``` ``!sub`` -- emits the directive verbatim, minus the one escape
    backslash. This is the universal escape and the only one for fenced blocks.
  * an inline ``!{...}`` / ``{{...}}`` inside a markdown backtick code span --
    e.g. ```` `!{sh ...}` ```` -- is left literal, backticks and all. An
    ergonomic shortcut for prose; only a closed span is protected (a lone
    leading backtick still expands).
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from functools import cache
from pathlib import Path

from . import jail, messages as msgs, paths, session_store, settings
from .capped_process import run_capped, truncation_marker

__all__ = ["expand_prompt", "names_variable", "session_variables", "Directive", "Confinement", "Values"]

# What a traced directive did (`Directive.status`).
OK = "ok"              # it produced text
EMPTY = "empty"        # it ran and produced nothing
EXITED = "exited"      # its command exited non-zero; its output was used
FAILED = "failed"      # it could not be resolved and expanded to nothing (`reason`)
OFF = "off"            # it runs code and inline code is off; it expanded to nothing
MISSING = "missing"    # !{file} named a file that cannot be read; it expanded to nothing
UNSET = "unset"        # {{NAME}} or !{env NAME} named an unset variable; it expanded to nothing
UNKNOWN = "unknown"    # %%NAME%% is no built-in and stayed literal
LITERAL = "literal"    # escaped or in a code span: kept as written

# `Directive.kind`.
FENCED, INLINE, ENV, VARIABLE, SPAN = "fenced", "inline", "env", "variable", "span"


@dataclass
class Directive:
    """One directive of a traced expansion."""
    start: int              # where it stands in the text expanded
    end: int
    source: str             # the directive as written
    kind: str               # FENCED, INLINE, ENV, VARIABLE or SPAN
    name: str               # the subsystem, variable or built-in it names
    status: str = OK
    output: str = ""
    # Why it produced nothing or what went wrong: the warning a run prints,
    # or the file and the error for MISSING.
    reason: str = ""
    exit_code: int | None = None
    stderr: str = ""
    seconds: float = 0.0
    out_start: int = 0      # where its output stands in the expanded text
    out_end: int = 0
    # Built-ins in its body that are no built-in and stayed literal.
    unknown: tuple[str, ...] = ()


class PromptExpansionError(ValueError):
    """A directive could not be resolved (unknown subsystem, gated/failed code,
    unreadable file, malformed token).

    ``remainder`` is text the match spans that is not part of the directive; it
    stays in the output when the directive is dropped."""

    def __init__(self, *args, remainder: str = "") -> None:
        super().__init__(*args)
        self.remainder = remainder


_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_VARIABLE = re.compile(r"(?P<vbs>\\)?(?P<vtick>`)?%%(?P<variable>[A-Za-z_][A-Za-z0-9_]*)%%(?(vtick)`)")


@dataclass(frozen=True)
class Confinement:
    """How the directives in part of a prompt are resolved inside the
    `js -C` jail: the part the run's own tools can write."""
    # Where that part stands in the text expanded, as (start, end) offsets.
    spans: Sequence[tuple[int, int]]
    # A command line and its working directory (None is js's own) as the
    # command line that runs it in the jail.
    wrap: Callable[[list[str], str | None], list[str]]
    # The host path of a file the jail's file tools may read; raises
    # `jail.JailError` for any other.
    readable: Callable[[Path], Path]
    # What a variable lookup sees and a command runs with.
    environ: Mapping[str, str]
    # Where a snippet's file is written: a directory the jail shows.
    scratch: Path

    def holds(self, offset: int) -> bool:
        return any(start <= offset < end for start, end in self.spans)


class Values(Mapping[str, str]):
    """Names and what they stand for, over those of ``under``. A value given
    as a function is worked out when it is first read: a prompt names few of
    the variables it could."""

    def __init__(self, values: Mapping[str, str | Callable[[], str]], under: Mapping[str, str] | None = None) -> None:
        self._values = dict(values)
        self._under = {} if under is None else under

    def __getitem__(self, name: str) -> str:
        if name not in self._values:
            return self._under[name]
        value = self._values[name]
        if callable(value):
            value = self._values[name] = value()
        return value

    def __contains__(self, name: object) -> bool:
        return name in self._values or name in self._under

    def __iter__(self) -> Iterator[str]:
        return iter(dict.fromkeys((*self._under, *self._values)))

    def __len__(self) -> int:
        return len({*self._under, *self._values})

    def copy(self) -> dict[str, str]:
        return {**self._under, **{name: self[name] for name in self._values}}


def session_variables(cfg, more: Mapping[str, str] | None = None) -> Values:
    """Built-in values for the session, effective model, directories and project
    in ``cfg``, and ``more`` of them. The run's directory is DIR under ``-C``, else the directory js
    started in. The project is `paths.project_namespace` of it: its name is the
    last component of its root. The agent's directory is the prompt directory
    the run loaded: the one that exists, else the first place it was looked for.
    The jail directory is DIR under ``-C``, empty when no jail is active."""
    def session() -> Path:
        return Path(getattr(cfg, "session_file", os.devnull)).expanduser().absolute()

    def directory() -> Path:
        return Path(getattr(cfg, "project_dir", None) or Path.cwd()).absolute()

    @cache
    def project() -> Path:
        return paths.project_namespace(directory())

    def agent_dir() -> str:
        prompts = getattr(cfg, "prompts_dir", None)
        candidates = tuple(prompts) if isinstance(prompts, (tuple, list)) else ((prompts,) if prompts else ())
        found = next((p for p in candidates if Path(p).is_dir()), candidates[0] if candidates else None)
        return str(Path(found).absolute()) if found is not None else ""

    def jail_dir() -> str:
        active = jail.active()
        return str(active.root) if active is not None else ""

    return Values({
        "JS_HOME": lambda: str(paths.home()),
        "JS_WORK": lambda: str(session_store.work_dir(getattr(cfg, "agent_id", ""), session())),
        "CURRENT_DIR": lambda: str(directory()),
        "CURRENT_AGENT_DIR": agent_dir,
        "JAIL_DIR": jail_dir,
        "CURRENT_PROJECT": lambda: project().name or str(project()),
        "CURRENT_PROJECT_ROOT": lambda: str(project()),
        "CURRENT_SESSION": lambda: session_store.display_name(path) if (path := session()) != Path(os.devnull) else "",
        "CURRENT_SESSION_FULLPATH": lambda: str(session()),
        "CURRENT_SESSION_AGENT": getattr(cfg, "agent_id", ""),
        "CURRENT_SESSION_MODEL": getattr(cfg, "model", ""),
        **(more or {}),
    })

# One combined scanner: fenced block | code span | inline | env shorthand | built-in.
# Explicit ```!fences win over code spans. Each match is replaced
# independently and the replacement is never scanned (single pass / injection-safe).
#
# A leading backslash escapes any form: when present the
# whole match is emitted verbatim minus that backslash (see `_Expansion.resolve`) -- the only
# escape that reaches the fenced block. A code span consumes matching complete
# backtick runs on one line, keeping every directive inside it literal; a fenced
# block spans lines, so the directives in it expand. The built-in scanner
# also recognizes adjacent backticks when substituting inside subsystem bodies.
#
# The fenced form additionally must OPEN A LINE, like a real markdown fence: the
# lookbehind admits only the start of the text or a position straight after a newline
# (an optional escape backslash may sit between). Without it, prose that merely
# mentions the syntax -- AGENTS.md documents `` ```!sub `` mid-sentence -- matched, and
# since the body is .*? under DOTALL it swallowed the following paragraph as a script
# and reported `unknown inline subsystem 'sub'` on every single run.
#
# Inline arguments run to the first `}` that closes no brace opened inside them, so
# `${HOME}`, `${A:-${B}}` and `awk '{print $1}'` stay whole (braces nest two deep).
# Arguments whose braces do not balance end at the first `}`.
_DIRECTIVE = re.compile(
    r"(?:"
    r"(?<![^\n])(?P<find>[ ]{0,3})(?P<bs>\\)?```!(?P<fsub>[A-Za-z0-9_+-]+)[^\n]*\n(?:(?P<fbody>.*?)\n)??[ ]{0,3}```[ \t]*(?=\r?\n|\Z)"
    r"|(?P<literal_span>(?<![\\`])(?:\\\\)*(?P<span_ticks>`+)(?!`)[^\n]*?(?<!`)(?P=span_ticks)(?!`))"
    r"|(?P<ibs>\\)?(?P<itick>`)?!\{(?P<isub>[A-Za-z0-9_+-]+)(?:[ \t]+(?P<iargs>(?:[^{}]|\{(?:[^{}]|\{[^{}]*\})*\})*|[^}]*))?\}(?(itick)`)"
    r"|(?P<ebs>\\)?(?P<etick>`)?\{\{(?P<env>[^{}]*?)\}\}(?(etick)`)"
    r"|" + _VARIABLE.pattern +
    r")",
    re.DOTALL,
)
# Where a match of `_DIRECTIVE` can start, an indented fence by the newline
# before it. `_DIRECTIVE` takes thousands of instructions to refuse one
# character; a pattern whose branches all open with a literal passes over prose.
_START = re.compile(r"`|!\{|\{\{|%%|\\[\\`!{%]|\n[ ]{1,3}\\?```!")
# The last group of a match, which tells the form that matched.
_KINDS = {"literal_span": SPAN, "fsub": FENCED, "fbody": FENCED, "isub": INLINE, "iargs": INLINE,
          "env": ENV, "variable": VARIABLE}


def has_directives(text: str) -> bool:
    """Whether ``text`` may hold a directive; when not, it expands to itself."""
    # One character is found many times faster than two.
    return any(char in text and mark in text for char, mark in (("{", "{{"), ("{", "!{"), ("%", "%%"), ("`", "```!")))


def _directives(text: str) -> Iterator[re.Match]:
    """The matches of `_DIRECTIVE` in ``text``, left to right."""
    at, m = 0, _DIRECTIVE.match(text)    # no newline stands before a fence that opens the text
    while True:
        if m is not None:
            yield m
            at = m.end()
        start = _START.search(text, at)
        if start is None:
            return
        at = start.start() + (start[0][0] == "\n")
        m = _DIRECTIVE.match(text, at)
        if m is None:
            at += 1


def _shown(m: re.Match) -> bool:
    """Whether a match of `_DIRECTIVE` is written to be shown, not run: behind
    a backslash or in a code span."""
    return any(m.group("literal_span", "bs", "ibs", "ebs", "vbs", "itick", "etick", "vtick"))


def names_variable(text: str, name: str, *, prose: bool = False) -> bool:
    """Whether ``text`` takes built-in ``name``: one of its directives that
    expands is it, or, without ``prose``, has it in the code it runs. What
    the code does with it is not looked at."""
    return any(variable["variable"] == name and not any(variable.group("vbs", "vtick"))
               for m in _directives(text) if not _shown(m) and (m["variable"] is not None or not prose)
               for variable in _VARIABLE.finditer(m[0]))


def _directive_of(m: re.Match) -> Directive:
    """A match of `_DIRECTIVE` as the `Directive` it is."""
    kind = _KINDS[m.lastgroup]
    name = "" if kind == SPAN else (m["fsub"] or m["isub"] or m["variable"] or m["env"] or "").strip()
    return Directive(m.start(), m.end(), m[0], kind, name)


def _fence_body(m: re.Match) -> str:
    """The body of a fenced directive without the fence's own indent.

    A body that itself carries a fence opener is a malformed or nested
    directive: running it would hand the shell a script the author never
    wrote (the prefix before the stray ``` runs, then the expansion fails).
    The match then runs past the unterminated directive into the next fence;
    that fence and everything after it is prompt."""
    body = "\n".join(line.removesuffix("\r").removeprefix(m["find"])
                     for line in (m["fbody"] or "").replace("\r\n", "\n").split("\n"))
    if re.search(r"(?m)^[ ]{0,3}```", body):
        fence = re.compile(rf"(?m)^[ ]{{0,{len(m['find']) + 3}}}```")
        foreign = fence.search(m[0], m[0].index("\n") + 1)
        raise PromptExpansionError(msgs.DIRECTIVE_FENCED_DIRECTIVE_BODY_CARRIES_A_LINE_THE.words(),
                                   remainder=m[0][foreign.start():])
    return body


class _Expansion:
    """One pass over a text: what its directives are resolved with. Called
    with each match of `_DIRECTIVE`, it gives the text that replaces it."""

    def __init__(self, *, allow_code: bool, environ: Mapping[str, str], variables: Mapping[str, str],
                 timeout_s: int, max_output_bytes: int, trace: list[Directive] | None,
                 confinement: Confinement | None) -> None:
        self.allow_code = allow_code
        self.own_environ = environ
        self.variables = variables
        self.timeout_s = timeout_s
        self.max_output_bytes = max_output_bytes
        self.trace = trace
        self.confinement = confinement
        # How much longer the text is so far than what it was expanded from.
        self.shift = 0
        # Set for each directive: the environment it reads and its code runs
        # with, and the confinement it is under, None for one that runs as ever.
        self.environ = environ
        self.confined: Confinement | None = None

    def __call__(self, m: re.Match) -> str:
        directive = _directive_of(m)
        if self.confinement is not None:
            self.confined = self.confinement if self.confinement.holds(m.start()) else None
            self.environ = self.own_environ if self.confined is None else self.confined.environ
        started = 0.0 if self.trace is None else time.perf_counter()
        try:
            out = self.resolve(m, directive)
        except PromptExpansionError as exc:
            directive.reason = msgs.words_of(exc.args[0])
            if directive.status == OK:
                directive.status = FAILED
            self.warn(msgs.DIRECTIVE_NOT_EXPANDED, error=exc)
            out = exc.remainder
        if self.trace is not None and (directive.kind != SPAN or any(mark in m[0] for mark in ("!{", "{{", "%%"))):
            directive.seconds = time.perf_counter() - started
            directive.output = out
            directive.out_start = m.start() + self.shift
            directive.out_end = directive.out_start + len(out)
            if directive.status == OK and not out:
                directive.status = EMPTY
            self.trace.append(directive)
        self.shift += len(out) - len(m[0])
        return out

    def warn(self, message: msgs.Message, **fields) -> None:
        """Warn on stderr; a traced expansion has it in its records instead."""
        if self.trace is None:
            msgs.warn(message, **fields)

    def resolve(self, m: re.Match, directive: Directive) -> str:
        if _shown(m):
            directive.status = LITERAL
            if any(m[group] is not None for group in ("bs", "ibs", "ebs", "vbs")):
                # Drop the escape backslash only. A fenced match may carry up to three
                # spaces of markdown indent ahead of it, so slicing [1:] would eat a space.
                return m[0].replace("\\", "", 1)
            return m[0]
        if directive.kind == FENCED:
            # Put the markdown indent back. The fence may sit up to three
            # spaces in because it is nested in a list; dropping the indent
            # pulls the expansion out of that list and changes the structure
            # of the prompt the model reads.
            return m["find"] + self.run(directive, _fence_body(m))
        if directive.kind == INLINE:
            return self.run(directive, (m["iargs"] or "").strip())
        if directive.kind == VARIABLE:
            value = self.variables.get(directive.name)
            if value is None:
                directive.status = UNKNOWN
                return m[0]
            return value
        if not _NAME.fullmatch(directive.name):
            directive.status = LITERAL
            return m[0]  # not a real placeholder -> leave the literal alone
        return self.lookup(directive)

    def lookup(self, directive: Directive, name: str | None = None) -> str:
        """The environment variable ``directive`` names, or ``name``."""
        value = self.environ.get(directive.name if name is None else name)
        if value is None:
            directive.status = UNSET
            return ""
        return value

    def run(self, directive: Directive, body: str) -> str:
        """The output of the subsystem ``directive`` names, given ``body``
        with its built-ins put in."""
        def variable(m: re.Match) -> str:
            if m["vbs"] is not None:
                return m[0][1:]
            if m["vtick"] is not None:
                return m[0]
            value = self.variables.get(m["variable"])
            if value is None:
                directive.unknown = (*directive.unknown, m[0])
                return m[0]
            return value

        body = _VARIABLE.sub(variable, body) if "%%" in body else body
        name = directive.name
        if name.lower() not in _SUBSYSTEMS:
            raise PromptExpansionError(
                msgs.DIRECTIVE_UNKNOWN_SUBSYSTEM.said(name=name, known=", ".join(sorted(_SUBSYSTEMS))))
        is_code, runner = _SUBSYSTEMS[name.lower()]
        if is_code and not self.allow_code:
            directive.status = OFF
            raise PromptExpansionError(msgs.DIRECTIVE_CODE_OFF.said(name=name))
        try:
            return runner(self, directive, body)
        except OSError as exc:
            raise PromptExpansionError(msgs.DIRECTIVE_.words(name=name, __name__=type(exc).__name__, exc=exc)) from exc

    def capture(self, directive: Directive, argv: list[str], label: str, *,
                cwd: str | None = None, strict: bool = False) -> str:
        """The stdout of ``argv``. One that exits non-zero has its stdout used,
        with a warning, unless it printed none or ``strict``."""
        if self.confined is not None:
            argv = self.confined.wrap(argv, cwd)
        try:
            proc = run_capped(argv, None, cwd=cwd, env=self.environ.copy(), timeout=self.timeout_s,
                              cap=self.max_output_bytes)
        except FileNotFoundError:
            raise PromptExpansionError(msgs.DIRECTIVE_NOT_ON_PATH.said(label=label, program=argv[0])) from None
        except subprocess.TimeoutExpired:
            raise PromptExpansionError(msgs.DIRECTIVE_TIMED_OUT.said(label=label, seconds=self.timeout_s)) from None
        stdout = self.decode(proc.stdout, proc.stdout_truncated).rstrip("\n")
        stderr = self.decode(proc.stderr, proc.stderr_truncated).strip()
        directive.exit_code, directive.stderr = proc.returncode, stderr
        if proc.returncode == 0:
            return stdout
        if proc.stdout and not strict:
            directive.status = EXITED
            directive.reason = msgs.DIRECTIVE_EXITED_OUTPUT_USED.words(label=label, code=proc.returncode)
            self.warn(msgs.DIRECTIVE_EXITED_OUTPUT_USED, label=label, code=proc.returncode)
            return stdout
        if stderr:
            raise PromptExpansionError(msgs.DIRECTIVE_EXITED.said(label=label, code=proc.returncode, stderr=stderr))
        raise PromptExpansionError(msgs.DIRECTIVE_EXITED_SILENT.said(label=label, code=proc.returncode))

    def decode(self, data: bytes, truncated: bool) -> str:
        text = data.decode("utf-8", errors="replace")
        return text.rstrip("\n") + f"\n{truncation_marker(self.max_output_bytes)}\n" if truncated else text


def expand_prompt(
    text: str,
    *,
    allow_code: bool = False,
    env: Mapping[str, str] | None = None,
    variables: Mapping[str, str] | None = None,
    timeout_s: int | None = None,
    max_output_bytes: int | None = None,
    trace: list[Directive] | None = None,
    confinement: Confinement | None = None,
) -> str:
    """Expand ``%%VAR%%``, ``{{VAR}}``, inline and fenced subsystem directives.

    A directive that cannot be resolved (unknown subsystem, a code subsystem
    while ``allow_code`` is false, an execution or read failure, a malformed
    token) expands to nothing, one line goes to stderr, and expansion goes on:
    it never aborts the load, never reaches the model as raw directive text
    and never affects the others — every match is resolved independently in a
    single, non-re-scanned pass (the injection guard).

    ``env`` is the environment ({{VAR}} and !{env}) lookups read and code runs
    with, js's own when None.

    ``variables`` supplies the independent js built-ins, including substitutions
    in subsystem bodies. Unknown built-ins stay literal.

    ``timeout_s`` and ``max_output_bytes`` left None take the stock values of
    INLINE_CODE_TIMEOUT and SHELL_OUTPUT_MAX.

    ``trace`` gets a `Directive` for each directive, in text order; its
    warnings are in the records and none is printed.

    ``confinement`` names the spans of ``text`` whose directives are resolved
    inside the `js -C` jail, and how (`Confinement`).
    """
    if not has_directives(text):
        return text
    expansion = _Expansion(
        allow_code=allow_code,
        environ=os.environ if env is None else env,
        variables=variables or {},
        timeout_s=settings.default_value("INLINE_CODE_TIMEOUT") if timeout_s is None else timeout_s,
        max_output_bytes=settings.default_value("SHELL_OUTPUT_MAX") if max_output_bytes is None else max_output_bytes,
        trace=trace,
        confinement=confinement,
    )
    pieces, end = [], 0
    for m in _directives(text):
        pieces += text[end:m.start()], expansion(m)
        end = m.end()
    return "".join((*pieces, text[end:]))


# --------------------------------------------------------------------------- #
# Subsystem registry: each runner takes the expansion, its directive and the
# body, and gives the output.
# --------------------------------------------------------------------------- #

# ---- read-only subsystems (always on) ----

def _sub_env(expansion: _Expansion, directive: Directive, body: str) -> str:
    name = body.strip()
    if not _NAME.fullmatch(name):
        raise PromptExpansionError(msgs.DIRECTIVE_ENV_NEEDS_NAME.said(body=body))
    return expansion.lookup(directive, name)


def _sub_file(expansion: _Expansion, directive: Directive, body: str) -> str:
    path = Path(os.path.expanduser(body.strip()))
    try:
        if expansion.confined is not None:
            path = expansion.confined.readable(path)
        return path.read_text(encoding="utf-8")
    except jail.JailError as exc:
        directive.status, directive.reason = MISSING, str(exc)
        return ""
    except OSError as exc:
        directive.status, directive.reason = MISSING, f"{path}: {exc.strerror or exc}"
        return ""
    except ValueError as exc:
        # A non-UTF-8 file raises UnicodeDecodeError (a ValueError), not
        # OSError. Do not embed nothing silently: surface the unreadable
        # include through the standard directive-failure warn, or a path
        # typo hides as an empty embed.
        raise PromptExpansionError(msgs.DIRECTIVE_UNREADABLE_AS_TEXT.format(path=path, exc=exc)) from None


# ---- code subsystems (gated) ----
#
# A snippet written to a file lives in a temp dir (so it never litters the
# project), but it RUNS in the invocation cwd: a directive that probes the
# environment must see the directory js was launched from, not the throwaway
# one. This matches the bare ``!{sh}``/``!{bash}`` runners.

def _shell(name: str):
    """A runner that hands the body to shell ``name``."""
    def runner(expansion: _Expansion, directive: Directive, body: str) -> str:
        return expansion.capture(directive, [name, "-c", body], f"!{{{name}}}")
    return runner


def _snippet_dir(expansion: _Expansion) -> tempfile.TemporaryDirectory:
    """A directory for a snippet's file: in js's scratch directory, or for a
    confined directive in the one the jail shows (`Confinement.scratch`)."""
    confined = expansion.confined
    return tempfile.TemporaryDirectory(dir=paths.tmp_dir() if confined is None else confined.scratch)


def _interpreted(name: str, interpreter: str, ext: str):
    """A runner that writes the body to a temp <ext> file and runs
    ``interpreter`` on it."""
    def runner(expansion: _Expansion, directive: Directive, body: str) -> str:
        with _snippet_dir(expansion) as d:
            src = Path(d) / f"snippet{ext}"
            src.write_text(body, encoding="utf-8")
            return expansion.capture(directive, [interpreter, str(src)], f"!{{{name}}}")
    return runner


def _sub_c(expansion: _Expansion, directive: Directive, body: str) -> str:
    """Write the body to a temp .c file, compile it there, run what came out."""
    with _snippet_dir(expansion) as d:
        src, exe = Path(d) / "snippet.c", Path(d) / "snippet.out"
        src.write_text(body, encoding="utf-8")
        expansion.capture(directive, [shutil.which("cc") or "cc", str(src), "-o", str(exe)], "!{c} compile",
                          cwd=d, strict=True)
        return expansion.capture(directive, [str(exe)], "!{c}")


# (is_code, runner). Add a language by adding one line here.
_SUBSYSTEMS: dict = {
    "env": (False, _sub_env),
    "file": (False, _sub_file),
    "sh": (True, _shell("sh")),
    "bash": (True, _shell("bash")),
    "python": (True, _interpreted("python", sys.executable, ".py")),
    "py": (True, _interpreted("py", sys.executable, ".py")),
    "node": (True, _interpreted("node", "node", ".js")),
    "js": (True, _interpreted("js", "node", ".js")),
    "c": (True, _sub_c),
}
