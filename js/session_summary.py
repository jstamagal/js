"""The session summary: what one run of a chat did, in tool calls, time and
dollars, read from the chat's own records.

`/stats` and the REPL's exit print it as a box (`box_runs`); a `-p` run
under --debug ends with a few lines of the same numbers on stderr
(`run_runs`). Every glyph, word and layout of both is an /fset format and
every colour a COLOR_SUMMARY_* role, read each time they are drawn. Nothing else prints it: not a `-p` run without --debug, a
--json or headless run, or ACP.

A run is the records stamped at or after the time it started, so a
resumed chat is summed from this run on. The numbers come from the records
js already writes:

- Model usage: the `usage` records (`js.usage`), whose costs are the ones
  js charged at the time, opencode-go's time-of-day factor included. A
  subagent's call is charged to its own chat under ``agents/<name>-NN/`` and
  to every chat above it with the same record, so the calls a direct
  subagent's file holds are taken out of this chat's own rows and shown as
  subagent rows (a subagent's file includes the calls of the subagents it
  started).
- Cache savings: per priced call, what its cache reads would have cost at
  the input rate less what they cost (`usage.cache_savings`).
- API time: the ``seconds`` a `usage` record carries; a record written
  before js recorded it counts as not timed.
- Tool time: from each assistant message that called tools to the last of
  its results; parallel calls count once. A subagent the model waited on
  is in its `task` call's tool time.
- Tool calls: each result the chat got back, failed when
  `toolkit.outcome` reads it as an error. A subagent's are counted apart.
  The older messages a clearing saves again (`js.microcompact`) are neither
  calls nor tool time of the run it is in.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from collections import Counter
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import IO, Any

from . import (
    fset,
    messages as msgs,
    microcompact,
    model_metadata,
    paths,
    session_catalog,
    session_store,
    usage as usage_mod,
)
from .toolkit import outcome as _outcome
from .toolkit.tool_screen import outcome_of
from .usage_display import format_tokens


@dataclass
class ToolCount:
    calls: int = 0
    failed: int = 0

    @property
    def ok(self) -> int:
        return self.calls - self.failed

    @property
    def rate(self) -> float | None:
        return self.ok / self.calls if self.calls else None

    def add(self, other: ToolCount) -> None:
        self.calls += other.calls
        self.failed += other.failed


@dataclass
class ModelRow:
    """One model's calls, in this chat itself or in its subagents."""

    model: str
    subagent: bool
    tally: usage_mod.Tally = field(default_factory=usage_mod.Tally)
    savings: float = 0.0
    # It ran on the user's own hardware (`model_metadata.own_hardware`).
    local: bool = False


@dataclass
class Summary:
    chat: str
    resume: str | None = None
    # The chat has records from before this run.
    resumed: bool = False
    wall_s: float = 0.0
    tools: ToolCount = field(default_factory=ToolCount)
    subagent_tools: ToolCount = field(default_factory=ToolCount)
    # Subagent runs by agent.
    subagent_runs: Counter = field(default_factory=Counter)
    api_s: float = 0.0
    api_calls: int = 0
    api_untimed: int = 0
    tool_s: float = 0.0
    rows: list[ModelRow] = field(default_factory=list)

    @property
    def total(self) -> usage_mod.Tally:
        return usage_mod.Tally(**{f.name: sum(getattr(row.tally, f.name) for row in self.rows)
                                  for f in fields(usage_mod.Tally)})

    @property
    def savings(self) -> float:
        return sum(row.savings for row in self.rows)

    @property
    def unpriced_rows(self) -> int:
        """Rows with at least one call that has no price."""
        return sum(1 for row in self.rows if row.tally.unpriced_calls)

    @property
    def active_s(self) -> float | None:
        """API time and tool time; None when no API call was timed."""
        if self.api_calls and self.api_untimed == self.api_calls:
            return None
        return self.api_s + self.tool_s

    @property
    def all_tools(self) -> ToolCount:
        return ToolCount(self.tools.calls + self.subagent_tools.calls,
                         self.tools.failed + self.subagent_tools.failed)

    @property
    def empty(self) -> bool:
        return not self.rows and not self.tools.calls and not self.subagent_tools.calls


# --- reading the records ----------------------------------------------------------

_HEAD = re.compile(rb'\{"id":"[^"]*","parent":(?:null|"[^"]*"),"kind":"([^"]*)",(?:"version":\d+,)?"ts":(\d+(?:\.\d+)?),')
_OF_A_RUN = ("message", usage_mod.RECORD_KIND)


