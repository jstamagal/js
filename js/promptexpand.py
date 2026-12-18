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
aborting the load or reaching the model as raw text — call with
``on_error="raise"`` for the strict behavior.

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
from collections.abc import Callable, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path

from . import jail, messages as msgs, paths, session_store, settings
from .capped_process import CappedProcessResult, run_capped, truncation_marker

__all__ = ["expand_prompt", "session_variables", "PromptExpansionError", "Directive", "Confinement"]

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


_RECORD: ContextVar[Directive | None] = ContextVar("js_expansion_record", default=None)


def _note(**fields) -> None:
    """Set ``fields`` on the directive being traced, when one is."""
    record = _RECORD.get()
    if record is not None:
        for name, value in fields.items():
            setattr(record, name, value)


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


_WARNING: ContextVar = ContextVar("js_expansion_warning", default=None)
_CODE_ENV: ContextVar[dict | None] = ContextVar("js_expansion_code_env", default=None)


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


# The confinement of the directive being resolved; None for one that runs as ever.
_CONFINED: ContextVar[Confinement | None] = ContextVar("js_expansion_confined", default=None)


def session_variables(cfg) -> dict[str, str]:
    """Built-in values for the session, effective model, directories and project
    in ``cfg``. The run's directory is DIR under ``-C``, else the directory js
    started in. The project is `paths.project_namespace` of it: its name is the
    last component of its root. The agent's directory is the prompt directory
    the run loaded: the one that exists, else the first place it was looked for.
    The jail directory is DIR under ``-C``, empty when no jail is active."""
    path = Path(getattr(cfg, "session_file", os.devnull)).expanduser().absolute()
    directory = Path(getattr(cfg, "project_dir", None) or Path.cwd()).absolute()
    project = paths.project_namespace(directory)
    prompts = getattr(cfg, "prompts_dir", None)
    candidates = tuple(prompts) if isinstance(prompts, (tuple, list)) else ((prompts,) if prompts else ())
    agent_dir = next((p for p in candidates if Path(p).is_dir()), candidates[0] if candidates else None)
    active = jail.active()
    return {
        "JS_HOME": str(paths.home()),
        "JS_WORK": str(session_store.work_dir(getattr(cfg, "agent_id", ""), path)),
        "CURRENT_DIR": str(directory),
        "CURRENT_AGENT_DIR": str(Path(agent_dir).absolute()) if agent_dir is not None else "",
        "JAIL_DIR": str(active.root) if active is not None else "",
        "CURRENT_PROJECT": project.name or str(project),
        "CURRENT_PROJECT_ROOT": str(project),
        "CURRENT_SESSION": session_store.display_name(path) if path != Path(os.devnull) else "",
        "CURRENT_SESSION_FULLPATH": str(path),
        "CURRENT_SESSION_AGENT": getattr(cfg, "agent_id", ""),
        "CURRENT_SESSION_MODEL": getattr(cfg, "model", ""),
    }

# One combined scanner: fenced block | code span | inline | env shorthand | built-in.
# Explicit ```!fences win over code spans. re.sub replaces each match
# independently and never re-scans the replacement (single pass / injection-safe).
#
# A leading backslash escapes any form: when present the
# whole match is emitted verbatim minus that backslash (see _resolve) -- the only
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

# A literal printf template identifies the exact stdout range of its argument.
# Arbitrary shell code can read a built-in without putting it on stdout.
_SHELL_ECHO = re.compile(r"""echo[ \t]+(?P<quote>['"])%%(?P<name>[A-Z][A-Z0-9_]*)%%(?P=quote)""")
_SHELL_PRINTF = re.compile(
    r"""printf[ \t]+(?P<format_quote>['"])(?P<format>(?:(?!(?P=format_quote))[^\n])*)(?P=format_quote)"""
    r"""[ \t]+(?P<arg_quote>['"])%%(?P<name>[A-Z][A-Z0-9_]*)%%(?P=arg_quote)"""
)
_PRINTF_LITERAL = r"(?:[^\\%]|%%|\\[nrt\\])*"
_PRINTF_FORMAT = re.compile(rf"({_PRINTF_LITERAL})%s({_PRINTF_LITERAL})")
_PRINTF_ESCAPES = {r"\n": "\n", r"\r": "\r", r"\t": "\t", r"\\": "\\", "%%": "%"}
_PRINTF_ESCAPE = re.compile(r"\\[nrt\\]|%%")


