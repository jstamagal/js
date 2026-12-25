"""Token and dollar totals per session.

Every model call a session makes is charged to it: the turn's own calls, the
compaction calls made for it, and the calls of the `task` workers it started
(`ToolContext.usage_chain` names the sessions above a worker). A call adds its
input, output, cache-read, cache-write and reasoning tokens, and its cost when
the models.dev catalog prices the model (`model_metadata.model_prices`),
times the factor opencode-go charges at the call's UTC time when the call
went through it (`opencode_go_prices`: DeepSeek's peak hours cost x2). A
call on an unpriced model adds tokens only and counts as unpriced.

`input_tokens` is every prompt token of the call, cache reads and writes
included, whichever provider it went to (`context_budget.usage_from_provider`).
Tokens nobody reported are None, and so is a tally of only those. A reply
that was stopped or broke off has none, or on Anthropic's wire the prompt's
and their price; either way it counts as unpriced.

Each charge appends a `usage` record to the session file: the call, the
session's totals after it and, when the caller timed it, the call's
``seconds`` (the session summary's API time). A `usage` record is not on the conversation path
(`session_store.on_path`) and replay skips it. A resumed session starts from
the totals of its last `usage` record.
"""

from __future__ import annotations

import contextvars
import json
import os
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from typing import Any

from . import context_budget, model_metadata, opencode_go_prices, output, session_store
from .usage_display import (
    format_dollars as format_dollars,
    format_tokens as format_tokens,
    status_text as status_text,
)

RECORD_KIND = "usage"
RECORD_VERSION = 1
_TOKEN_FIELDS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "reasoning_tokens")


@dataclass(frozen=True)
class CallUsage:
    """What one model call used and, when its model is priced, cost."""

    model: str
    provider: str | None
    input_tokens: int | None = 0
    output_tokens: int | None = 0
    cache_read_tokens: int | None = 0
    cache_write_tokens: int | None = 0
    reasoning_tokens: int | None = 0
    cost: float | None = None

    @property
    def unpriced(self) -> bool:
        """It has no price, or only that of its prompt."""
        return self.cost is None or self.partly_priced

    @property
    def partly_priced(self) -> bool:
        return bool(self.cost and self.input_tokens and self.output_tokens is None)

    def as_dict(self) -> dict[str, Any]:
        return dict(vars(self))


@dataclass
class Tally:
    calls: int = 0
    input_tokens: int | None = 0
    output_tokens: int | None = 0
    cache_read_tokens: int | None = 0
    cache_write_tokens: int | None = 0
    reasoning_tokens: int | None = 0
    cost: float = 0.0
    unpriced_calls: int = 0
    # Those of them whose prompt has a price.
    partly_priced_calls: int = 0

    def add(self, call: CallUsage) -> None:
        for name in _TOKEN_FIELDS:
            said, before = getattr(call, name), getattr(self, name) if self.calls else None
            setattr(self, name, before if said is None else (before or 0) + said)
        self.calls += 1
        self.unpriced_calls += call.unpriced
        self.partly_priced_calls += call.partly_priced
        self.cost += call.cost or 0.0

    @property
    def priced(self) -> bool:
        """Whether anything of it has a price."""
        return bool(self.cost) or self.calls > self.unpriced_calls

    def as_dict(self) -> dict[str, Any]:
        return {f.name: getattr(self, f.name) for f in fields(Tally)} | (
            {} if self.priced or not self.calls else {"cost": None})

    @classmethod
    def from_dict(cls, raw: Any) -> Tally:
        tally = cls()
        if not isinstance(raw, dict):
            return tally
        for f in fields(Tally):
            value = raw.get(f.name)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                setattr(tally, f.name, float(value) if f.name == "cost" else int(value))
            elif f.name in _TOKEN_FIELDS and f.name in raw:
                setattr(tally, f.name, None)
        return tally


@dataclass
class UsageTotals(Tally):
    """A session's totals, and the same totals split by model."""

    by_model: dict[str, Tally] = field(default_factory=dict)

    def add(self, call: CallUsage) -> None:
        super().add(call)
        self.by_model.setdefault(call.model, Tally()).add(call)

    def as_dict(self) -> dict[str, Any]:
        return {**super().as_dict(), "by_model": {name: t.as_dict() for name, t in self.by_model.items()}}

    @classmethod
    def from_dict(cls, raw: Any) -> UsageTotals:
        base = Tally.from_dict(raw)
        totals = cls(**vars(base))
        by_model = raw.get("by_model") if isinstance(raw, dict) else None
        if isinstance(by_model, dict):
            totals.by_model = {str(name): Tally.from_dict(t) for name, t in by_model.items()}
        return totals