def _records(path: Path, since: float) -> tuple[bool, list[dict]]:
    """Whether the chat has messages or calls from before ``since``, and its
    records from the first one stamped since then on. Those ahead of it are
    told by the head of their line: a run in a long chat reads its own part.
    The messages a clearing saved again are not among them."""
    earlier, start = False, 0
    try:
        with open(path, "rb") as stream:
            for line in stream:
                if (head := _HEAD.match(line)) is None or (ts := float(head[2])) >= since:
                    break
                earlier = earlier or (ts > 0 and head[1].decode() in _OF_A_RUN)
                start += len(line)
            records = _first_saved(stream, start)
    except OSError:
        return False, []
    return earlier or any((_ts(r) or since) < since for r in records if r.get("kind") in _OF_A_RUN), records


def _first_saved(stream: IO[bytes], start: int) -> list[dict]:
    """The records from the byte ``start`` on, less the messages each clearing
    of old tool results saved again. Those are one write: the mark that takes
    them back, then the first result it cleared, then every message after it."""
    records: list[dict] = []
    while True:
        rolled_back = False
        for end, _, record in session_store.records(stream, start):
            if record is None:
                continue
            if rolled_back and _cleared(record):
                break
            records.append(record)
            rolled_back = str(record.get("marker")).startswith("rollback_to:")
        else:
            return records
        stream.seek(start := end)
        for line in stream:
            if (head := _HEAD.match(line)) is None or head[1] != b"message":
                break
            start += len(line)


def _cleared(record: dict) -> bool:
    message = record.get("message")
    return (isinstance(message, dict) and message.get("role") == "tool"
            and message.get("content") == microcompact.MICROCOMPACT_CLEARED_MESSAGE)


