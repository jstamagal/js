"""Core tool contracts for the js agent.

The runtime depends on this module, not on individual tool implementations.
Tools are small Python objects with an OpenAI-compatible schema and a handler
that receives a shared ToolContext. The context carries per-session state: the
read ledger behind changed-since-read checks (`reads`) and search
deduplication.
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import inspect
import json
import math
import os
import secrets
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .. import board_watch, jail as _jail, paths as _paths, turn_settings as _turn_settings
from ..media import IMAGE_RESULT_PREFIX
from ..text_bytes import byte_size
from . import reads as _reads
from .presentation import Presentation
from .reads import ReadLedger

if TYPE_CHECKING:
    from ..config import Config
    from ..context_budget import TokenState
    from ..skills import SkillCatalog
    from .registry import ToolRegistry


Handler = Callable[..., Any]

# What the running call's tool hands the screen beside its result (`view`).
_VIEW: contextvars.ContextVar[dict | None] = contextvars.ContextVar("js_tool_call_view", default=None)


def _enter(*values: tuple[contextvars.ContextVar, Any]) -> list[contextvars.Token]:
    return [variable.set(value) for variable, value in values]


def leave_call(tokens: list[contextvars.Token]) -> None:
    """End what `enter_call` began."""
    for token in reversed(tokens):
        token.var.reset(token)


def enter_call(call_id: str, registry: Any, observer: Any) -> list[contextvars.Token]:
    """`call_scope` and `registry_scope` for the model's call ``call_id``, until `leave_call`."""
    return _enter((_reads.CALL_ID, call_id), (_reads.FOR_MODEL, True), (_VIEW, {}),
                  (_REGISTRY, registry), (_OBSERVER, observer))


@contextmanager
def call_scope(call_id: str, *, for_model: bool = True):
    """Run the body as tool call ``call_id``. ``for_model`` is False when the
    result goes to code rather than to the model's history."""
    tokens = _enter((_reads.CALL_ID, call_id), (_reads.FOR_MODEL, for_model), (_VIEW, {}))
    try:
        yield
    finally:
        leave_call(tokens)


def view(**fields: Any) -> None:
    """Hand the screen structured fields that describe the running call's
    result (a path, the text before and after, line numbers, an exit code),
    beside the text the model gets. Outside a `call_scope` it does nothing."""
    holder = _VIEW.get()
    if holder is not None:
        holder.update(fields)


def call_view() -> dict | None:
    """What the running call's tool handed the screen with `view`, or None."""
    holder = _VIEW.get()
    return dict(holder) if holder else None


# The registry the running tool call was dispatched through: a kernel cell
# reaches exactly the tools, and the argument bans, of the agent that ran it.
_REGISTRY: contextvars.ContextVar[Any] = contextvars.ContextVar("js_tool_registry", default=None)
# What the dispatcher of the running call wants told about calls made on its
# behalf (a kernel cell's): the runtime traces and logs them with it.
_OBSERVER: contextvars.ContextVar[Any] = contextvars.ContextVar("js_tool_observer", default=None)


@contextmanager
def registry_scope(registry: Any, observer: Any = None):
    """Run the body as a call dispatched through ``registry``; ``observer``
    is told about the tool calls made on the body's behalf."""
    tokens = _enter((_REGISTRY, registry), (_OBSERVER, observer))
    try:
        yield
    finally:
        leave_call(tokens)


def current_registry() -> Any:
    """The registry the running tool call was dispatched through, or None."""
    return _REGISTRY.get()


def current_observer() -> Any:
    """The observer the running tool call was dispatched with, or None."""
    return _OBSERVER.get()


def call_is_read_only(tool: Tool, args: dict[str, Any]) -> bool:
    """True when calling ``tool`` with ``args`` writes nothing."""
    if tool.read_only:
        return True
    if tool.read_only_when is None:
        return False
    try:
        return bool(tool.read_only_when(args))
    except Exception:  # noqa: BLE001 - odd arguments make the call exclusive
        return False


class Output(str):
    """A tool result that is the content the tool was asked for, such as a
    file's text. A caller that tells a failure by its ERROR prefix treats an
    Output as a value even when the content itself starts with ERROR."""