def call_cost(tokens: dict[str, int], tiers: Iterable[Any] | None,
              long_writes: tuple[int, float] = (0, 0.0)) -> float | None:
    """Dollars for one call's `tokens` at the catalog `tiers` (dollars per
    million tokens, each for a prompt over its `min_context`), or None
    without tiers. The whole call is charged at the one tier.
    Cache reads and writes are priced at their own rates, or the input rate
    when the catalog gives none; the catalog has the price of a short write
    only, so ``long_writes`` (`TokenUsage`) are priced by the input rate."""
    tiers = list(tiers or ())
    if not tiers:
        return None
    prompt = tokens["input_tokens"]
    tier = tiers[0]
    for candidate in tiers:
        if (getattr(candidate, "min_context", 0) or 0) < prompt:
            tier = candidate
    read, write = tokens["cache_read_tokens"], tokens["cache_write_tokens"]
    fresh = max(0, prompt - read - write)
    read_rate = tier.cache_read if tier.cache_read is not None else tier.input
    write_rate = tier.cache_write if tier.cache_write is not None else tier.input
    kept, times_input = long_writes
    kept = min(kept, write)
    dollars = (fresh * tier.input + read * read_rate + (write - kept) * write_rate + kept * times_input * tier.input
               + (tokens["output_tokens"] or 0) * tier.output)
    return dollars / 1_000_000


def _tiers(model: str, provider_id: str | None) -> tuple[Any, ...] | None:
    try:
        return model_metadata.model_prices(model, provider_id)
    except Exception:  # noqa: BLE001 - a catalog failure leaves the call unpriced
        return None


def _factor(model: str, provider_id: str | None, at: float) -> float:
    try:
        return opencode_go_prices.call_factor(model, provider_id, at)
    except Exception:  # noqa: BLE001 - a broken price list leaves the base price
        return 1.0


def cache_savings(call: CallUsage, at: float) -> float:
    """Dollars the cache reads of a priced ``call`` made at epoch ``at``
    saved: what they would have cost at the input rate less what they cost,
    at the call's catalog price and opencode-go's factor then. 0 for an
    unpriced call or one with no cache reads."""
    if call.cost is None or not call.cache_read_tokens:
        return 0.0
    tiers = _tiers(call.model, call.provider)
    if not tiers:
        return 0.0
    tokens = call.as_dict()
    saved = call_cost({**tokens, "cache_read_tokens": 0}, tiers) - call_cost(tokens, tiers)
    return saved * _factor(call.model, call.provider, at) if saved > 0 else 0.0


def call_usage(usage: Any, *, model: str, provider_id: str | None, at: float | None = None,
               cut: bool = False) -> CallUsage:
    """The `CallUsage` of an SDK usage object (None when the provider sent
    none), priced from the catalog, with the time-of-day factor of the route
    at epoch ``at`` (now by default), the time the call is recorded at.
    ``cut``: the reply has no end, and ``usage`` is that of the prompt."""
    counted = context_budget.usage_from_provider(usage)
    tokens = {name: getattr(counted, name) for name in _TOKEN_FIELDS}
    known = counted.prompt_tokens or model_metadata.own_hardware(provider_id)
    cost = call_cost(tokens, _tiers(model, provider_id), counted.long_writes) if known else None
    if cost:
        cost *= _factor(model, provider_id, time.time() if at is None else at)
    if not counted.total_tokens:
        tokens = dict.fromkeys(tokens)
    elif cut:
        tokens["output_tokens"] = tokens["reasoning_tokens"] = None
    return CallUsage(model=model, provider=provider_id, cost=cost, **tokens)


# --- per-session totals ----------------------------------------------------------

_LOCK = threading.RLock()
_TOTALS: dict[str, UsageTotals] = {}


class UnsavedKey(str):
    """The in-memory key of a `task` worker's unsaved session. A distinct type,
    so no real file name (`unsaved:x.jsonl` included) can be taken for one."""


def session_key(session_file: Path | None, context: object | None = None) -> Path | UnsavedKey | None:
    """What a meter charges for the session running in ``context``: its file
    when it is saved; for a session that is not saved, the process-wide
    unsaved bucket on the main turn (what `/stats` and the status bar read),
    and a bucket of its own for each `task` worker, so sibling workers do not
    see each other's calls. A worker's parent is still charged through the
    worker's `usage_chain`."""
    if _persisted(session_file):
        return session_file
    if context is None or not getattr(context, "task_depth", 0):
        return session_file
    return UnsavedKey(f"unsaved:{getattr(context, 'task_owner', id(context))}")


def _persisted(session_file: Path | str | None) -> bool:
    if session_file is None or isinstance(session_file, UnsavedKey):
        return False
    return str(session_file) not in ("", os.devnull)


def _key(session_file: Path | str | None) -> str:
    if isinstance(session_file, UnsavedKey):
        return str(session_file)
    if not _persisted(session_file):
        return os.devnull
    return session_store.file_key(str(session_file))


