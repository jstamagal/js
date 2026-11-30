"""The gallery: one of everything js draws, drawn the way a chat draws it.

`/gallery` opens it in a window of the REPL screen (`GalleryWindow`); `js
gallery` prints it (`js.gallery_cli`). Both draw into a scrollback
(`screen_scrollback.Scrollback`) through the code a chat draws with: output
events through the console sink (`console.ConsoleSink`) and the screen's own
surfaces (`screen.drawing_into`), messages through their /fset formats,
`/set`'s own listing, and the REPL screen and the pickers painted by
prompt_toolkit off a terminal (`screen.snapshot`). Only the inputs are
samples: an answer's text, a tool call's arguments and its result.

What it walks, so a new one shows without an edit here: every `js.messages`
entry, under the `# --- Name ---` section of `js/messages.py` it sits in;
every stock tool (`tool_screen.stock_tools`), at each TOOLS_DISPLAY level;
every colour role and palette slot (`js.fset`); every display setting; and
every event the console draws, which the groups between them emit.
`Stage.drawn` records what was walked.

The groups, in order, are `GROUPS`; a group name shows one.
"""

from __future__ import annotations

import asyncio
import copy
import json
import re
import sys
import threading
import time
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx

from . import (
    console,
    display,
    fset,
    keys,
    messages as msgs,
    network_display,
    output,
    screen,
    screen_scrollback,
    setcmd,
    settings as _settings,
    status_bar,
    text_layout,
    tool_display,
    transcript,
)
from .toolkit import policy
from .toolkit.core import ToolResult, TurnStatus
from .toolkit.fs import unified_diff
from .toolkit.presentation import PATH_ARGS
from .toolkit.tool_screen import stock_tools

# ---------------------------------------------------------------------------
# Where it draws
# ---------------------------------------------------------------------------

class Now:
    """The loop of a scrollback no screen shows: what it is handed runs at once."""

    def call_soon_threadsafe(self, callback: Callable[..., Any], *args: Any) -> None:
        callback(*args)


class Unseen:
    """The application of a scrollback no screen shows: ``columns`` wide."""

    def __init__(self, columns: int) -> None:
        self.output = screen.FixedOutput(columns, 24)

    def invalidate(self) -> None:
        pass


@dataclass
class Stage:
    """A scrollback the gallery draws in, with the loop and application its
    surfaces queue on, the live settings it is drawn under and the keymap
    its hints name. ``drawn`` records what each walk drew, by walk."""

    scrollback: screen_scrollback.Scrollback
    loop: Any
    app: Any
    settings: dict
    keymap: keys.Keymap | None = None
    drawn: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))

    def __post_init__(self) -> None:
        self.telemetry = screen.drawing_into(SimpleNamespace(transcript_log=None), self.loop, self.scrollback,
                                             self.app)
        self.sink = _Recorder(console.ConsoleSink(self.telemetry), self.drawn["events"])

    def emit(self, name: str, /, **fields: Any) -> None:
        self.sink.emit(output.event(name, **fields))

    def notice(self, message: msgs.Message, /, **fields: Any) -> None:
        self.emit("notice", message=message, fields=fields, stderr=True, flush=True)

    def say(self, message: msgs.Message, /, **fields: Any) -> None:
        print(message.line(colour=msgs.is_terminal(_stdout()), **fields), flush=True)

    def write(self, text: str) -> None:
        _stdout().write(text)
        _stdout().flush()

    def group(self, name: str, about: msgs.Message) -> None:
        self.write("\n")
        self.say(msgs.GALLERY_GROUP, group=name, about=about.words())

    def section(self, message: msgs.Message, /, **fields: Any) -> None:
        self.write("\n")
        self.say(msgs.GALLERY_SECTION, title=message.words(**fields))

    def item(self, message: msgs.Message, /, **fields: Any) -> None:
        self.say(msgs.GALLERY_ITEM, label=message.words(**fields))

    def setting(self, key: str) -> Any:
        return _settings.knob(self.settings, key)

    def at(self, **values: Any) -> dict:
        """The live settings with ``values`` set over them."""
        changed = copy.deepcopy(self.settings)
        for key, value in values.items():
            _settings.set_dotted(changed, _settings.SPEC_BY_KEY[key].path, value)
        return changed

    def context(self, **values: Any) -> SimpleNamespace:
        """A tool call's context as the console reads it, on the live
        settings with ``values`` set over them."""
        changed = self.at(**values)
        return SimpleNamespace(config=SimpleNamespace(settings=changed),
                               kernel_render_max_lines=_settings.knob(changed, "KERNEL_LINES_MAX"))

    def width(self) -> int:
        return text_layout.block_width()


def _stdout() -> Any:
    return sys.stdout


class _Recorder:
    """A sink that names each event it hands on in ``seen``."""

    def __init__(self, sink: output.Sink, seen: set[str]) -> None:
        self._sink = sink
        self._seen = seen

    def emit(self, event: output.OutputEvent) -> None:
        self._seen.add(event.name)
        self._sink.emit(event)


# ---------------------------------------------------------------------------
# The conversation
# ---------------------------------------------------------------------------

_USER_LINES = (
    "Show me what the theme does to an error row.",
    "And a long line, to see it wrap under the mark: the words go on past the edge of the window and every "
    "row after the first starts at the column the text starts at, however wide the window is.",
)