def _shell_forwarded_span(body: str, stdout: str, variables: Mapping[str, str]) -> tuple[str, int, int] | None:
    body = body.strip()
    echo = _SHELL_ECHO.fullmatch(body)
    if echo is not None:
        value = variables.get(echo["name"], "")
        if stdout and stdout == value.rstrip("\n"):
            return echo["name"], 0, len(stdout)
        return None
    command = _SHELL_PRINTF.fullmatch(body)
    if command is None or command["name"] not in variables:
        return None
    if command["format_quote"] == '"' and ("$" in command["format"] or "`" in command["format"]):
        return None
    fmt = _PRINTF_FORMAT.fullmatch(command["format"])
    if fmt is None:
        return None
    before, after = (_PRINTF_ESCAPE.sub(lambda m: _PRINTF_ESCAPES[m[0]], part) for part in fmt.groups())
    value = variables[command["name"]]
    if value and stdout == (before + value + after).rstrip("\n"):
        start = len(before)
        end = min(start + len(value), len(stdout))
        if end > start:
            return command["name"], start, end
    return None


def expand_prompt(
    text: str,
    *,
    allow_code: bool = False,
    env: dict | None = None,
    code_env: dict | None = None,
    variables: Mapping[str, str] | None = None,
    variable_spans: dict[str, list[tuple[int, int]]] | None = None,
    timeout_s: int | None = None,
    max_output_bytes: int | None = None,
    on_error: str = "drop",
    subsystems: Mapping | None = None,
    warn=None,
    trace: list[Directive] | None = None,
    confinement: Confinement | None = None,
) -> str:
    """Expand ``%%VAR%%``, ``{{VAR}}``, inline and fenced subsystem directives.

    ``on_error`` governs what happens when a single directive cannot be resolved
    (unknown subsystem, a code subsystem while ``allow_code`` is false, an
    execution/read failure, a malformed token):

      ``"drop"`` (default) -- that directive expands to nothing, one line goes
      to stderr, and expansion goes on. A broken directive never aborts the
      load and never reaches the model as raw directive text.
      ``"raise"`` -- raise :class:`PromptExpansionError` at the first failure
      (the strict behavior; used by tests).

    Either way, one bad directive never affects the others — every match is
    resolved independently in a single, non-re-scanned pass (the injection guard).

    ``env`` substitutes only for the read-only lookups ({{VAR}} and !{env});
    code subsystems (sh/bash/python/node/c) execute against the real process
    environment unless ``code_env`` supplies an explicit child environment.

    ``variables`` supplies the independent js built-ins, including substitutions
    in subsystem bodies. Unknown built-ins stay literal.
    ``variable_spans`` collects direct built-in replacements and arguments
    forwarded by a literal shell echo or printf template.

    ``timeout_s`` and ``max_output_bytes`` left None take the js/jsrc values of
    INLINE_CODE_TIMEOUT and SHELL_OUTPUT_MAX.

    ``trace`` gets a `Directive` for each directive, in text order; its
    warnings are in the records and none is printed.

    ``confinement`` names the spans of ``text`` whose directives are resolved
    inside the `js -C` jail, and how (`Confinement`).
    """
    if "{{" not in text and "!{" not in text and "```!" not in text and "%%" not in text:
        return text
    if timeout_s is None:
        timeout_s = settings.default_value("INLINE_CODE_TIMEOUT")
    if max_output_bytes is None:
        max_output_bytes = settings.default_value("SHELL_OUTPUT_MAX")

    environ = os.environ if env is None else env
    builtins = variables or {}
    warning = (lambda *_args, **_fields: None) if trace is not None and warn is None else (
        msgs.warn if warn is None else warn)
    forwarded_span: tuple[str, int, int] | None = None
    def dispatch(*args):
        if subsystems is None:
            return _run_subsystem(*args)
        return _run_subsystem(*args, subsystems=subsystems)

    def _variable(m: re.Match) -> str:
        if m.group("vbs") is not None:
            return m.group(0)[1:]
        if m.group("vtick") is not None:
            return m.group(0)
        return builtins.get(m.group("variable"), m.group(0))

    def _body_variable(m: re.Match) -> str:
        if m.group("vbs") is None and m.group("vtick") is None and m.group("variable") not in builtins:
            record = _RECORD.get()
            if record is not None:
                record.unknown = (*record.unknown, m.group(0))
        return _variable(m)

    def lookups() -> Mapping:
        """The environment the directive being resolved reads."""
        confined = _CONFINED.get()
        return environ if confined is None else confined.environ

    def _expand_body(name: str, body: str) -> str:
        nonlocal forwarded_span
        result = dispatch(name, _VARIABLE.sub(_body_variable, body), allow_code, lookups(), timeout_s,
                          max_output_bytes)
        if variable_spans is not None and name.lower() in {"sh", "bash"}:
            forwarded_span = _shell_forwarded_span(body, result, builtins)
        return result

    def _resolve(m: re.Match) -> str:
        if m.group("literal_span") is not None:
            _note(status=LITERAL)
            return m.group(0)
        # \-escaped directive: emit it verbatim, minus the one escape backslash.
        # Each branch carries its own escape group because the fenced branch has to
        # sit behind a line-start lookbehind that a shared leading group would break.
        if (m.group("bs") or m.group("ibs") or m.group("ebs")) is not None:
            _note(status=LITERAL)
            # Drop the escape backslash only. A fenced match may carry up to three
            # spaces of markdown indent ahead of it, so slicing [1:] would eat a space.
            return m.group(0).replace("\\", "", 1)
        try:
            if m.group("fsub") is not None:
                # A body that itself carries a fence opener is a malformed or
                # nested directive: running it would hand the shell a script
                # the author never wrote (the prefix before the stray ``` runs,
                # then the expansion fails). Leave the directive literal.
                fbody = "\n".join(
                    line.removesuffix("\r").removeprefix(m.group("find"))
                    for line in (m.group("fbody") or "").replace("\r\n", "\n").split("\n")
                )
                if re.search(r"(?m)^[ ]{0,3}```", fbody):
                    # The match runs past the unterminated directive into the
                    # next fence; that fence and everything after it is prompt.
                    whole = m.group(0)
                    fence = re.compile(rf"(?m)^[ ]{{0,{len(m.group('find')) + 3}}}```")
                    foreign = fence.search(whole, whole.index("\n") + 1)
                    raise PromptExpansionError(
                        msgs.DIRECTIVE_FENCED_DIRECTIVE_BODY_CARRIES_A_LINE_THE.words(),
                        remainder=whole[foreign.start():],
                    )
                # Put the markdown indent back. The fence may sit up to three
                # spaces in because it is nested in a list; dropping the indent
                # pulls the expansion out of that list and changes the structure
                # of the prompt the model reads.
                return m.group("find") + _expand_body(m.group("fsub"), fbody)
            # A directive wrapped in a backtick code span is documentation, not a
            # request to run -- hand it back verbatim (backticks included).
            if m.group("itick") is not None or m.group("etick") is not None:
                _note(status=LITERAL)
                return m.group(0)
            if m.group("isub") is not None:
                return _expand_body(m.group("isub"), (m.group("iargs") or "").strip())
            if m.group("variable") is not None:
                if m.group("vbs") is None and m.group("vtick") is None and m.group("variable") not in builtins:
                    _note(status=UNKNOWN)
                return _variable(m)
            # {{...}} env shorthand
            name = m.group("env").strip()
            if not _NAME.fullmatch(name):
                _note(status=LITERAL)
                return m.group(0)  # not a real placeholder -> leave the literal alone
            if name not in lookups():
                _note(status=UNSET)
            return lookups().get(name, "")
        except PromptExpansionError as exc:
            if on_error == "raise":
                raise
            record = _RECORD.get()
            if record is not None:
                record.reason = msgs.words_of(exc.args[0]) if exc.args else str(exc)
                if record.status == OK:
                    record.status = FAILED
            warning(msgs.DIRECTIVE_NOT_EXPANDED, error=exc)
            return exc.remainder

    shift = 0

    def _resolve_with_metadata(m: re.Match) -> str:
        nonlocal shift, forwarded_span
        forwarded_span = None
        record = _record_of(m) if trace is not None else None
        if record is None:
            out = _resolve(m)
        else:
            record_token = _RECORD.set(record)
            started = time.perf_counter()
            try:
                out = _resolve(m)
            finally:
                record.seconds = time.perf_counter() - started
                _RECORD.reset(record_token)
            record.output = out
            record.out_start = m.start() + shift
            record.out_end = record.out_start + len(out)
            if record.status == OK and not out:
                record.status = EMPTY
            trace.append(record)
        if variable_spans is not None:
            start = m.start() + shift
            name = m.group("variable")
            if name in builtins and m.group("vbs") is None and m.group("vtick") is None:
                variable_spans.setdefault(name, []).append((start, start + len(out)))
            elif forwarded_span is not None:
                name, left, right = forwarded_span
                start += len(m.group("find") or "")
                variable_spans.setdefault(name, []).append((start + left, start + right))
        shift += len(out) - (m.end() - m.start())
        return out

    token = _WARNING.set(warning)
    code_token = _CODE_ENV.set(code_env)
    try:
        resolve = _resolve if trace is None and variable_spans is None else _resolve_with_metadata
        if confinement is None:
            return _DIRECTIVE.sub(resolve, text)

        def resolve_where_it_stands(m: re.Match) -> str:
            confined = _CONFINED.set(confinement if confinement.holds(m.start()) else None)
            try:
                return resolve(m)
            finally:
                _CONFINED.reset(confined)

        return _DIRECTIVE.sub(resolve_where_it_stands, text)
    finally:
        _CODE_ENV.reset(code_token)
        _WARNING.reset(token)


