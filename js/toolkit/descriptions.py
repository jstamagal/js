"""Markdown-backed model-facing tool descriptions with conditional sections.

Descriptions and parameter prose live under ``tool_descriptions/<tool>.md``.
The main text carries contracts and cross-references to co-present tools.
The ``<!--parameters-->`` section supplies the parameter schema descriptions.

Two independent conditional axes flip parts of a description on and off:

1. Build-time FLAGS — resolved once when the tool object is constructed:

       always-shown text
       <!--if:some_flag-->
       only shown when 'some_flag' is in the active flag set
       <!--endif-->

   `load_description(name, flags=...)` keeps a block only when its flag is active
   (e.g. the task tool's `model` section appears unless subagent model override is
   locked off). The default flag set enables `model_override`; the locked path
   passes `flags=()` to strip it.

2. CO-PRESENT TOOL NAMES — resolved at the model-facing boundary
   (`ToolRegistry.openai_specs`) against the tools that share the agent's surface:

       {{#unless fs_search}}
       ...doctrine only a shell-only agent needs...
       {{/unless}}
       {{#if fs_search}}
       ...phrasing for when fs_search is also on the surface...
       {{/if}}

   `render_tool_name_sections(text, present)` keeps an `#unless` block only when
   NONE of its named tools are on the surface, and an `#if` block only when ANY
   are. The name `jail` counts as present when the run is jailed (`-C`), and
   then `{{JAIL_DIR}}` is its DIR; `repl` counts in the REPL, where js goes on
   after the answer; `cell_tools` when a kernel cell can call
   tools of the surface, and `{{CELL_TOOLS}}` names them. This is why one description renders several
   ways: composition across the final tool set, not forked files. See
   `render_tool_name_sections`.
"""
from __future__ import annotations

import os
import re
from collections.abc import Iterable
from functools import cache
from pathlib import Path

from .. import messages as msgs, output, paths, snippets

_IF_BLOCK = re.compile(r"[ \t]*<!--if:([A-Za-z0-9_]+)-->\n?(.*?)\n?[ \t]*<!--endif-->\n?", re.DOTALL)

# {{#if a b}}...{{/if}} / {{#unless a b}}...{{/unless}}, resolved against the
# co-present tool-name set. A leading ``\`` escapes the whole block (emit verbatim
# minus the backslash); wrapping it in a backtick span keeps it literal too — the
# same escape grammar promptexpand uses. The close tag's kind is backreferenced so
# an `#if` never closes on `{{/unless}}`. Body is captured non-greedily; a nested
# opener inside it is rejected (block content is plain text, never re-scanned —
# the single-pass injection guard).
_NAME_BLOCK = re.compile(
    r"(?P<bs>\\)?(?P<tick>`)?"
    r"\{\{#(?P<kind>if|unless)[ \t]+(?P<names>[^}]*?)\}\}\n?"
    r"(?P<body>.*?)"
    r"\n?[ \t]*\{\{/(?P=kind)\}\}(?(tick)`)[ \t]*\n?",
    re.DOTALL,
)

# Leftover markers after a clean pass mean an unbalanced/mismatched block that the
# block regex could not pair — surfaced once, left literal, never a crash.
_STRAY_MARKER = re.compile(r"\{\{#(?:if|unless)\b|\{\{/(?:if|unless)\}\}")

_PARAMETERS = "<!--parameters-->"
_PARAMETER_HEADING = re.compile(r"^### ([A-Za-z0-9_.-]+)\n", re.MULTILINE)

_WARNED: set[str] = set()

# Where each description was found, for the rest of the process: a lookup
# stats every layer and asks whether the run is isolated, and every model
# call wants the descriptions again. Keyed by the stock and home roots and
# the working directory, the inputs that choose the layers; `reset_cache`
# forgets it.
_PATHS: dict[tuple[str, str, str, str], Path] = {}

# How many times `reset_cache` ran: a holder of descriptions it read keeps
# them while this is unchanged (`MCPHost.control_tools`).
_GENERATION = 0


def reset_warnings() -> None:
    """Forget which warnings were shown; each shows again once."""
    _WARNED.clear()


def _warn_once(message: str) -> None:
    if message in _WARNED:
        return
    _WARNED.add(message)
    output.notice(msgs.DESCRIPTION_PROBLEM, problem=message)


def reset_cache() -> None:
    """Drop the descriptions read; the next load finds and reads its file again."""
    global _GENERATION
    _PATHS.clear()
    _load_description.cache_clear()
    _parameter_sections.cache_clear()
    _GENERATION += 1


def stamps() -> dict[Path, tuple[int, int] | None]:
    """Each description file found from here, as it is on the disk now
    (`paths.file_stamp`)."""
    here = (str(paths.defaults_dir()), str(paths.home()), os.getcwd())
    return {path: paths.file_stamp(path) for (_name, *found_from), path in list(_PATHS.items())
            if tuple(found_from) == here}


def generation() -> int:
    """Changes each time the descriptions read are dropped (`reset_cache`)."""
    return _GENERATION