ANSWER = """\
# Heading one

## Heading two

### Heading three

#### Heading four

##### Heading five

###### Heading six

A paragraph with **strong**, *emphasis*, ~~struck~~ text, `inline code`, a [link](https://example.com/docs) \
and an autolink <https://example.com>. A \\*backslash escape\\*, an entity &amp; and <b>HTML as text</b>.
This line comes after a soft break, and the paragraph goes on long enough that it wraps at the edge of \
the window, however wide the window is: a long line always wraps and is never cut short.

- a bullet
- a bullet with a list under it
  - nested one
  - nested two
- a bullet with `code` in it

1. first
2. second
3. third

> A block quote.
>
> > A quote inside a quote.

| tool | kind | what it shows |
|------|:----:|--------------:|
| read | quiet | a file |
| shell | command | its output |

| a wide table | wraps the text | of each cell | and on a window | too narrow for it | is drawn a row at a time |
|---|---|---|---|---|---|
| a long cell of text | another long cell | a third cell | a fourth cell | a fifth cell | a sixth |
| row two | row two | row two | row two | row two | row two |

```python
def greet(name: str) -> str:
    \"\"\"Say hello.\"\"\"
    return f"hello, {name}"  # a comment
```

```
a fence with no language
    keeps its spacing
```

    an indented code block

---

The end, after a rule.
"""

_REASONING = ("The operator wants every row a theme paints. A tool row is drawn by tool_display, an answer by "
              "display; both read the COLOR_* entries.\nSo the gallery draws each through the same code.")


def draw_conversation(stage: Stage) -> None:
    stage.section(msgs.GALLERY_USER)
    for line in _USER_LINES:
        stage.emit("user_echo", text=line)
    for markdown, title in ((True, msgs.GALLERY_ANSWER), (False, msgs.GALLERY_ANSWER_PLAIN)):
        stage.section(title)
        _answer(stage, ANSWER, markdown=markdown)
    for level in (1, 2, 3):
        stage.section(msgs.GALLERY_REASONING, level=level)
        stream = output.Key()
        stage.emit("stream_open", stream=stream)
        for piece in _REASONING.split(" "):
            stage.emit("reasoning", stream=stream, text=piece + " ", level=level, suppressed=False)
        stage.emit("answer_started", stream=stream, suppressed=False)
        stage.emit("reasoning_end", stream=stream, tokens=1234)
        stage.emit("answer", stream=stream, text="Every row goes through the code a chat draws with.",
                   markdown=True, suppressed=False)
        stage.emit("answer_end", stream=stream, suppressed=False)
    stage.section(msgs.GALLERY_STEERED)
    stage.emit("user_echo", text="Check the kernel panel too.")
    stage.notice(msgs.STEERED)


def _answer(stage: Stage, text: str, *, markdown: bool = True) -> None:
    stream = output.Key()
    stage.emit("stream_open", stream=stream)
    stage.emit("answer", stream=stream, text=text, markdown=markdown, suppressed=False)
    stage.emit("answer_end", stream=stream, suppressed=False)


# ---------------------------------------------------------------------------
# Tool exchanges
# ---------------------------------------------------------------------------

_PYTHON = 'from pathlib import Path\n\nfor path in sorted(Path("js").glob("*.py"))[:3]:\n    print(path.name)\n'
_SCRIPT = 'set -e\nfor f in js/*.py; do\n  wc -l "$f"\ndone | sort -n | tail -3\n'


def shell_result(stdout: str, *, exit_code: int = 0, stderr: str = "") -> str:
    """A `shell` result as the tool writes it: its envelope, then each stream."""
    rows = ["shell=/usr/bin/bash", f"exit={exit_code}"]
    if stdout:
        rows.append(f"--- stdout ---\n{stdout}")
    if stderr:
        rows.append(f"--- stderr ---\n{stderr}")
    if not stdout and not stderr:
        rows.append("(no output)")
    return "\n".join(rows)


def read_result(lines: Iterable[str], *, start: int = 1, total: int | None = None) -> str:
    """A `read` result as the tool writes it: `N|` rows, a paging note when more is left."""
    rows = [f"{number}|{line}" for number, line in enumerate(lines, start)]
    if total is not None:
        rows.append(f"[{total} total lines; continue with start_line={start + len(rows)}]")
    return "\n".join(rows)


def patch_result(path: str, before: str, after: str) -> str:
    """A `patch` result as the tool writes it: its summary over the change's diff."""
    return f"patched {path} (1 replacement, hash 5f1c0e9a2b7d4c31)\n{unified_diff(before, after, path, path)}"


_BEFORE = "def theme():\n    colours = fset.hexes(ROLES)\n    return Theme(*colours)\n"
_AFTER = "def theme():\n    \"\"\"The colours /fset gives now.\"\"\"\n    colours = fset.hexes(ROLES)\n    return Theme(*colours)\n"
_SOURCE = ['"""The gallery."""', "", "from __future__ import annotations", "", "import copy", "import json"]
_LISTING = "\n".join(f"{n:>4} js/{name}.py" for n, name in ((88, "usage_display"), (230, "status_bar"),
                                                             (651, "display")))

# Arguments and a result for the stock tools a chat calls most, as a model
# calls them. Any other tool is drawn from its schema (`_generic`).
SAMPLES: dict[str, tuple[dict, Any]] = {
    "shell": ({"command": _SCRIPT, "description": "the three longest modules"}, shell_result(_LISTING)),
    "read": ({"file_path": "js/gallery.py", "start_line": 1, "end_line": 6},
             read_result(_SOURCE, total=640)),
    "write": ({"file_path": "notes/theme.md", "content": "# Theme notes\n\n- error rows: slot 04\n- ok rows: slot 03\n"},
              "wrote 52 bytes to notes/theme.md (new file, hash 0d7f3a91c2e4b856)"),
    "patch": ({"file_path": "js/display.py", "old_string": "def theme():\n",
               "new_string": "def theme():\n    \"\"\"The colours /fset gives now.\"\"\"\n"},
              patch_result("js/display.py", _BEFORE, _AFTER)),
    "fs_search": ({"pattern": "def render_", "path": "js", "output_mode": "content"},
                  "js/display.py:280:def render_markdown(source: str, width: int) -> str:\n"
                  "js/tool_display.py:607:def render_exchange(name, args, result=None, *, level):"),
    "fetch": ({"url": "https://no-color.org/"},
              "NO_COLOR\n\nCommand-line software which adds ANSI color to its output by default should check\n"
              "for a NO_COLOR environment variable that, when present and not an empty string,\n"
              "prevents the addition of ANSI color."),
    "task": ({"tasks": ["List every COLOR_* entry the tool rows read."], "agent_id": "explore"},
             "t1: 1 task done\n[t1.1 explore] COLOR_TOOL, COLOR_OK, COLOR_ERROR, COLOR_WARN, COLOR_DIM, COLOR_PANEL"),
    "kernel": ({"code": _PYTHON}, "display.py\nfset.py\ngallery.py"),
    "plan": ({"plan_name": "gallery", "version": "1", "content": "# Gallery\n\n1. Walk the messages.\n2. Walk the tools.\n"},
             "wrote plan gallery v1 to ~/.js/var/plans/gallery-1.md"),
}