class Stored(str):
    """A text that a file holds too: ``again`` reads it from there, so what
    shows it later need not keep it."""

    again: Callable[[], str]


def changed(text: str, change: Callable[[str], str]) -> str:
    """``change`` made to ``text``, and to what a `Stored` one reads again."""
    if not isinstance(text, Stored):
        return change(text)
    again, new = text.again, Stored(change(text))
    new.again = lambda: change(again())
    return new


class Page(Output):
    """A read's result: a part of a file, and the line that says where the
    rest is. In less room than it takes it is cut by ``within``, which has
    that line name where to go on, and by nothing else. ``page`` is a
    `pi_text.Page`; ``lead`` and ``tail`` are what js says before and after
    it."""

    def __new__(cls, page: Any, lead: str = "", tail: str = "") -> Page:
        made = super().__new__(cls, f"{lead}{page}{tail}")
        made.page, made.lead, made.tail = page, lead, tail
        return made

    def within(self, most: int) -> Page:
        return Page(self.page.within(most - byte_size(self.lead) - byte_size(self.tail)), self.lead, self.tail)

    def each(self, change: Callable[[str], str]) -> Page:
        """``change`` made to the text of its parts."""
        return Page(self.page.each(change), change(self.lead), change(self.tail))


def is_image_marker(result: Any) -> bool:
    """Whether ``result`` stands for an image js read. A file's own text that
    starts like one is a `Page`."""
    return isinstance(result, str) and result.startswith(IMAGE_RESULT_PREFIX) and not isinstance(result, Page)


@dataclass(frozen=True)
class ToolOutput:
    """A tool's result in two parts: ``model``, what the model receives, cut
    to its limits, and ``whole``, everything the call produced, which is what
    the operator sees on the screen, on stdout and in the transcript. A tool
    returns one when it cuts its own result for the model; any other result
    is both at once (`as_output`). With ``told`` hooks and `--json` get
    ``whole`` too, as for the diff of an edit."""

    model: Any
    whole: Any = None
    told: bool = False

    def shown(self) -> Any:
        """What the operator sees: ``whole``, or ``model`` when nothing was cut."""
        return self.model if self.whole is None else self.whole

    def each(self, change: Callable[[Any], Any]) -> ToolOutput:
        """``change`` made to both parts, as a jail path rewrite or a notice is."""
        return ToolOutput(change(self.model), None if self.whole is None else change(self.whole), self.told)


def as_output(result: Any) -> ToolOutput:
    """``result`` as a `ToolOutput`."""
    return result if isinstance(result, ToolOutput) else ToolOutput(result)


class CancelledWithResult(asyncio.CancelledError):
    """An async tool call cancelled after it had already done what it was
    asked, raised in place of the CancelledError that cancelled it. It is a
    cancellation everywhere; the dispatcher also records ``result``, what the
    call did, as the call's result, so the model reads it beside the batch's
    other results. ``record`` is set by the dispatcher: the call's arguments
    and the result as the model gets it."""

    def __init__(self, result: Any) -> None:
        super().__init__()
        self.result = result
        self.record: tuple[dict, Any] | None = None


def each_part(result: Any, change: Callable[[Any], Any]) -> Any:
    """``change`` made to ``result``, or to both parts of a `ToolOutput`."""
    return result.each(change) if isinstance(result, ToolOutput) else change(result)


def for_model(result: Any) -> Any:
    """What the model receives of ``result``: a `ToolOutput`'s ``model``."""
    return result.model if isinstance(result, ToolOutput) else result


@dataclass(frozen=True)
class ToolResult:
    """A provider-facing mixed tool result plus a safe persistence descriptor."""

    blocks: list[dict[str, Any]]
    is_error: bool = False

    @classmethod
    def text(cls, text: str, *, is_error: bool = False) -> ToolResult:
        return cls([{"type": "text", "text": text}], is_error=is_error)

    def dehydrated(self) -> str:
        lines: list[str] = []
        for block in self.blocks:
            kind = str(block.get("type", "unknown"))
            if kind == "text":
                lines.append(str(block.get("text", "")))
            elif kind in {"image", "audio"}:
                lines.append(f"[{kind} {block.get('mimeType', 'application/octet-stream')} omitted from history]")
            elif kind == "resource_link":
                lines.append(f"[resource link {block.get('name', '')}: {block.get('uri', '')}]")
            elif kind == "resource":
                resource = block.get("resource")
                if isinstance(resource, dict):
                    uri = resource.get("uri", "")
                    text = resource.get("text")
                    lines.append(f'[embedded resource {uri}]' + (f'\n{text}' if isinstance(text, str) else ' [binary omitted]'))
            elif kind == "structured":
                lines.append(compact_json(block.get("value")))
            else:
                lines.append(f'[{kind} content omitted from history]')
        value = "\n".join(lines)
        return f"ERROR: {value}" if self.is_error and not value.startswith("ERROR") else value