def _record_of(m: re.Match) -> Directive | None:
    """The `Directive` a match of `_DIRECTIVE` is traced as; None for a code
    span that holds no directive."""
    source = m.group(0)
    if m.group("literal_span") is not None:
        if "!{" not in source and "{{" not in source and "%%" not in source:
            return None
        return Directive(m.start(), m.end(), source, SPAN, "")
    if m.group("fsub") is not None:
        return Directive(m.start(), m.end(), source, FENCED, m.group("fsub"))
    if m.group("isub") is not None:
        return Directive(m.start(), m.end(), source, INLINE, m.group("isub"))
    if m.group("variable") is not None:
        return Directive(m.start(), m.end(), source, VARIABLE, m.group("variable"))
    return Directive(m.start(), m.end(), source, ENV, m.group("env").strip())


# --------------------------------------------------------------------------- #
# Subsystem registry
# --------------------------------------------------------------------------- #

def _run_subsystem(
    name: str,
    body: str,
    allow_code: bool,
    environ: dict,
    timeout_s: int,
    max_output_bytes: int,
    *,
    subsystems: Mapping | None = None,
) -> str:
    subsystems = _SUBSYSTEMS if subsystems is None else subsystems
    key = name.lower()
    spec = subsystems.get(key)
    if spec is None:
        raise PromptExpansionError(
            msgs.DIRECTIVE_UNKNOWN_SUBSYSTEM.said(name=name, known=", ".join(sorted(subsystems)))
        )
    is_code, runner = spec
    if is_code and not allow_code:
        _note(status=OFF)
        raise PromptExpansionError(msgs.DIRECTIVE_CODE_OFF.said(name=name))
    try:
        if is_code:
            # Built-in runners use this expansion's child environment.
            return runner(body, timeout_s=timeout_s, max_output_bytes=max_output_bytes)
        return runner(body, environ=environ, timeout_s=timeout_s)
    except OSError as exc:
        raise PromptExpansionError(msgs.DIRECTIVE_.words(name=name, __name__=type(exc).__name__, exc=exc)) from exc