def _sample_value(name: str, schema: dict, *, body: bool = False, lexer: str | None = None) -> Any:
    """A value for parameter ``name`` of ``schema``'s type: a path for a
    path, a few lines for a body, the first choice of an enum."""
    if "enum" in schema:
        return schema["enum"][0]
    kind = schema.get("type")
    if kind == "integer":
        return 3
    if kind == "number":
        return 1.5
    if kind == "boolean":
        return True
    if kind == "array":
        return [_sample_value(name, schema.get("items") or {"type": "string"})]
    if kind == "object":
        return {}
    if name in PATH_ARGS:
        return "js/gallery.py"
    if body:
        return _PYTHON if lexer == "python" else _SCRIPT if lexer == "bash" else "first line\nsecond line\nthird line\n"
    return {"url": "https://example.com/docs", "command": "git status --short", "query": "terminal colour themes",
            "pattern": "COLOR_*", "code": "print(1 + 1)"}.get(name, f"{name.replace('_', ' ')} sample")


def _generic(tool: Any) -> tuple[dict, Any]:
    """Arguments for ``tool`` from its schema, the ones its row shows (its
    key argument, its body, what it says) and those it requires, and a
    result of the kind its presentation reads."""
    shown = tool.presentation
    params = tool.params or {}
    named = [next((key for key in shown.key if key in params), None), shown.body, shown.said, *tool.required]
    args = {name: _sample_value(name, params[name], body=name == shown.body, lexer=shown.lexer)
            for name in dict.fromkeys(named) if name and name in params}
    result: Any = {
        "command": shell_result("first line\nsecond line\nlast line"),
        "file": read_result(_SOURCE),
        "diff": patch_result("js/gallery.py", _BEFORE, _AFTER),
    }.get(shown.result, f"{tool.name} result, first line\nsecond line\nthird line")
    return args, result


def tool_call(tool: Any) -> tuple[dict, Any]:
    """The arguments and result the gallery draws ``tool`` with."""
    return SAMPLES.get(tool.name) or _generic(tool)


def _exchange(stage: Stage, context: Any, name: str, args: dict | None, result: Any = None, *,
              malformed: bool = False, finish: bool = True) -> None:
    """One call through the console, as the dispatcher reports it: its
    call, then (``finish``) its result."""
    call = output.Key()
    stage.emit("tool_call", call=call, name=name, args=args, malformed=malformed, context=context)
    if finish:
        stage.emit("tool_result", call=call, name=name, args=args, result=result, malformed=malformed,
                   context=context, view=None)


def _settle(stage: Stage) -> None:
    stage.emit("tools_settle")


def draw_tools(stage: Stage) -> None:
    tools = stock_tools()
    for level in (1, 2, 3):
        context = stage.context(TOOLS_DISPLAY=level)
        stage.section(msgs.GALLERY_TOOLS_EVERY, level=level)
        for tool in tools:
            args, result = tool_call(tool)
            _exchange(stage, context, tool.name, args, result)
            stage.drawn[f"tools {level}"].add(tool.name)
        _settle(stage)
        stage.section(msgs.GALLERY_TOOLS_STATES, level=level)
        _states(stage, context, level)
        if level == 1:
            stage.section(msgs.GALLERY_TOOLS_QUIET)
            _quiet(stage, context)
        if level < 3:
            stage.section(msgs.GALLERY_TOOLS_LONG, level=level)
            lines = "\n".join(f"test_gallery.py::test_{n:02d} PASSED" for n in range(1, 41))
            _exchange(stage, context, "shell", {"command": "just test-file tests/test_gallery.py"},
                      shell_result(lines + "\n40 passed in 2.31s"))
            _settle(stage)
    stage.section(msgs.GALLERY_TOOLS_NONE)
    for verbosity in ("quiet", "normal", "verbose"):
        stage.section(msgs.GALLERY_KERNEL, verbosity=verbosity)
        _kernel(stage, verbosity)