@dataclass(frozen=True)
class CatalogEntry:
    """Compact metadata for one discoverable turn-scoped capability."""

    id: str
    name: str
    description: str
    kind: str
    source: str
    loadable: bool = True
    # What discovery ranks on but never shows: the full description, and the
    # schema, for its property names and descriptions.
    search_text: str = ""
    schema: Any = field(default=None, repr=False, compare=False)


@dataclass(frozen=True)
class Tool:
    """OpenAI-compatible tool declaration plus Python handler."""

    name: str
    description: str
    handler: Handler
    params: dict[str, dict]
    required: tuple[str, ...] = ()
    aliases: tuple[str, ...] = ()
    input_schema: dict[str, Any] | None = None
    # True when the tool writes nothing: no files, no processes, no remote
    # state. It defines the intrinsic `tag:read_only` of tools.yaml.
    read_only: bool = False
    # For a tool that writes only under some arguments: True when a call with
    # these arguments writes nothing. `tag:read_only` does not match such a
    # tool; dispatch runs its read-only calls beside other read-only calls.
    read_only_when: Callable[[dict[str, Any]], bool] | None = None
    # The handler that does what the tool can without writing anything, for a
    # tool no arguments tell that of (`reading`).
    read_only_handler: Handler | None = None
    # Catalog label shown by tool_discovery (fs, shell, search, agent, ...).
    source: str = "native"
    # Maps the arguments a model sent to the ones the schema declares, before
    # schema coercion and validation; it returns a new dict and leaves its
    # input as it was. None when the tool takes its arguments as sent.
    prepare_args: Callable[[dict[str, Any]], dict[str, Any]] | None = None
    # How the screen shows its calls and results.
    presentation: Presentation = Presentation()

    @functools.cached_property
    def takes(self) -> tuple[frozenset[str], bool]:
        """The parameter names of `handler`, and whether it takes any others."""
        parameters = inspect.signature(self.handler).parameters
        return frozenset(parameters), any(p.kind is p.VAR_KEYWORD for p in parameters.values())

    @functools.cached_property
    def schema_json(self) -> str:
        """The schema of its arguments as JSON, the keys sorted."""
        return json.dumps(self.openai_spec()["function"]["parameters"], sort_keys=True)

    def reading(self) -> Tool | None:
        """This tool as an agent with `read_only: true` has it, None when it
        cannot run without writing: one that writes only under some arguments
        refuses them."""
        if self.read_only:
            return self
        handler = self.read_only_handler
        if handler is None and self.read_only_when is not None:
            @functools.wraps(self.handler)
            def handler(**args: Any) -> Any:
                if self.read_only_when(args):
                    return self.handler(**args)
                return f"ERROR: this agent changes nothing, and this call of {self.name} would"
        return None if handler is None else replace(self, handler=handler, read_only=True)

    def openai_spec(self) -> dict:
        parameters = self.input_schema if self.input_schema is not None else {
            "type": "object",
            "properties": self.params,
            "required": list(self.required),
            "additionalProperties": False,
        }
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": parameters,
            },
        }