def load_description(name: str, flags: tuple[str, ...] = ("model_override",)) -> str:
    """Load a non-empty markdown description, keeping only the build-time flag
    blocks whose flag is in ``flags``. Co-present-tool-name blocks
    ({{#if}}/{{#unless}}) are left intact here and resolved later at the
    registry boundary."""
    return _load_description(_description_path(name), tuple(flags))


def _description_path(name: str) -> Path:
    key = (name, str(paths.defaults_dir()), str(paths.home()), os.getcwd())
    # Read once: another thread may clear the cache between a store and a lookup.
    try:
        return _PATHS[key]
    except KeyError:
        pass
    path = paths.find(Path("tool_descriptions") / f"{name}.md")
    if path is None:
        raise FileNotFoundError(f"missing tool description {name!r}; searched {paths.searched('tool_descriptions')}")
    _PATHS[key] = path
    return path


def _read_description(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeError as exc:
        raise ValueError(f"invalid tool description {path}: {exc}") from None


@cache
def _load_description(path: Path, flags: tuple[str, ...]) -> str:
    try:
        text = _read_description(path).strip()
    except FileNotFoundError:
        raise FileNotFoundError(f"missing tool description: {path}") from None

    active = frozenset(flags)

    def _resolve(m: re.Match) -> str:
        flag, body = m.group(1), m.group(2)
        return (body + "\n") if flag in active else ""

    text = text.split(_PARAMETERS, 1)[0]
    return (_IF_BLOCK.sub(_resolve, text) if "<!--if:" in text else text).strip()


@cache
def _parameter_sections(path: Path, stamp: tuple[int, int] | None) -> dict[str, str] | None:
    """The prose under each parameter heading of one description file as it
    stands at ``stamp``; None for a blank file."""
    text = _read_description(path)
    if not text.strip():
        return None
    parts = _PARAMETER_HEADING.split(text.partition(_PARAMETERS)[2])
    sections: dict[str, str] = {}
    for name, body in zip(parts[1::2], parts[2::2]):
        sections.setdefault(name, body.strip())
    return sections


def load_parameter_description(name: str, parameter: str, **values: object) -> str:
    """Read parameter prose from the same markdown file as its tool contract."""
    path = _description_path(name)
    sections = _parameter_sections(path, paths.file_stamp(path))
    if sections is None:
        return ""
    if parameter not in sections:
        raise ValueError(f"missing parameter description {parameter!r} in {path}")
    try:
        return snippets.substitute(sections[parameter], values)
    except KeyError as exc:
        raise ValueError(f"parameter {parameter!r} in {path} needs {{{{{exc.args[0]}}}}}") from None


def render_tool_name_sections(text: str, present: Iterable[str], *, tool: str = "") -> str:
    """Resolve ``{{#if <names>}}`` / ``{{#unless <names>}}`` blocks against the set
    of tool names sharing the agent's surface.

    ``#if`` keeps its body when ANY named tool is present; ``#unless`` keeps its
    body when NONE are. Multiple names are whitespace-separated. Evaluation is a
    single pass — a kept body is spliced in verbatim and never re-scanned, so a
    body that itself contains directive-like text cannot trigger further
    expansion. A leading ``\\`` or a full backtick-span keeps a block literal.
    Anything malformed (nested opener, no tool name, unbalanced tag) degrades to
    literal text with a one-line stderr warning — never a traceback. ``tool``
    labels the warning with the offending description's name.
    """
    if "{{#" not in text:
        return text
    active = set(present)
    label = f"Tool description {tool}: " if tool else "A tool description: "

    def _resolve(m: re.Match) -> str:
        if m.group("bs") is not None:
            return m.group(0)[1:]
        if m.group("tick") is not None:
            return m.group(0)
        body = m.group("body")
        if "{{#if" in body or "{{#unless" in body:
            _warn_once(msgs.DESCRIPTION_NESTED_BLOCK.said(label=label))
            return m.group(0)
        names = m.group("names").split()
        if not names:
            _warn_once(msgs.DESCRIPTION_BLOCK_NAMES_NO_TOOL.said(label=label))
            return m.group(0)
        keep = any(n in active for n in names)
        if m.group("kind") == "unless":
            keep = not keep
        return (body + "\n") if keep else ""

    # `_NAME_BLOCK.sub`, looking only where a block opens: its regex starts
    # with nothing the engine could search for.
    kept, rendered, done, opens = [], [], 0, text.find("{{#")
    while opens >= 0:
        block = next(filter(None, (_NAME_BLOCK.match(text, start) for start in range(max(done, opens - 2), opens + 1))), None)
        if block is not None:
            kept.append(text[done:block.start()])
            rendered += kept[-1], _resolve(block)
            done = block.end()
        opens = text.find("{{#", max(done, opens + 1))
    # A marker surviving where every BALANCED block (escaped ones still match the
    # block regex) has been stripped is a genuinely unpaired open/close tag.
    if _STRAY_MARKER.search("".join(kept) + text[done:]):
        _warn_once(msgs.DESCRIPTION_UNBALANCED.said(label=label))
    return ("".join(rendered) + text[done:]).strip()