def _states(stage: Stage, context: Any, level: int) -> None:
    settings = context.config.settings
    command = {"command": "just test"}
    stage.item(msgs.GALLERY_STATE_LIVE)
    stage.telemetry.exchange_factory().open(tool_display.render_exchange(
        "shell", command, None, level=level, preview=tool_display.preview_lines(settings), settings=settings,
        live=["tests/test_display.py ........", "tests/test_fset.py ......", "tests/test_gallery.py ..."],
        elapsed="12s"))
    stage.item(msgs.GALLERY_STATE_OK)
    _exchange(stage, context, "shell", command, shell_result("412 passed in 9.80s"))
    stage.item(msgs.GALLERY_STATE_FAILED)
    _exchange(stage, context, "shell", command,
              shell_result("411 passed, 1 failed", exit_code=1,
                           stderr="FAILED tests/test_gallery.py::test_every_entry - KeyError: 'path'"))
    _exchange(stage, context, "read", {"file_path": "notes/missing.md"}, "ERROR: no such file: notes/missing.md")
    stage.item(msgs.GALLERY_STATE_TRIES)
    from .tool_errors import ToolErrorTracker

    tracker = ToolErrorTracker()
    _exchange(stage, context, "fetch", {"url": "https://example.com/gone"},
              tracker.record("fetch", "ERROR: HTTP 404 Not Found"))
    stage.item(msgs.GALLERY_STATE_CANCELLED)
    _exchange(stage, context, "shell", {"command": "sleep 600"}, shell_result("", exit_code=-9))
    stage.notice(msgs.TURN_INTERRUPTED_KEPT)
    stage.item(msgs.GALLERY_STATE_REFUSED)
    refused = {"command": "rm -rf build"}
    _exchange(stage, context, "shell", refused, policy.argument_refusal("shell", refused, {"shell": ["rm -rf"]}))
    stage.item(msgs.GALLERY_STATE_TIMED_OUT)
    _exchange(stage, context, "fetch", {"url": "https://example.com/slow"}, "ERROR: fetch timed out after 30 seconds")
    stage.item(msgs.GALLERY_STATE_HANDLE)
    _exchange(stage, context, "shell", {"command": "just test-on vader"},
              'command still running after 30s (handle 3, pid 4242). It keeps running. Poll it with action="poll", '
              'handle="3" for new output, action="wait", handle="3", timeout=N to block for it, or '
              'action="kill", handle="3" to stop it.\n--- stdout so far ---\nsyncing to vader\nHANDLE 3 RUNNING')
    stage.item(msgs.GALLERY_STATE_MALFORMED)
    try:
        json.loads('{"command": "ls" "-la"}')
    except json.JSONDecodeError as exc:
        _exchange(stage, context, "shell", None, f"ERROR: invalid arguments for shell: {exc}", malformed=True)
    stage.item(msgs.GALLERY_STATE_IMAGE)
    _exchange(stage, context, "read", {"file_path": "docs/screenshot.png"},
              ToolResult([{"type": "text", "text": "docs/screenshot.png: PNG image, 1280x800"},
                          {"type": "image", "mimeType": "image/png", "data": ""}]))
    _settle(stage)
    stage.item(msgs.GALLERY_STATE_AGENT)
    _exchange(stage, context, "task", {"tasks": ["Read the theme files and list the slots each sets."],
                                       "agent_id": "explore"}, finish=False)


def _quiet(stage: Stage, context: Any) -> None:
    for path in ("js/display.py", "js/fset.py", "js/tool_display.py"):
        _exchange(stage, context, "read", {"file_path": path}, read_result(_SOURCE[:2]))
    for pattern in ("COLOR_OK", "COLOR_ERROR"):
        _exchange(stage, context, "fs_search", {"pattern": pattern, "path": "defaults"}, "defaults/fset:20:fset ...")
    _exchange(stage, context, "shell", {"command": "git status --short"}, shell_result(" M js/gallery.py"))
    _exchange(stage, context, "read", {"file_path": "js/missing.py"}, "ERROR: no such file: js/missing.py")
    _settle(stage)


_TRACEBACK = """Traceback (most recent call last):
  File "<cell 3>", line 2, in <module>
    theme = load("paper")
  File "<cell 1>", line 5, in load
    raise KeyError(name)
KeyError: 'paper'"""


def _kernel(stage: Stage, verbosity: str) -> None:
    context = stage.context(KERNEL_VERBOSITY=verbosity)
    base = dict(context=context, level=verbosity, stderr="", display="", error="", elapsed=0.42, added=[],
                removed=[], namespace=["Path", "paths"], images=[], interrupted=False)
    stage.emit("kernel_note", context=context, kind="entry", level=verbosity,
               content=msgs.KERNEL_STARTED.body_runs(cwd="~/js"), style="COLOR_ACCENT", verbose_only=False)
    stage.emit("kernel_execution", **{**base, "code": _PYTHON, "stdout": "display.py\nfset.py\ngallery.py\n",
                                      "stderr": "warning: 3 of 41 shown\n", "display": "<Figure 1>",
                                      "cell": 1, "added": ["paths"], "images": [Path("~/js/var/cache/images/cell1.png")]})
    stage.emit("kernel_execution", **{**base, "code": 'theme = load("paper")\nprint(theme)', "stdout": "",
                                      "error": _TRACEBACK, "cell": 2, "removed": ["theme"]})
    stage.emit("kernel_execution", **{**base, "code": "import time\ntime.sleep(600)", "stdout": "",
                                      "cell": 3, "interrupted": True})
    many = "\n".join(f"row {n}" for n in range(1, int(context.kernel_render_max_lines) + 9))
    stage.emit("kernel_execution", **{**base, "code": "for n in range(1, 40):\n    print('row', n)",
                                      "stdout": many + "\n", "cell": 4})
    stage.emit("kernel_note", context=context, kind="event", level=verbosity,
               content="Kernel died: exit 137. Restarting.", style="COLOR_WARN", verbose_only=False)
    stage.emit("kernel_note", context=context, kind="note", level=verbosity,
               content=[[("", "toolbox: saved tool "), ("", "wc_lines")]], style="COLOR_ACCENT", verbose_only=True)


# ---------------------------------------------------------------------------
# Notices and messages
# ---------------------------------------------------------------------------

class _Overloaded(Exception):
    """A provider's overload, as its error body names it."""

    def __str__(self) -> str:
        return "server_is_overloaded: the servers are currently overloaded"


class _Status(Exception):
    """A provider's failure with an HTTP status."""

    status_code = 429

    def __str__(self) -> str:
        return "rate limit reached for requests"


def _subagent(index: int, kind: str, window: int | None) -> dict:
    return {"agent": "explore", "kind": kind, "index": index, "total": 3, "model": "claude-haiku-4-5",
            "provider": "anthropic", "route": "anthropic/claude-haiku-4-5", "effort": "low" if index != 2 else "",
            "tools": 12, "session": "explore-01" if index != 3 else "", "session_file": None, "window": window}