@dataclass
class TurnStatus:
    """What the running turn is doing right now, for the REPL status bar.

    The runtime writes it; the bar reads it on each repaint. A read may land
    between two writes from another thread, so every field is a plain value and
    no reader relies on two fields agreeing.
    """

    output_tokens: int = 0       # this turn so far, reasoning included
    tool: str = ""               # registry name of the executing tool; "" when none
    tool_extra: int = 0          # parallel siblings of `tool` in the same batch
    tool_started: float = 0.0    # time.monotonic() when the batch started
    compacting: bool = False
    waiting_since: float = 0.0   # time.monotonic() when the request waiting for its first byte was sent; 0 when none
    retry: int = 0               # the retry being waited for; 0 when none
    retry_of: int = 0            # the retries the budget allows
    retry_at: float = 0.0        # time.monotonic() when that retry is sent
    tools_stopped: float = float("-inf")   # time.monotonic() when the owner last stopped this turn's tools
    _settled: int = field(default=0, repr=False)     # tokens of the finished calls
    _chars: int = field(default=0, repr=False)       # streamed chars of this call

    def first_byte_wait(self, since: float) -> None:
        """A model request went out at `since` and waits for its first byte."""
        self.waiting_since = since

    def first_byte_done(self) -> None:
        self.waiting_since = 0.0

    def stream(self, text: str) -> None:
        """A reasoning or text chunk arrived: estimate at four chars a token."""
        self._chars += len(text)
        self.output_tokens = self._settled + self._chars // 4

    def settle(self, output_tokens: int) -> None:
        """The call ended: replace this call's estimate with the provider's count."""
        self._settled += output_tokens if output_tokens > 0 else self._chars // 4
        self._chars = 0
        self.output_tokens = self._settled

    def tool_begin(self, names: list[str]) -> None:
        self.tool_started = time.monotonic()
        self.tool_extra = max(0, len(names) - 1)
        self.tool = names[0] if names else ""

    def tool_end(self) -> None:
        self.tool = ""
        self.tool_extra = 0
        self.tool_started = 0.0

    def retry_wait(self, n: int, of: int, delay: float) -> None:
        self.retry_at = time.monotonic() + delay
        self.retry_of = of
        self.retry = n

    def retry_done(self) -> None:
        self.retry = 0
        self.retry_of = 0
        self.retry_at = 0.0

    def reset(self) -> None:
        for name, spec in self.__dataclass_fields__.items():
            setattr(self, name, spec.default)


class OwnedTasks:
    """The jobs one task owner started (`task_jobs`), oldest first: shared by
    the shallow copies of its context, gone with the last of them."""

    def __init__(self) -> None:
        self.jobs: list[Any] = []


# What a call whose wait a message cut short says.
MESSAGE_CAME = ("A message came for you while you waited; it follows this result. "
                "Answer it, then wait again or carry on.")
# Seconds a wait lasts at most when it begins with a message waiting: a short
# command still ends in its call.
MESSAGE_WAIT_S = 2.0


class StopScope:
    """The tool calls running on one context, ``batch`` the task that runs
    them, and how to stop them: a worker thread cannot be cancelled, so a
    cancelled batch ends what its calls are blocked on, and each call returns
    by itself.

    A message for the turn (`message_waits`) reaches the model once the batch
    is over, so it ends the waits that can hand over what still runs (`wake`).
    ``cut`` is how to stop what those left running: it is the turn's still,
    and is stopped with it."""

    def __init__(self) -> None:
        self.batch: asyncio.Task | None = None
        self.message_waits: Callable[[], bool] = lambda: False
        self.message_came = MESSAGE_CAME
        self.cut: list[Callable[[], Any]] = []
        self._waits: list[tuple[Callable[[], Any], Any, Callable[[], Any] | None]] = []
        self._stopped = False
        self._lock = threading.Lock()

    def stop(self) -> None:
        """End every wait there is, and each begun until `rearm` as it begins."""
        with self._lock:
            self._stopped = True
            waits = list(self._waits)
        for stop, _what, _wake in waits:
            stop()

    def wake(self) -> None:
        """A message waits for the turn: end every wait that can be left."""
        with self._lock:
            waits = list(self._waits)
        for _stop, _what, wake in waits:
            if wake is not None:
                wake()

    def rearm(self) -> None:
        """The cancelled calls have returned: waits begin as usual again."""
        self._stopped = False

    @contextmanager
    def stoppable(self, stop: Callable[[], Any], what: Any = None,
                  wake: Callable[[], Any] | None = None) -> Iterator[None]:
        """`ToolContext.stoppable`; ``what`` is listed by `waiting_on`."""
        wait = (stop, what, wake)
        with self._lock:
            self._waits.append(wait)
            stopped = self._stopped
        try:
            if stopped:
                stop()
            yield
        finally:
            with self._lock:
                self._waits.remove(wait)

    def waiting_on(self) -> list[Any]:
        """The ``what`` of each wait there is, oldest first."""
        with self._lock:
            return [what for _stop, what, _wake in self._waits]