# ---- read-only subsystems (always on) ----

def _sub_env(body: str, *, environ: dict, timeout_s: int) -> str:
    name = body.strip()
    if not _NAME.fullmatch(name):
        raise PromptExpansionError(msgs.DIRECTIVE_ENV_NEEDS_NAME.said(body=body))
    if name not in environ:
        _note(status=UNSET)
    return environ.get(name, "")


def _sub_file(body: str, *, environ: dict, timeout_s: int, on_missing=None) -> str:
    path = Path(os.path.expanduser(body.strip()))
    confined = _CONFINED.get()
    try:
        if confined is not None:
            path = confined.readable(path)
        return path.read_text(encoding="utf-8")
    except jail.JailError as exc:
        _note(status=MISSING, reason=str(exc))
        return ""
    except OSError as exc:
        _note(status=MISSING, reason=f"{path}: {exc.strerror or exc}")
        return "" if on_missing is None else on_missing(path, exc)
    except ValueError as exc:
        # A non-UTF-8 file raises UnicodeDecodeError (a ValueError), not
        # OSError. Do not embed nothing silently: surface the unreadable
        # include through the standard directive-failure warn, or a path
        # typo hides as an empty embed.
        raise PromptExpansionError(msgs.DIRECTIVE_UNREADABLE_AS_TEXT.format(path=path, exc=exc)) from None