def draw_notices(stage: Stage) -> None:
    stage.section(msgs.GALLERY_KINDS)
    stage.notice(msgs.MODEL_SET, model="anthropic/claude-sonnet-4-5")
    stage.notice(msgs.FAILED_WARN, error="SPELLCHECK_TIMEOUT: aspell did not answer in 2s")
    stage.notice(msgs.FAILED, error="ValueError: unknown theme 'papre'")
    stage.section(msgs.GALLERY_RUN_LINE)
    stage.emit("run_line", fields=["host=yoda", "model=claude-sonnet-4-5", "key=set", "wire=anthropic",
                                   "provider=anthropic", "base=provider-default", "ctx=200000", "max_out=32000",
                                   "effort=high", "connect_timeout=10s", "first_byte_timeout=120s",
                                   "vision=on", "tools=44"])
    stage.section(msgs.GALLERY_SUBAGENTS)
    for index, (kind, window) in enumerate((("task", 2), ("agent", 0), ("background", None)), 1):
        stage.emit("subagent_start", **_subagent(index, kind, window))
    for index, (kind, outcome) in enumerate((("task", "ok"), ("agent", "error"), ("background", "cancelled")), 1):
        stage.emit("subagent_end", **_subagent(index, kind, None), outcome=outcome, elapsed_s=74.0 * index,
                   prompt_tokens=18234, output_tokens=2210, calls=index != 3)
    stage.section(msgs.GALLERY_COMPACTION)
    stage.notice(msgs.AUTO_COMPACT_ARMED, fullness=0.82)
    stage.emit("network", level=1, line=msgs.NET_COMPACTING.said(model="claude-haiku-4-5",
                                                                url="https://api.anthropic.com"), fallback=False)
    stage.notice(msgs.SUMMARY_SPLIT, depth=1)
    stage.notice(msgs.COMPACTED, keep_from=41, total=58, model="claude-haiku-4-5")
    stage.notice(msgs.COMPACT_SKIPPED_SAVINGS, savings=812, required=4000)
    stage.notice(msgs.AUTO_COMPACT_PAUSED)
    stage.section(msgs.GALLERY_NETWORK)
    for level, lines in ((1, [msgs.NET_CONNECTING.said(url="https://api.anthropic.com/v1/messages")]),
                         (2, [msgs.NET_CONNECTED.said(host="api.anthropic.com", ms=182),
                              msgs.NET_CACHE_BREAK.said(before=48213, after=1024, drop=0.98, idle=312)]),
                         (3, [network_display.LabelledLine("summary", msgs.NET_ROLE_CONNECTED.said(
                             role="summary", host="api.anthropic.com", ms=96))])):
        stage.item(msgs.GALLERY_NET_LEVEL, level=level)
        for line in lines:
            stage.emit("network", level=level, line=line, fallback=False)
    stage.item(msgs.GALLERY_RETRIES)
    timeout = httpx.ReadTimeout("read timed out", request=httpx.Request("POST", "https://api.anthropic.com/v1/messages"))
    stage.emit("retry_wait", n=1, attempts=5, delay=2.0, error=timeout, label="")
    stage.emit("retry_tick", left=1.0)
    stage.emit("retry_done")
    stage.emit("retry_wait", n=1, attempts=5, delay=4.0, error=_Status(), label="summary")
    for n in (1, 2, 3):
        stage.emit("retry_wait", n=n, attempts=5, delay=2.0 * n, error=_Overloaded(), label="")
    stage.emit("first_byte_tick", waited=3.0)
    stage.emit("first_byte_done")
    _call_stats(stage, "")
    stage.emit("retry_gave_up", n=5, error=_Overloaded(), label="")
    stage.notice(msgs.RETRY_GAVE_UP, n=5, failure=msgs.NET_FAILURE.said(
        kind=msgs.NET_CONNECT_FAILED.said(), detail="api.anthropic.com [Errno 111] Connection refused"))
    stage.section(msgs.GALLERY_USAGE)
    _call_stats(stage, "")
    _call_stats(stage, "summary")
    stage.notice(msgs.COST_TOTAL, calls=msgs.plural(14, "call"), cost="$0.4210")
    stage.notice(msgs.COST_TOKENS, input="182,340", cache_read="161,002", cache_write="12,800", output="9,412",
                 reasoning="3,120")
    stage.notice(msgs.COST_MODEL, model="anthropic/claude-sonnet-4-5", calls=msgs.plural(12, "call"),
                 tokens="188,201", cost="$0.4012")
    stage.notice(msgs.TURNS_COUNT, messages=msgs.plural(58, "message"))
    stage.section(msgs.GALLERY_CONTINUE)
    stage.notice(msgs.CONTINUE_HINT, command="js -c repl-2026-11-29-12-57 -p 'and the warnings?'")
    stage.notice(msgs.RESUME_HINT, command="js --session repl-2026-11-29-12-57")
    stage.section(msgs.GALLERY_BACKGROUND)
    stage.emit("subagent_end", **_subagent(3, "background", None), outcome="ok", elapsed_s=212.0,
               prompt_tokens=40211, output_tokens=3022, calls=True)
    stage.notice(msgs.TASK_WAKE)
    for section, names in message_sections():
        stage.section(msgs.GALLERY_ENTRIES, section=section)
        for name in names:
            entry = msgs.ENTRIES[name]
            stage.say(entry, **entry.sample_fields(lambda _index, field_name: f"<{field_name}>"))
            stage.drawn["entries"].add(name)


def _call_stats(stage: Stage, label: str) -> None:
    stage.emit("call_stats", label=label, elapsed_s=8.42, finish="tool_calls", tool_calls=3, tokens=1210,
               first_token_s=0.81, prompt_tokens=48213, cached_tokens=41002, trace=None, suppressed=False)


_SECTION = re.compile(r"^# --- (.+?) -+$")
_ENTRY = re.compile(r"^([A-Z][A-Z0-9_]*) = Message\(")