@dataclass
class ToolContext(_turn_settings.ContextSettings):
    """Mutable state shared across tool calls in a js process. The per-turn
    settings are fields of the ``ContextSettings`` base, one per ``on_context``
    row of ``js.turn_settings.TURN_SETTINGS``."""

    cwd: Path = field(default_factory=Path.cwd)
    vision_enabled: bool = False
    model: str = ""                       # model id, for toolbox revision provenance
    kernel: Any = None                    # its Python kernel (js.toolkit.kernel), once a cell ran
    # Runs one subagent in place of `subagents._run_one_task_async`, here and below; None is that.
    subagent_worker: Any = field(default=None, repr=False)
    skill_catalog: SkillCatalog | None = field(default=None, repr=False)
    # This agent's seat on the bus (js.swarm.Agent, js.board): the main
    # agent's, a subagent's, a swarm agent's. None until one is given.
    seat: Any = field(default=None, repr=False)
    # The `on` table whose tool_call handlers vet the calls of subagents started
    # through this context; set by the turn that runs with it.
    tool_call_hooks: Any = field(default=None, repr=False)
    # The approval (js.events.Approval) that holds the calls of this turn, of
    # the subagents it starts and of its kernel cells; None runs every call.
    tool_approval: Any = field(default=None, repr=False)
    # The turn's Config with the model, provider and effort the turn runs on;
    # None until a turn sets it. Subagents started here build theirs from it.
    config: Config | None = field(default=None, repr=False)
    # The Config the chat goes on with after its turn moved to the next entry
    # of its role; None while it is on the one it started with.
    moved_to: Config | None = field(default=None, repr=False)
    # The entries of roles this chat and its subagents, which share the set,
    # have been told were passed over (`model_roles.news`).
    passed_told: set[tuple] = field(default_factory=set, repr=False)
    # The registry the turn dispatches through; None until a turn sets it.
    tool_registry: ToolRegistry | None = field(default=None, repr=False)
    # The names of the only tools a turn on this context, or on a subagent's
    # context started from it, may have, and no MCP servers; None is no ceiling.
    tool_ceiling: frozenset[str] | None = None
    agent_id: str = ""
    task_depth: int = 0                   # subagent nesting: 0 on the main turn, parent's + 1 on a child
    # The context size the turn last measured, in tokens.
    context_tokens: int = 0
    tokens_until_compaction: int | None = None
    compacted_during_turn: bool = False
    # Token accounting kept across the turns of this context; the runtime
    # creates it on the first turn.
    context_budget_state: TokenState | None = field(default=None, repr=False)
    # What the model has seen of each file; a subagent's context has its own.
    reads: ReadLedger = field(default_factory=ReadLedger, repr=False)
    # The directory of the chat this context works for; None for a run that
    # saves no chat.
    chat_dir: Path | None = None
    search_cache: dict[str, str] = field(default_factory=dict)
    terminal_sessions: dict[str, Any] = field(default_factory=dict)
    last_prompt_tokens: int = 0
    last_cached_tokens: int = 0
    last_output_tokens: int = 0
    last_incomplete_reason: str | None = None
    # Wall-clock time the last main-conversation response finished; None
    # until one has. Compaction reads it as the age of the prompt cache.
    last_request_at: float | None = None
    # Cache-read tokens of the last response and the model that served it:
    # the baseline the next comparable response is measured against. None
    # after a deliberate history rewrite.
    cache_read_baseline: int | None = None
    cache_read_model: str = ""
    # The last main-conversation request as it went out
    # (js.cache_keepalive.CachedRequest), which the idle keepalive resends;
    # None before the first and after a history rewrite.
    cached_request: Any = field(default=None, repr=False)
    # Automatic summaries that failed in a row; COMPACTION_FAILURES_MAX
    # of them pause automatic compaction until a summary succeeds.
    summary_failures: int = 0
    turn_status: TurnStatus = field(default_factory=TurnStatus)
    net_label: str = ""                   # "Subagent N" on a fan-out child; "" on the main turn
    # The sessions above a `task` worker, nearest first: its model calls are
    # charged to each of them as well as to its own (js.usage). An unsaved
    # session above a worker appears as its in-memory key (usage.session_key).
    usage_chain: tuple[Path | str, ...] = ()
    # Names this context as the owner of the background tasks it starts; only
    # the owner can poll, wait on or kill them.
    task_owner: str = field(default_factory=lambda: secrets.token_hex(8), repr=False)
    # By agent, the tools an unsaved (-n) session loaded and the list it sends (js.turn_surface).
    unsaved_surfaces: dict[str, dict] = field(default_factory=dict, repr=False)
    tasks: OwnedTasks = field(default_factory=OwnedTasks, repr=False, compare=False, kw_only=True)
    # The subagent (`task_jobs.Worker`) whose turns run on this context; the
    # tasks they start hang under it in the tree. None on the main agent.
    task_worker: Any = field(default=None, repr=False)
    # True where something hands this context the result of a task it left
    # running (the REPL's main agent, a `-p` run with SUBAGENT_WAKE on): its
    # task calls return handles at once unless told to wait.
    delivers_task_results: bool = False
    # What a cancelled turn on this context calls to end its calls' waits.
    stops: StopScope = field(default_factory=StopScope, init=False, repr=False, compare=False)

    def __copy__(self) -> ToolContext:
        """A copy runs calls of its own, which this context's cancel leaves alone."""
        copied = object.__new__(type(self))
        copied.__dict__.update(self.__dict__, stops=StopScope())
        return copied

    def stoppable(self, stop: Callable[[], Any], what: Any = None,
                  wake: Callable[[], Any] | None = None) -> AbstractContextManager[None]:
        """Around a blocking wait of a tool call: ``stop`` ends it, called from
        another thread when the turn is cancelled, at once when it already was.
        ``wake`` ends it too, what it waited on going on, when a message comes
        for the turn."""
        return self.stops.stoppable(stop, what, wake)

    def stop_tools(self, again_s: float) -> bool:
        """Stop the running tool calls, not their turn. False when none runs,
        when they are being stopped already, and when the turn had some
        stopped less than ``again_s`` seconds ago."""
        batch, now = self.stops.batch, time.monotonic()
        if batch is None or batch.done() or batch.cancelling() or now - self.turn_status.tools_stopped < again_s:
            return False
        self.turn_status.tools_stopped = now
        return batch.cancel()

    def asked(self, call: dict) -> dict:
        """``call`` as an approval is asked for it: with the handle of the
        subagent that makes it, when one does."""
        return call if self.task_worker is None else {**call, "worker": self.task_worker.handle}

    def resolve_path(self, raw: str | os.PathLike[str], *, write: bool = False,
                     follow: bool = True) -> Path:
        """``raw`` as an absolute host path, symlinks resolved (all but the last
        component when ``follow`` is false). Under `js -C` it raises JailError
        for a path the jail does not show, or shows read-only when ``write``."""
        path = Path(os.path.expanduser(str(raw)))
        if not path.is_absolute():
            path = self.cwd / path
        jail = _jail.active()
        if jail is not None:
            jail.guard(self.cwd)
            return jail.confine(path, write=write, follow=follow, setting=self.jail_bind,
                                hide=self.jail_hide)
        if not follow:
            return Path(os.path.abspath(path))
        return path.resolve()

    def attach_chat(self, session_file: Path) -> None:
        """Work for the chat of ``session_file``: its read ledger and its
        spilled tool results are kept in the chat's directory. A session that
        is not saved (`/dev/null`) has none."""
        session = os.path.realpath(os.path.expanduser(session_file))
        chat = None if session == os.path.realpath(os.devnull) else Path(session).parent
        previous, self.chat_dir = self.chat_dir, chat
        if chat == previous:
            return
        # Reads made before the context had a session carry into its first one.
        if previous is not None:
            self.reads.clear()
        self.reads.persist_to(None if chat is None else chat / _paths.READS_FILE)
        if chat is not None:
            _jail.share_results(_paths.tool_results_dir(chat))

    @property
    def tool_results_dir(self) -> Path:
        """Where a result too large to inline is spilled (`paths.tool_results_dir`):
        the chat's `tool-results/`, else under the scratch directory as a
        jailed command sees it (`jail.scratch_dir`)."""
        if self.chat_dir is None:
            return _jail.scratch_dir() / _paths.TOOL_RESULTS_DIR
        return _paths.tool_results_dir(self.chat_dir)

    def rest(self) -> None:
        """Its chat may have no further turn: what only the next one would use is let go."""
        self.cached_request = self.context_budget_state = None
        self.search_cache.clear()
        self.reads.rest()

    def invalidate_search_cache(self) -> None:
        """Drop memoized fs_search results after anything may have changed the tree.

        A `fs_search` entry is keyed on the search arguments plus the root's
        `(mtime_ns, size, inode)` when the root is a regular file; a directory
        root is not memoized at all, because a directory's own stat does not move
        when a nested file changes. Without invalidation a model that edits a file and
        re-runs the same search gets the PRE-EDIT hit list back, labelled
        `[deduplicated repeated search]` — it looks like a confirmation that
        nothing changed. Every mutating fs tool funnels through `changed()`;
        `shell` clears it directly because a command can touch anything, and
        `task` clears it when a subagent returns for the same reason."""
        self.search_cache.clear()

    def changed(self, path: Path) -> None:
        """A tool is about to change ``path``: memoized searches go stale."""
        self.invalidate_search_cache()
        # A subagent's change outside its folder goes on its board.
        board_watch.noted(self, path)