# ---- code subsystems (gated) ----

def _decode_capped(data: bytes, *, truncated: bool, max_output_bytes: int) -> str:
    text = data.decode("utf-8", errors="replace")
    if truncated:
        text = text.rstrip("\n") + f"\n{truncation_marker(max_output_bytes)}\n"
    return text


def run_capture(
    argv, *, cwd=None, timeout_s: int, label: str, max_output_bytes: int, strict: bool = False
) -> str:
    confined = _CONFINED.get()
    env = _CODE_ENV.get()
    if confined is not None:
        env = dict(confined.environ)
        argv = confined.wrap(list(argv), cwd)
    try:
        proc = run_capped(
            argv,
            cwd=cwd,
            env=env,
            timeout=timeout_s,
            cap=max_output_bytes,
        )
    except FileNotFoundError:
        raise PromptExpansionError(msgs.DIRECTIVE_NOT_ON_PATH.said(label=label, program=argv[0])) from None
    except subprocess.TimeoutExpired:
        raise PromptExpansionError(msgs.DIRECTIVE_TIMED_OUT.said(label=label, seconds=timeout_s)) from None
    if not isinstance(proc, CappedProcessResult):
        proc = CappedProcessResult(proc[0], proc[1], proc[2])
    stdout = _decode_capped(
        proc.stdout,
        truncated=proc.stdout_truncated,
        max_output_bytes=max_output_bytes,
    )
    stderr = _decode_capped(
        proc.stderr,
        truncated=proc.stderr_truncated,
        max_output_bytes=max_output_bytes,
    )
    _note(exit_code=proc.returncode, stderr=stderr.strip())
    if proc.returncode != 0:
        if not strict and stdout:
            _note(status=EXITED,
                  reason=msgs.DIRECTIVE_EXITED_OUTPUT_USED.words(label=label, code=proc.returncode))
            (_WARNING.get() or msgs.warn)(msgs.DIRECTIVE_EXITED_OUTPUT_USED, label=label, code=proc.returncode)
            return stdout.rstrip("\n")
        err = stderr.strip()
        if err:
            raise PromptExpansionError(msgs.DIRECTIVE_EXITED.said(label=label, code=proc.returncode, stderr=err))
        raise PromptExpansionError(msgs.DIRECTIVE_EXITED_SILENT.said(label=label, code=proc.returncode))
    return stdout.rstrip("\n")