def message_sections() -> list[tuple[str, list[str]]]:
    """Every `js.messages` entry, under the `# --- Name ---` line of
    `js/messages.py` it sits beneath, in the file's order. An entry the
    file's text does not show (one made some other way) comes last, under
    the last section."""
    sections: list[tuple[str, list[str]]] = []
    placed: set[str] = set()
    for line in Path(msgs.__file__).read_text(encoding="utf-8").splitlines():
        heading = _SECTION.match(line)
        entry = _ENTRY.match(line)
        if heading is not None:
            sections.append((heading.group(1), []))
        elif entry is not None and entry.group(1) in msgs.ENTRIES and sections:
            sections[-1][1].append(entry.group(1))
            placed.add(entry.group(1))
    rest = [name for name in msgs.ENTRIES if name not in placed]
    if rest:
        if not sections:
            sections.append(("", []))
        sections[-1][1].extend(rest)
    return [(title, names) for title, names in sections if names]


# ---------------------------------------------------------------------------
# The screen's chrome
# ---------------------------------------------------------------------------

def _repl_screen(stage: Stage, columns: int, rows: int, status: Callable[[int], str],
                 windows: screen.Windows | None = None) -> Any:
    """The REPL screen (`screen.build_app`) on ``columns`` by ``rows`` cells,
    its bar ``status``, painted by `screen.snapshot`."""
    from prompt_toolkit.application import Application
    from prompt_toolkit.history import InMemoryHistory
    from prompt_toolkit.input import DummyInput

    async def on_line(line: str) -> None:
        return None

    app, _main = screen.build_app(
        prompt=display.prompt, history=InMemoryHistory(), completer=None, on_line=on_line,
        on_interrupt=lambda: False, on_eof=lambda: None, status=status, keymap=stage.keymap,
        windows=windows,
        application_factory=lambda **options: Application(input=DummyInput(),
                                                          output=screen.FixedOutput(columns, rows), **options))
    app.layout.current_buffer.text = "/fset COLOR_ERROR 05"
    return app


def _bar(width: int, *, status: TurnStatus | None = None, turn: bool = True, window: int | None = None,
         activity: list[int] | None = None, keepalive: str | None = None, cost: str | None = None) -> str:
    now = time.monotonic()
    phase, count = status_bar.turn_centre(status, now=now) if status is not None else ("", None)
    return status_bar.status_line(
        width, clock=time.strftime("%H:%M"), provider="anthropic", model="claude-sonnet-4-5",
        context_tokens=48213, phase=phase, output_tokens=count,
        throbber=status_bar.throbber_frame(now) if turn and status is not None else "",
        agent_id="me", session_short="repl-2026-11-29-12-57", cache_pct=87, cost=cost, window=window,
        activity=activity, keepalive=keepalive)


def draw_chrome(stage: Stage) -> None:
    columns = stage.width()
    stage.section(msgs.GALLERY_STATUS)
    now = time.monotonic()
    states = (
        (msgs.GALLERY_BAR_IDLE, columns, lambda width: _bar(width)),
        (msgs.GALLERY_BAR_TURN, columns, lambda width: _bar(width, status=TurnStatus(output_tokens=2410))),
        (msgs.GALLERY_BAR_TOOL, columns,
         lambda width: _bar(width, status=TurnStatus(tool="shell", tool_extra=2, tool_started=now - 14))),
        (msgs.GALLERY_BAR_COMPACTING, columns, lambda width: _bar(width, status=TurnStatus(compacting=True))),
        (msgs.GALLERY_BAR_FIRST_BYTE, columns, lambda width: _bar(width, status=TurnStatus(waiting_since=now - 7))),
        (msgs.GALLERY_BAR_RETRY, columns,
         lambda width: _bar(width, status=TurnStatus(retry=2, retry_of=5, retry_at=now + 4))),
        (msgs.GALLERY_BAR_WINDOWS, columns, lambda width: _bar(width, window=2, activity=[3])),
        (msgs.GALLERY_BAR_WARM, columns, lambda width: _bar(width, keepalive="13:04", cost="$0.4210")),
        (msgs.GALLERY_BAR_NARROW, min(columns, 48),
         lambda width: _bar(width, status=TurnStatus(output_tokens=12800), cost="$0.4210")),
    )
    for label, width, status in states:
        stage.item(label)
        painted = screen.snapshot(_repl_screen(stage, width, 3, status)).split("\n")
        stage.write("\n".join(painted[1:]))
    stage.section(msgs.GALLERY_SPINNER)
    frames = str(stage.setting("SPINNER_FRAMES") or "")
    stage.write("  ".join(msgs.STATUS_SPINNER.line(spinner=frame) for frame in frames) + "\n")
    stage.section(msgs.GALLERY_SPLIT)
    split, rows = _split(stage)
    stage.write(screen.snapshot(_repl_screen(stage, columns, 18, lambda width: _bar(width, window=2, activity=[3]),
                                             windows=split.windows)))
    stage.section(msgs.GALLERY_WINDOW_LIST)
    from .repl_window_commands import say_rows

    say_rows(rows)
    stage.section(msgs.GALLERY_PICKER_SKILLS)
    stage.write(screen.snapshot(_skills(columns)))
    stage.section(msgs.GALLERY_PICKER_MODELS)
    stage.write(screen.snapshot(_models(columns)))
    stage.section(msgs.GALLERY_PICKER_SESSIONS)
    stage.write(screen.snapshot(_sessions(columns)))


class _Running:
    """A task that has not ended."""

    @staticmethod
    def done() -> bool:
        return False


class _SampleWindows(screen.Windows):
    """The split sample has a main window and three subagent windows."""

    @staticmethod
    def limit() -> int:
        return 4


def _split(stage: Stage) -> tuple[Any, list[dict]]:
    """Four windows, the first two on screen with window 2 current, window 3
    hidden with output not seen, and their /window list rows."""
    from .subagent_windows import SubagentWindow, SubagentWindows

    windows = _SampleWindows()
    windows.set_main(screen_scrollback.Scrollback())
    owner = SubagentWindows(windows, SimpleNamespace(loop=None))
    windows.view(1).scrollback.append(display.user_line(_USER_LINES[0]))
    agent, gap = display.agent_speaker()
    windows.view(1).scrollback.append(f"{agent}Every row goes through the code a chat draws with.\n")
    for agent_id, state in (("explore", "running"), ("review", "finished"), ("theme", "new")):
        view = windows.open()
        window = view.owner = SubagentWindow(owner, view, {"agent": agent_id} if state != "new" else None,
                                             agent=agent_id)
        if state == "running":
            window.task = _Running()
        elif state == "finished":
            view.seen = True
            window.finished(_resumed)
        view.scrollback.append(msgs.SUBAGENT_STARTED.line(**console.subagent_started_fields(
            _subagent(view.number - 1, "task", view.number))) + "\n")
    windows.show(2)
    windows.view(3).active = True
    return owner, owner.rows()