def _number(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _ts(record: dict) -> float | None:
    return _number(record.get("ts"))


def _call(raw: Any) -> usage_mod.CallUsage | None:
    if not isinstance(raw, dict) or not isinstance(raw.get("model"), str):
        return None
    provider = raw.get("provider")
    tokens = {name: int(_number(raw.get(name)) or 0) for name in usage_mod._TOKEN_FIELDS}
    return usage_mod.CallUsage(raw["model"], provider if isinstance(provider, str) else None,
                               cost=_number(raw.get("cost")), **tokens)


def _call_key(record: dict) -> tuple:
    return _ts(record), json.dumps(record.get("call"), sort_keys=True)


def _usage_records(records: list[dict], since: float) -> list[dict]:
    return [r for r in records if r.get("kind") == usage_mod.RECORD_KIND
            and r.get("version") == usage_mod.RECORD_VERSION and (_ts(r) or 0) >= since]


def _arguments(raw: Any) -> Any:
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            return None
    return raw


def _tools(records: list[dict], since: float) -> tuple[ToolCount, float]:
    """The tool calls of this run whose results came back, and their time:
    each batch from the assistant message that asked for it to its last
    result."""
    count = ToolCount()
    pending: dict[str, tuple[str, Any, list]] = {}
    batches: list[list] = []
    for record in records:
        message = record.get("message")
        if not isinstance(message, dict):
            continue
        role = message.get("role")
        if role == "assistant" and message.get("tool_calls") and (ts := _ts(record)) is not None and ts >= since:
            batch = [ts, None]
            batches.append(batch)
            for call in message.get("tool_calls") or []:
                if not isinstance(call, dict):
                    continue
                function = call.get("function") or {}
                pending[str(call.get("id"))] = str(function.get("name") or "?"), function.get("arguments"), batch
        elif role == "tool":
            entry = pending.pop(str(message.get("tool_call_id")), None)
            if entry is None:
                continue
            name, args, batch = entry
            content = message.get("content")
            text = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
            count.calls += 1
            try:
                # What a call was asked matters only to one that failed, whose exit may be an answer.
                failed = (outcome_of(name, text).state == _outcome.ERROR
                          and outcome_of(name, text, _arguments(args)).state == _outcome.ERROR)
            except Exception:  # noqa: BLE001 - an unreadable result counts as come back
                failed = False
            count.failed += failed
            if (ts := _ts(record)) is not None:
                batch[1] = ts if batch[1] is None else max(batch[1], ts)
    tool_s = sum(max(0.0, end - start) for start, end in batches if end is not None)
    return count, tool_s


def _local(provider: str | None) -> bool:
    try:
        return model_metadata.own_hardware(provider)
    except Exception:  # noqa: BLE001 - an unknown provider is not the user's own
        return False


def _add(rows: dict[tuple[str, bool], ModelRow], record: dict, subagent: bool) -> usage_mod.CallUsage | None:
    call = _call(record.get("call"))
    if call is None:
        return None
    row = rows.get((call.model, subagent))
    if row is None:
        row = rows[(call.model, subagent)] = ModelRow(call.model, subagent, local=_local(call.provider))
    row.tally.add(call)
    row.savings += usage_mod.cache_savings(call, _ts(record) or time.time())
    return call


def collect(session_file: Path, since: float, *, now: float | None = None,
            resume: str | None = None) -> Summary:
    """What the run of the chat in ``session_file`` that started at epoch
    ``since`` did, up to ``now``; ``resume`` is the command that reopens it."""
    session_file = Path(session_file)
    chat = session_store.chat_of(session_file)
    summary = Summary(chat=session_store.display_name(session_file), resume=resume,
                      wall_s=max(0.0, (time.time() if now is None else now) - since))
    summary.resumed, own = _records(session_file, since)
    summary.tools, summary.tool_s = _tools(own, since)
    rows: dict[tuple[str, bool], ModelRow] = {}
    subagent_calls: Counter = Counter()
    agents_dir = chat / paths.AGENTS_DIR
    # Every subagent below this chat, however deep, for its tool calls. A usage
    # record is in every chat above the call too, so only the direct ones count.
    for path in sorted(agents_dir.rglob(session_store.SESSION_FILE)):
        _, records = _records(path, since)
        if not any((_ts(r) or 0) >= since for r in records):
            continue
        summary.subagent_runs[session_catalog.last_agent(path) or path.parent.name] += 1
        summary.subagent_tools.add(_tools(records, since)[0])
        if path.parent.parent == agents_dir:
            for record in _usage_records(records, since):
                if _add(rows, record, subagent=True) is not None:
                    subagent_calls[_call_key(record)] += 1
    for record in _usage_records(own, since):
        key = _call_key(record)
        if subagent_calls[key]:
            subagent_calls[key] -= 1
            continue
        if _add(rows, record, subagent=False) is None:
            continue
        summary.api_calls += 1
        seconds = _number(record.get("seconds"))
        if seconds is not None:
            summary.api_s += seconds
        else:
            summary.api_untimed += 1
    summary.rows = sorted(rows.values(), key=lambda r: (r.subagent, -r.tally.cost, -r.tally.calls, r.model))
    return summary


# --- drawing ----------------------------------------------------------------------
#
# Every glyph, word and layout is a `js.messages` entry, so an /fset format;
# its colours are the COLOR_SUMMARY_* roles its format names (`%{NAME}`),
# read when it is drawn. A field is text, or the runs of another entry,
# which keep their own colours.

Field = str | list[fset.Run] | msgs.Said


def _runs(message: msgs.Message, **fields: Field) -> list[fset.Run]:
    values: list[fset.Word] = []
    for name, _spec, _conversion in message.fields():
        value = fields[name]
        if isinstance(value, msgs.Said):
            value = value.message.body_runs(**value.fields)
        values.append(value)
    return fset.runs(message.format(), fset.words(values))


def _counted(n: int, one: msgs.Message, many: msgs.Message, width: int = 0) -> msgs.Said:
    """``n`` things through the entry for one or for many, the count padded
    to ``width``."""
    return (one if n == 1 else many).said(count=f"{n:,}".rjust(width))


def _said_runs(said: msgs.Said, width: int = 0) -> list[fset.Run]:
    """A `said()` entry's runs, padded with spaces to ``width`` cells."""
    runs = said.message.body_runs(**said.fields)
    return [*runs, ("", " " * (width - len(fset.to_plain(runs))))]


def _money(value: float) -> str:
    if value >= 1:
        return f"${value:,.2f}"
    return f"${value:.2f}" if value >= 0.01 or value == 0 else f"${value:.4f}"


def _cost(tally: usage_mod.Tally) -> str:
    if not tally.priced:
        return msgs.SUMMARY_NO_PRICE.words()
    money = _money(tally.cost)
    return msgs.SUMMARY_PARTLY_PRICED.words(cost=money) if tally.unpriced_calls else money


def _percent(part: float, whole: float | None) -> str:
    return f"{part / whole:.0%}" if whole else "—"


def _rate(count: ToolCount) -> str:
    return "—" if count.rate is None else f"{count.rate:.1%}"


def _tag(row: ModelRow) -> str:
    tags = ((row.subagent, msgs.SUMMARY_TAG_SUBAGENTS), (row.local, msgs.SUMMARY_TAG_LOCAL))
    return " ".join(tag.words() for wanted, tag in tags if wanted)


def _bar(share: float) -> tuple[str, str]:
    """A row's cost bar, filled to ``share`` of the priciest row's: its
    filled cells and the rest. SUMMARY_BAR is the empty bar, its length
    the bar's width."""
    track = msgs.SUMMARY_BAR.words()
    width = len(track)
    full = max(0, min(width, int(share * width)))
    rest = track[full:]
    if rest and share * width - full > 0.5:
        rest = msgs.SUMMARY_BAR_HALF.words() + rest[1:]
    return msgs.SUMMARY_BAR_FILL.words() * full, rest


def _aligned(rows: list[ModelRow], one: msgs.Message, many: msgs.Message) -> list[tuple[ModelRow, dict[str, Field], msgs.Said]]:
    """Each row with the fields every table of models draws, padded so the
    columns line up, and its number of calls through ``one`` or ``many``."""
    tags, costs = [_tag(r) for r in rows], [_cost(r.tally) for r in rows]
    name_width = max((len(r.model) + 1 + len(tag) for r, tag in zip(rows, tags, strict=True)), default=0) + 1
    cost_width = max(map(len, costs), default=0)
    count_width = max((len(f"{r.tally.calls:,}") for r in rows), default=0)
    return [(row, {"model": row.model, "tag": tag, "pad": " " * (name_width - len(row.model) - 1 - len(tag)),
                   "cost": cost.rjust(cost_width)}, _counted(row.tally.calls, one, many, count_width))
            for row, tag, cost in zip(rows, tags, costs, strict=True)]


def _model_rows(summary: Summary) -> list[list[fset.Run]]:
    rows = _aligned(summary.rows, msgs.SUMMARY_REQS_ONE, msgs.SUMMARY_REQS_MANY)
    if not rows:
        return []
    reqs_width = max(len(reqs.words()) for _, _, reqs in rows)
    tokens = [[format_tokens(count) for count in (row.tally.input_tokens, row.tally.cache_read_tokens,
                                                  row.tally.output_tokens)] for row in summary.rows]
    widths = [max(map(len, column)) for column in zip(*tokens, strict=True)]
    priciest = max(row.tally.cost for row in summary.rows)
    out = []
    for (row, common, reqs), counts in zip(rows, tokens, strict=True):
        filled, unfilled = _bar(row.tally.cost / priciest if priciest > 0 else 0.0)
        input_tokens, cached, output_tokens = map(str.rjust, counts, widths)
        out.append(_runs(msgs.SUMMARY_MODEL, **common, filled=filled, unfilled=unfilled,
                         reqs=_said_runs(reqs, reqs_width), input=input_tokens, cached=cached, output=output_tokens))
    return out


def _total(summary: Summary) -> list[fset.Run]:
    total = summary.total
    unpriced: Field = (_runs(msgs.SUMMARY_UNPRICED, rows=_counted(summary.unpriced_rows, msgs.SUMMARY_ROWS_ONE,
                                                                  msgs.SUMMARY_ROWS_MANY))
                       if summary.unpriced_rows else "")
    if not total.priced:
        return _runs(msgs.SUMMARY_TOTAL_NO_PRICE, cost=msgs.SUMMARY_NO_PRICE.words(), unpriced=unpriced)
    without = total.cost + summary.savings
    return _runs(msgs.SUMMARY_TOTAL, cost=_money(total.cost), unpriced=unpriced, saved=_money(summary.savings),
                 share=_percent(summary.savings, without), without=_money(without))


def box_runs(summary: Summary) -> list[list[fset.Run]]:
    """The box, line by line, as runs."""
    tools = summary.tools
    active = summary.active_s
    head = [_runs(msgs.SUMMARY_CHAT, chat=summary.chat)]
    if summary.resume:
        head.append(_runs(msgs.SUMMARY_RESUME, command=summary.resume))
    head.append(_runs(msgs.SUMMARY_WALL, wall=msgs.duration(summary.wall_s),
                      active="—" if active is None else msgs.duration(active),
                      api=_percent(summary.api_s, active) if active is not None else "—",
                      tools=_percent(summary.tool_s, active) if active is not None else "—"))
    head.append(_runs(msgs.SUMMARY_TOOLS, calls=_counted(tools.calls, msgs.SUMMARY_CALLS_ONE, msgs.SUMMARY_CALLS_MANY),
                      ok=f"{tools.ok:,}",
                      failed=f"{tools.failed:,}", rate=_rate(tools)))
    if summary.subagent_runs:
        sub = summary.subagent_tools
        head.append(_runs(msgs.SUMMARY_SUBAGENTS,
                          runs=_counted(sum(summary.subagent_runs.values()), msgs.SUMMARY_RUNS_ONE,
                                        msgs.SUMMARY_RUNS_MANY),
                          calls=_counted(sub.calls, msgs.SUMMARY_CALLS_ONE, msgs.SUMMARY_CALLS_MANY),
                          ok=f"{sub.ok:,}", failed=f"{sub.failed:,}", rate=_rate(sub)))
    head.append([])
    models = [*_model_rows(summary), [], _total(summary)]
    edge = msgs.SUMMARY_EDGE.said()
    fade = [word for word in fset.words([msgs.SUMMARY_EDGE_FADE.body_runs()]) if word]
    out = [msgs.SUMMARY_TOP.body_runs()]
    out += [_runs(msgs.SUMMARY_LINE, edge=edge, text=line) for line in head]
    out.append(msgs.SUMMARY_DIVIDER.body_runs())
    fade_from = len(models) - len(fade)
    for index, line in enumerate(models):
        line_edge: Field = fade[index - fade_from] if index >= fade_from else edge
        out.append(_runs(msgs.SUMMARY_LINE, edge=line_edge, text=line))
    out.append(msgs.SUMMARY_BOTTOM.body_runs())
    return out


def _drawn(runs: list[fset.Run], stream: Any) -> str:
    """Runs as ``stream`` takes them: coloured on a terminal with colour on."""
    return fset.to_ansi(runs) if msgs.is_terminal(stream) and fset.colour_on() else fset.to_plain(runs)


def print_box(session_file: Path | None, since: float, *, resume: str | None = None,
              only_if_used: bool = False) -> bool:
    """Print the box of the run of ``session_file`` since ``since`` to
    stdout. A session that is not saved has no records: it says so and that
    its totals follow, which `/stats` prints next, or with ``only_if_used``
    prints nothing, as it does for a run with no model
    call and no tool call. Whether the box was printed."""
    if session_file is None or str(session_file) in ("", os.devnull):
        if not only_if_used:
            msgs.say(msgs.SUMMARY_NOT_SAVED)
        return False
    summary = collect(Path(session_file), since, resume=resume)
    if summary.empty:
        if not only_if_used:
            msgs.say(msgs.SUMMARY_NOTHING)
        return False
    for line in box_runs(summary):
        print(_drawn(line, sys.stdout))
    sys.stdout.flush()
    return True


# --- the -p --debug lines ----------------------------------------------------------

def run_runs(summary: Summary) -> list[list[fset.Run]]:
    """A `-p` run's end under --debug: the totals, then one line per model."""
    tools = summary.all_tools
    total = summary.total
    prefix = msgs.RUN_PREFIX.said()
    common: dict[str, Field] = {
        "prefix": prefix, "wall": msgs.duration(summary.wall_s),
        "calls": _counted(tools.calls, msgs.RUN_TOOL_CALLS_ONE, msgs.RUN_TOOL_CALLS_MANY),
        "ok": f"{tools.ok:,}", "failed": f"{tools.failed:,}"}
    unpriced_models = len({r.model for r in summary.rows if r.tally.unpriced_calls})
    if not total.priced:
        lines = [_runs(msgs.RUN_DONE_NO_PRICE, **common)]
    elif unpriced_models:
        lines = [_runs(msgs.RUN_DONE_PARTLY_PRICED, **common, cost=_money(total.cost),
                       saved=_money(summary.savings),
                       models=_counted(unpriced_models, msgs.RUN_MODELS_ONE, msgs.RUN_MODELS_MANY))]
    else:
        lines = [_runs(msgs.RUN_DONE, **common, cost=_money(total.cost), saved=_money(summary.savings))]
    lines += [_runs(msgs.RUN_DONE_MODEL, prefix=prefix, calls=calls, **fields)
              for _, fields, calls in _aligned(summary.rows, msgs.RUN_CALLS_ONE, msgs.RUN_CALLS_MANY)]
    return lines


def print_run_lines(session_file: Path | None, since: float) -> None:
    """A `-p --debug` run's end on stderr: nothing for a session that is not
    saved or a run with no model call and no tool call."""
    if session_file is None or str(session_file) in ("", os.devnull) or not since:
        return
    summary = collect(Path(session_file), since)
    if summary.empty:
        return
    for line in run_runs(summary):
        print(_drawn(line, sys.stderr), file=sys.stderr)
    sys.stderr.flush()