def _sub_sh(body: str, *, timeout_s: int, max_output_bytes: int) -> str:
    return run_capture(
        ["sh", "-c", body],
        timeout_s=timeout_s,
        label="!{sh}",
        max_output_bytes=max_output_bytes,
    )


def _sub_bash(body: str, *, timeout_s: int, max_output_bytes: int) -> str:
    return run_capture(
        ["bash", "-c", body],
        timeout_s=timeout_s,
        label="!{bash}",
        max_output_bytes=max_output_bytes,
    )


def _snippet_dir() -> Path:
    """Where a snippet's file is written: js's scratch directory, or for a
    confined directive the directory the jail shows (`Confinement.scratch`)."""
    confined = _CONFINED.get()
    return paths.tmp_dir() if confined is None else confined.scratch


def _interpreted(label: str, interp_argv, ext: str):
    """Build a runner: write body to a temp <ext> file, run `interp file`.

    The snippet lives in a temp dir (so it never litters the project), but it
    RUNS in the invocation cwd (``cwd=None`` inherits it) — a directive that
    probes the environment must see the directory js was launched from, not the
    throwaway compile dir. This matches the bare ``!{sh}``/``!{bash}`` runners.
    """
    def runner(body: str, *, timeout_s: int, max_output_bytes: int) -> str:
        with tempfile.TemporaryDirectory(dir=_snippet_dir()) as d:
            src = Path(d) / f"snippet{ext}"
            src.write_text(body, encoding="utf-8")
            return run_capture(
                [*interp_argv, str(src)],
                timeout_s=timeout_s,
                label=label,
                max_output_bytes=max_output_bytes,
            )
    return runner


def _compiled(label: str, compiler: str, ext: str):
    """Build a runner: write body to temp <ext>, `compiler src -o exe`, run exe.

    Compilation stays in the temp dir; the built exe RUNS in the invocation cwd
    (``cwd=None``) so it observes the real working directory, like ``_interpreted``.
    """
    def runner(body: str, *, timeout_s: int, max_output_bytes: int) -> str:
        cc = shutil.which(compiler) or compiler
        with tempfile.TemporaryDirectory(dir=_snippet_dir()) as d:
            src = Path(d) / f"snippet{ext}"
            exe = Path(d) / "snippet.out"
            src.write_text(body, encoding="utf-8")
            run_capture(
                [cc, str(src), "-o", str(exe)],
                cwd=d,
                timeout_s=timeout_s,
                label=f"{label} compile",
                max_output_bytes=max_output_bytes,
                strict=True,
            )
            return run_capture(
                [str(exe)],
                timeout_s=timeout_s,
                label=label,
                max_output_bytes=max_output_bytes,
            )
    return runner


# (is_code, runner). Add a language by adding one line here.
_SUBSYSTEMS: dict = {
    "env": (False, _sub_env),
    "file": (False, _sub_file),
    "sh": (True, _sub_sh),
    "bash": (True, _sub_bash),
    "python": (True, _interpreted("!{python}", [sys.executable], ".py")),
    "py": (True, _interpreted("!{py}", [sys.executable], ".py")),
    "node": (True, _interpreted("!{node}", ["node"], ".js")),
    "js": (True, _interpreted("!{js}", ["node"], ".js")),
    "c": (True, _compiled("!{c}", "cc", ".c")),
}