async def _resumed(text: str) -> None:
    """The turn a finished subagent's window would run: none, in the gallery."""


def _skills(columns: int) -> Any:
    from prompt_toolkit.input import DummyInput

    from . import skill_picker
    from .skills import SkillMetadata

    skills = [SkillMetadata(name, about, (), source, Path(name)) for name, about, source in (
        ("commit", "Write the commit message for the staged change.", "stock"),
        ("review", "Review a branch against main before it merges.", "home"),
        ("theme", "Tune a theme's palette slots one at a time.", "project"))]
    picker = skill_picker.SkillPicker(skills, ["review"])
    picker.move(1)
    return picker.application(input=DummyInput(), output=screen.FixedOutput(columns, 6))


def _models(columns: int) -> Any:
    from prompt_toolkit.input import DummyInput

    from . import picker as model_picker

    picker = model_picker.ModelPicker()
    picker.provider_rows = [model_picker.ProviderRow("anthropic", "Anthropic", "login"),
                            model_picker.ProviderRow("openrouter", "OpenRouter", "env")]
    picker.model_rows = [model_picker.ModelRow(model, "anthropic")
                         for model in ("claude-haiku-4-5", "claude-sonnet-4-5", "claude-opus-4-1")]
    picker.provider_index, picker.model_index, picker.focus = 0, 1, "models"
    picker.detail = msgs.PICK_PROVIDER_DETAIL.text(provider="anthropic", source="login",
                                                   models=msgs.plural(3, "model"))
    return picker.application(input=DummyInput(), output=screen.FixedOutput(columns, 9))


def _sessions(columns: int) -> Any:
    from prompt_toolkit.input import DummyInput

    from . import paths, session_picker, session_query

    now = time.time()
    home = str(paths.user_home())
    sessions = [session_query.Session(path=f"{home}/.js/var/sessions/js/{name}/session.jsonl", agent=agent,
                                      cwd=f"{home}/js", mode="repl", title=title, started=now - age - 900,
                                      last=now - age, mtime=now - age, turns=turns, messages=turns * 4,
                                      replied=True, models=("claude-sonnet-4-5",))
                for name, agent, title, age, turns in (
                    ("repl-2026-11-29-12-57", "me", "Tune the paper theme", 60, 12),
                    ("repl-2026-11-28-21-14", "me", "Window handling", 86400, 31),
                    ("task-2026-11-28-20-02", "explore", "List the COLOR_* readers", 90000, 3))]
    picker = session_picker.SessionPicker(sessions, cwd=f"{home}/js", home=home, now=now)
    return picker.application(input=DummyInput(), output=screen.FixedOutput(columns, 8))


# ---------------------------------------------------------------------------
# Colours
# ---------------------------------------------------------------------------

_SWATCH = "███"


def _colour_row(name: str) -> str:
    """Entry ``name``: a swatch and its name in its colour, its value and
    the colour it resolves to."""
    colour = fset.hex_for(name) or ""
    value = fset.lookup(name) or ""
    runs: list[fset.Run] = [(colour, _SWATCH), ("", " "), (colour, f"{name:<24}"), ("", f" {value:<22} "),
                            ("", colour or msgs.GALLERY_UNSET.words())]
    return fset.to_ansi(runs)