def coerce_value(value: Any, schema_type: str | None) -> Any:
    """What passes the schema and still must not reach a handler: nan and
    infinity, and 2.0 for an integer. Strings are `tool_args.coerce_to_schema`'s."""
    if schema_type not in ("integer", "number") or not isinstance(value, float):
        return value
    if not math.isfinite(value):
        raise ValueError(f"{schema_type} argument must be finite")
    if schema_type == "number":
        return value
    if not value.is_integer():
        raise ValueError("integer argument must be a whole number")
    return int(value)


def call_tool(tool: Tool, args: dict[str, Any], context: ToolContext) -> Any:
    """Filter/coerce model args and invoke a tool handler."""

    known, has_var_kwargs = tool.takes
    # Full-schema **kwargs handlers carry model arguments, including a
    # "context" key admitted by patternProperties or additionalProperties.
    # An explicitly named context parameter remains the injection slot unless
    # it is also a declared model-facing property.
    declares_context = "context" in tool.params or (
        tool.input_schema is not None and has_var_kwargs and "context" not in known
    )
    filtered: dict[str, Any] = {}
    for key, value in args.items():
        if key not in known and not has_var_kwargs:
            continue
        if key == "context" and not declares_context:
            continue
        schema_type = tool.params.get(key, {}).get("type")
        try:
            filtered[key] = coerce_value(value, schema_type)
        except ValueError as exc:
            return f"ERROR: invalid argument {key!r}: {exc}"
    if "context" in known and not declares_context:
        filtered["context"] = context
    try:
        result = tool.handler(**filtered)
    except _jail.JailError as exc:
        return _jail.Refusal(f"ERROR: {exc}")
    return each_part(result, _as_jail_shows)


def _as_jail_shows(result: Any) -> Any:
    """``result`` with host paths into the jail's /tmp and ~/.js/tmp named as
    the jail shows them. The path field of an image marker stays the host
    path: the model client reads the image from it. An `Output` stays one."""
    if _jail.active() is None or not isinstance(result, str) or isinstance(result, _jail.Refusal):
        return result
    if isinstance(result, Page):
        return result.each(_jail.shown)
    if is_image_marker(result):
        prefix, host, rest = (result.split("\t", 2) + ["", ""])[:3]
        shown = f"{prefix}\t{host}\t{_jail.shown(rest)}"
    else:
        shown = changed(result, _jail.shown)
    if shown == result:
        return result
    return Output(shown) if isinstance(result, Output) else shown


async def call_tool_async(tool: Tool, args: dict[str, Any], context: ToolContext) -> Any:
    """Invoke either a native sync handler or a cancelable async handler."""
    result = call_tool(tool, args, context)
    return each_part(await result, _as_jail_shows) if inspect.isawaitable(result) else result


def compact_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def sorted_json(value: Any) -> str:
    """The text two equal JSON values share, whatever the order of their keys."""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