def load(session_file: Path) -> UsageTotals:
    """The totals of the last `usage` record in `session_file`, or zero."""
    try:
        data = Path(session_file).read_bytes()
    except OSError:
        return UsageTotals()
    end = len(data)
    while (found := data.rfind(b'"kind":"usage"', 0, end)) >= 0:
        end = data.rfind(b"\n", 0, found) + 1
        try:
            record = json.loads(data[end:].split(b"\n", 1)[0])
        except (json.JSONDecodeError, UnicodeDecodeError):
            continue
        if isinstance(record, dict) and record.get("kind") == RECORD_KIND and record.get("version") == RECORD_VERSION:
            return UsageTotals.from_dict(record.get("totals"))
    return UsageTotals()


def totals(session_file: Path | None) -> UsageTotals:
    """The live totals of `session_file`, read from it the first time. A
    session that is not saved keeps its totals in memory only."""
    key = _key(session_file)
    with _LOCK:
        found = _TOTALS.get(key)
        if found is None:
            found = load(Path(session_file)) if _persisted(session_file) else UsageTotals()
            _TOTALS[key] = found
        return found


def forget(session_file: Path | None) -> None:
    """Drop the live totals of `session_file`; the next read loads the file."""
    with _LOCK:
        _TOTALS.pop(_key(session_file), None)


def charge(session_file: Path | None, call: CallUsage, *, ts: float | None = None,
           seconds: float | None = None) -> UsageTotals:
    """Add `call` to the session's totals and append its `usage` record,
    stamped ``ts`` (now by default) and, when given, the ``seconds`` the call
    took from request to the end of its reply.
    The append happens under the lock, so the records of one file are in the
    order of their totals and the last one holds the largest."""
    with _LOCK:
        live = totals(session_file)
        live.add(call)
        if _persisted(session_file):
            try:
                record = {"kind": RECORD_KIND, "version": RECORD_VERSION, "ts": time.time() if ts is None else ts,
                          "call": call.as_dict(), "totals": live.as_dict()}
                if isinstance(seconds, (int, float)) and not isinstance(seconds, bool) and seconds >= 0:
                    record["seconds"] = round(seconds, 3)
                session_store.append(Path(session_file), record, sync=False)
            except OSError:
                pass  # accounting must never break the turn
    return live


# --- the meter: which sessions a model call is charged to ---------------------------

@dataclass(frozen=True)
class Meter:
    """The sessions a call is charged to, the first being the one running,
    and a callback that sees each call with that session's totals after it."""

    sessions: tuple[Path | None, ...]
    on_call: Callable[[CallUsage, UsageTotals], None] | None = None


_METER: contextvars.ContextVar[Meter | None] = contextvars.ContextVar("js_usage_meter", default=None)

# Sees each call `record` charges, whatever meter it goes to: the run's
# --cap (`run_cap`) counts them all.
call_observer: Callable[[CallUsage], None] | None = None


def current_meter() -> Meter | None:
    """The meter the running task charges its calls to, or None."""
    return _METER.get()


def start(meter: Meter) -> contextvars.Token:
    return _METER.set(meter)


def stop(token: contextvars.Token) -> None:
    _METER.reset(token)


def record(usage: Any, *, model: str, provider_id: str | None,
           session_file: Path | None = None, seconds: float | None = None,
           cost: float | None = None, cut: bool = False) -> CallUsage | None:
    """Charge one model call to the running meter's sessions, or to
    `session_file` when no meter runs; ``seconds`` is how long the call took,
    which its records carry (the exit summary's API time), and ``cost`` the
    dollars the provider itself said it cost; ``cut`` as in `call_usage`. `call_observer`
    sees the call last, charged or not. Returns the call, or None when there
    was nowhere to charge it."""
    meter = _METER.get()
    sessions: tuple[Path | None, ...] = meter.sessions if meter is not None else (
        (session_file,) if session_file is not None else ())
    # One time for the call: its price's time-of-day factor is the one in
    # force at the time its records carry.
    ts = time.time()
    call = call_usage(usage, model=model, provider_id=provider_id, at=ts, cut=cut)
    if cost is not None:
        call = replace(call, cost=cost)
    # One charge per session even when it is named twice (relative and
    # absolute, or through a symlink): dedupe on the resolved key, keeping the
    # first occurrence so the running session stays first.
    unique: dict[str, Path | str | None] = {}
    for session in sessions:
        unique.setdefault(_key(session), session)
    live = [charge(session, call, ts=ts, seconds=seconds) for session in unique.values()]
    if meter is not None and live:
        _tell(meter.on_call, call, live[0])
    _tell(call_observer, call)
    return call if live else None


def _tell(observer: Callable[..., None] | None, *seen: Any) -> None:
    if observer is not None:
        try:
            observer(*seen)
        except Exception as exc:  # noqa: BLE001 - an observer never breaks the turn
            output.failed_once("usage observer", exc)