def draw_colours(stage: Stage) -> None:
    stage.write("\n")
    stage.say(msgs.GALLERY_THEME, theme=fset.theme_name() or msgs.NONE_VALUE.words(), style=fset.code_style(),
              host=fset.lookup(fset.HOST_COLOR) or msgs.NONE_VALUE.words())
    stage.section(msgs.GALLERY_ROLES)
    for name in (*fset.ROLES, fset.HOST_COLOR):
        stage.write(_colour_row(name) + "\n")
        stage.drawn["colours"].add(name)
    stage.section(msgs.GALLERY_PALETTE)
    across = max(1, stage.width() // 22)
    slots = [fset.palette_name(slot) for slot in range(fset.PALETTE_SIZE)]
    for start in range(0, len(slots), across):
        runs: list[fset.Run] = []
        for name in slots[start:start + across]:
            colour = fset.hex_for(name) or ""
            runs += [(colour, f"{_SWATCH} {name[-2:]} {colour or '-':<8}"), ("", "   ")]
            stage.drawn["colours"].add(name)
        stage.write(fset.to_ansi(runs).rstrip() + "\n")
    stage.section(msgs.GALLERY_SETTINGS)
    listing = setcmd.show_lines_effective(stage.settings, None, "display", columns=stage.width())
    for line in listing.lines:
        print(line)


# ---------------------------------------------------------------------------
# The groups
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Group:
    about: msgs.Message
    draw: Callable[[Stage], None]


GROUPS: dict[str, Group] = {
    "conversation": Group(msgs.GALLERY_ABOUT_CONVERSATION, draw_conversation),
    "tools": Group(msgs.GALLERY_ABOUT_TOOLS, draw_tools),
    "notices": Group(msgs.GALLERY_ABOUT_NOTICES, draw_notices),
    "chrome": Group(msgs.GALLERY_ABOUT_CHROME, draw_chrome),
    "colours": Group(msgs.GALLERY_ABOUT_COLOURS, draw_colours),
}

ALL = "all"


def parse_groups(words: Iterable[str]) -> tuple[list[str], msgs.Said | None]:
    """The groups ``words`` name, in the gallery's order; every group for
    none or `all`; or why a word names none."""
    chosen: list[str] = []
    for word in words:
        word = word.lower()
        if word == ALL:
            return list(GROUPS), None
        if word not in GROUPS:
            return [], msgs.GALLERY_UNKNOWN_GROUP.said(group=word, groups=" ".join([*GROUPS, ALL]))
        chosen.append(word)
    return [name for name in GROUPS if name in chosen] or list(GROUPS), None


def draw(stage: Stage, groups: Iterable[str], *, interactive: bool) -> None:
    """Draw ``groups`` where stdout writes reach the stage's scrollback."""
    if interactive:
        defaults = keys.default_keymap()
        stage.say(msgs.GALLERY_HINT.with_keymap(stage.keymap or defaults, defaults))
    for name in groups:
        group = GROUPS[name]
        stage.group(name, group.about)
        group.draw(stage)
        _settle(stage)


def render(groups: Iterable[str], settings: dict, *, columns: int | None = None) -> tuple[str, Stage]:
    """``groups`` drawn into a scrollback no screen shows: its text, with
    the colour escapes a terminal gets and all folded details expanded,
    and the stage it was drawn on."""
    scrollback = screen_scrollback.Scrollback()
    scrollback.lines_max = 0
    scrollback.toggle_key = ""
    app = Unseen(columns or text_layout.terminal_width())
    stage = Stage(scrollback, Now(), app, settings)
    installed = network_display.installed_sink
    network_display.install_sink(network_display.NetSink(
        level=lambda: _settings.knob(settings, "NET_DISPLAY"), emit=lambda line: print(line, flush=True)))
    try:
        with screen.capture_stdio(stage.loop, scrollback, app):
            draw(stage, groups, interactive=False)
    finally:
        network_display.install_sink(installed)
    scrollback.flush()
    scrollback.toggle_reasoning()
    return scrollback.buffer.text + "\n", stage


# ---------------------------------------------------------------------------
# The window
# ---------------------------------------------------------------------------

class GalleryWindow:
    """The owner of the window /gallery opens (`screen.View.owner`). It runs
    no agent: a line typed in it names the groups to show (`all` for every
    one), `q` closes it, and `draw` draws it again, as a changed /set or
    /fset does. A redraw keeps the row the window was scrolled to."""

    agent = ""
    launch = None
    context = None
    fresh = False

    def __init__(self, windows: Any, view: screen.View, state: Any, groups: list[str]) -> None:
        self._windows = windows
        self.view = view
        self._state = state
        self.groups = groups
        self._lock = threading.Lock()
        self._drawn = False
        view.scrollback.lines_max = 0

    @property
    def scrollback(self) -> screen_scrollback.Scrollback:
        return self.view.scrollback

    @property
    def number(self) -> int:
        return self.view.number

    def busy(self) -> bool:
        return False

    def state(self) -> str:
        return msgs.GALLERY_WINDOW.words()

    def cancel(self) -> bool:
        return False

    def send(self, text: str) -> None:
        """A line typed in the window, on the loop: `q` closes it; group
        names show those groups, drawn off the loop."""
        words = text.split()
        if words == ["q"]:
            self._windows.windows.kill(self.number)
            return
        groups, refused = parse_groups(words)
        if refused is not None:
            with screen.writing(self.scrollback):
                msgs.say_said(refused)
            return
        self.groups = groups
        asyncio.get_running_loop().run_in_executor(None, self.draw)

    def draw(self) -> None:
        """Draw the gallery in the window again, off the loop. The window
        keeps the row it was on; the first draw starts at the top."""
        loop, app = self._windows.loop, self._windows.app
        with self._lock:
            kept: dict[str, int] = {}
            first = not self._drawn
            self._drawn = True

            def start() -> None:
                document = self.scrollback.buffer.document
                rows = self.view.rows() or app.output.get_size().rows - 2
                kept["row"] = rows - 1 if first else document.cursor_position_row
                self.scrollback.clear()

            def finish() -> None:
                self.scrollback.flush()
                buffer = self.scrollback.buffer
                row = max(0, min(kept["row"], buffer.document.line_count - 1))
                buffer.cursor_position = buffer.document.translate_row_col_to_index(row, 0)
                # Drawn again off screen, it has nothing new to point out.
                if self.number not in self._windows.windows.visible:
                    self.view.active = False
                app.invalidate()

            stage = Stage(self.scrollback, loop, app, self._state.settings, getattr(self._state, "keymap", None))
            loop.call_soon_threadsafe(start)
            with screen.writing(self.scrollback), transcript.unlogged_stdio():
                draw(stage, self.groups, interactive=True)
            loop.call_soon_threadsafe(finish)


def galleries(state: Any) -> list[GalleryWindow]:
    """The gallery windows open on the REPL screen of ``state``."""
    windows = getattr(state, "windows", None)
    if windows is None:
        return []
    return [view.owner for view in (windows.windows.view(number) for number in windows.windows.numbers())
            if view is not None and isinstance(view.owner, GalleryWindow)]


def open_window(state: Any, groups: list[str], on_loop: Callable[[Callable[[], Any]], Any]) -> msgs.Said | None:
    """Show the gallery of ``groups`` in its window, opening one when none
    is open, and make it current; why not, or None. ``on_loop`` runs a call
    on the REPL's loop."""
    windows = state.windows
    shown = next(iter(galleries(state)), None)
    if shown is None:
        view = on_loop(windows.windows.open)
        if view is None:
            return msgs.WINDOW_FULL.said(max=windows.windows.limit())
        shown = view.owner = GalleryWindow(windows, view, state, groups)
    shown.groups = groups
    on_loop(lambda: windows.windows.switch(shown.number))
    shown.draw()
    return None


def redraw(state: Any) -> None:
    """Draw each open gallery again: a /set or /fset changed what it shows.
    Called on a thread that runs a loop (an `on` handler's), it draws off it."""
    for gallery in galleries(state):
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            gallery.draw()
        else:
            loop.run_in_executor(None, gallery.draw)
