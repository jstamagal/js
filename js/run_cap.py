"""--cap: a hard budget for one js run, the REPL or -p, in time, in tokens or
in both. Whichever runs out first stops the run the way ^C stops it.

Time is the wall clock from the run's start. Tokens are those of every model
call the process charges (`usage.record`: the turns, their subagents,
compaction, the cache keepalive): a call spends its uncached input, its
cache writes and its output. Cache reads are not counted, or a long cached
prompt would spend a cap in a few calls.

The agent reads what is left at the end of each step's last tool result, and
once a warning when the cap is nearly spent (`RunCap.told`). The REPL shows it
on its status bar; a -p run prints it on stderr after each model call. The
caller arms the stop it wants (`RunCap.arm`): -p cancels its turns, the REPL
closes its screen as ^D does.
"""

from __future__ import annotations

import math
import re
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass

from . import messages as msgs, snippets, usage as usage_mod

# A run its cap stopped exits with timeout(1)'s code.
EXIT = 124

_TIME = r"(\d+(?:\.\d+)?)([smh])"
_TOKENS = r"(\d+(?:\.\d+)?)([kKM]?)"
_SECONDS = {"s": 1, "m": 60, "h": 3600}
_TOKEN_UNITS = {"": 1, "k": 1000, "K": 1000, "M": 1_000_000}


@dataclass(frozen=True)
class Limit:
    """One cap as given (``word``) and its ``amount``: seconds or tokens."""

    word: str
    amount: float


@dataclass(frozen=True)
class Caps:
    """The time and token caps of a run; None for the kind not given."""

    time: Limit | None = None
    tokens: Limit | None = None


def parse(words: Iterable[str]) -> Caps:
    """The caps ``words`` give: a number with s, m or h is time; one with k
    or M, or a bare one, is tokens. Of two caps of one kind the smaller
    holds. Raises ValueError for a word that is neither, or is not above 0."""
    caps = Caps()
    for word in words:
        if found := re.fullmatch(_TIME, word):
            limit = Limit(word, float(found[1]) * _SECONDS[found[2]])
            kind = "time"
        elif found := re.fullmatch(_TOKENS, word):
            limit = Limit(word, float(math.floor(float(found[1]) * _TOKEN_UNITS[found[2]])))
            kind = "tokens"
        else:
            raise ValueError(msgs.CAP_BAD_VALUE.text(value=word))
        if limit.amount <= 0:
            raise ValueError(msgs.CAP_BAD_VALUE.text(value=word))
        held = getattr(caps, kind)
        if held is None or limit.amount < held.amount:
            caps = Caps(**{**caps.__dict__, kind: limit})
    return caps


def tokens(word: str) -> int:
    """The tokens ``word`` gives; ValueError when it gives none."""
    given = parse([word]).tokens
    if given is None:
        raise ValueError(word)
    return int(given.amount)


def counted(call: usage_mod.CallUsage) -> int:
    """The tokens ``call`` spends of a cap: its input less its cache reads
    (`usage` counts cache writes in the input), and its output."""
    return max(0, (call.input_tokens or 0) - (call.cache_read_tokens or 0)) + (call.output_tokens or 0)


class RunCap:
    """The run's caps, what it has spent of them, and the stop it takes when
    one runs out. The time cap's timer and the calls of every thread reach
    it; the stop is taken once, under the lock that `disarm` takes."""

    def __init__(self, caps: Caps, *, clock: Callable[[], float] = time.monotonic) -> None:
        self.caps = caps
        self._clock = clock
        self.started = clock()
        self.spent = 0
        # The cap that ran out, once one has.
        self.ran_out: Limit | None = None
        self._lock = threading.RLock()
        self._stop: Callable[[], None] | None = None
        self._on_call: Callable[[], None] | None = None
        self._timer: threading.Timer | None = None
        # The seconds left when each agent was last told, and the agents warned.
        self._told: dict[str, float] = {}
        self._warned: set[str] = set()

    def start_timer(self) -> None:
        if self.caps.time is not None:
            self._timer = threading.Timer(self.caps.time.amount, self._run_out, (self.caps.time,))
            self._timer.daemon = True
            self._timer.start()

    def cancel_timer(self) -> None:
        if self._timer is not None:
            self._timer.cancel()

    def seconds_left(self) -> float | None:
        if self.caps.time is None:
            return None
        return max(0.0, self.caps.time.amount - (self._clock() - self.started))

    def tokens_left(self) -> int | None:
        if self.caps.tokens is None:
            return None
        return max(0, int(self.caps.tokens.amount) - self.spent)

    def charge(self, call: usage_mod.CallUsage) -> None:
        """Spend ``call``'s tokens; show what is left; stop when the token
        cap is spent."""
        with self._lock:
            self.spent += counted(call)
            on_call = self._on_call
            if on_call is not None:
                on_call()
            if self.caps.tokens is not None and self.spent >= self.caps.tokens.amount:
                self._run_out(self.caps.tokens)

    def arm(self, stop: Callable[[], None], *, on_call: Callable[[], None] | None = None) -> None:
        """Take ``stop`` when a cap runs out, at once when one already has;
        ``on_call`` after each model call."""
        with self._lock:
            self._stop, self._on_call = stop, on_call
            if self.ran_out is not None:
                stop()

    def disarm(self) -> None:
        """Take no stop from here on: once this returns, none is taken."""
        with self._lock:
            self._stop = self._on_call = None

    def _run_out(self, limit: Limit) -> None:
        with self._lock:
            if self.ran_out is not None:
                return
            self.ran_out = limit
            if self._stop is not None:
                self._stop()

    def left_parts(self, tokens_word: str) -> list[str]:
        """What is left: the time as a running clock reads it, then the
        tokens followed by ``tokens_word``."""
        parts = []
        if (seconds := self.seconds_left()) is not None:
            parts.append(msgs.duration(math.ceil(seconds)))
        if (tokens := self.tokens_left()) is not None:
            parts.append(f"{usage_mod.format_tokens(tokens)} {tokens_word}")
        return parts

    def told(self, agent: str, step: int) -> str:
        """What ``agent`` reads after a step: what is left, and once a warning
        when a tenth of the cap or less is, or what two more steps take:
        ``step`` tokens each, and the seconds since it was last told."""
        seconds, tokens = self.seconds_left(), self.tokens_left()
        near = tokens is not None and tokens <= max(self.caps.tokens.amount / 10, 2 * step)
        if seconds is not None:
            took = self._told.get(agent, seconds) - seconds
            near = near or seconds <= max(min(600, self.caps.time.amount / 10), 2 * took)
            self._told[agent] = seconds
        warn = near and agent not in self._warned
        if warn:
            self._warned.add(agent)
        line = snippets.render("cap-left", LEFT=re.sub(r"m\d+s\b", "m", ", ".join(self.left_parts("tokens"))))
        return f"{line}\n{snippets.render('cap-low')}" if warn else line

    def ran_out_line(self) -> tuple[msgs.Message, dict]:
        """The line that names the cap that ran out, and its fields."""
        limit = self.ran_out
        if limit is self.caps.time:
            return msgs.CAP_RAN_OUT_TIME, {"cap": limit.word,
                                           "elapsed": msgs.duration(self._clock() - self.started)}
        return msgs.CAP_RAN_OUT_TOKENS, {"cap": limit.word, "spent": f"{self.spent:,}"}

    def argv(self) -> list[str]:
        """The --cap words that give a js started in this run's place what
        is left of the budget."""
        words: list[str] = []
        if (seconds := self.seconds_left()) is not None:
            words += ["--cap", f"{max(1, math.ceil(seconds))}s"]
        if (tokens := self.tokens_left()) is not None:
            words += ["--cap", str(max(1, tokens))]
        return words


_ACTIVE: RunCap | None = None

# The run's --leg: the largest prompt a request may have (`prompt_limit`).
leg: int | None = None


def active() -> RunCap | None:
    """The cap of this run, or None when it has none."""
    return _ACTIVE


def start(caps: Caps) -> RunCap:
    """Start the run's cap: its clock and timer, and its count of the calls
    `usage.record` charges."""
    global _ACTIVE
    end()
    cap = _ACTIVE = RunCap(caps)
    usage_mod.call_observer = cap.charge
    cap.start_timer()
    return cap


def end() -> None:
    """Stop counting and timing the run's cap, if it has one."""
    global _ACTIVE
    if _ACTIVE is not None:
        _ACTIVE.disarm()
        _ACTIVE.cancel_timer()
        if usage_mod.call_observer == _ACTIVE.charge:
            usage_mod.call_observer = None
        _ACTIVE = None


def meter_line() -> None:
    """A -p run's meter: what is left of its cap, on stderr."""
    if (cap := _ACTIVE) is not None:
        msgs.warn(msgs.CAP_LEFT, left=", ".join(cap.left_parts("tokens")))


def status_text() -> str | None:
    """The REPL status bar's cap field, or None with no cap."""
    if (cap := _ACTIVE) is None:
        return None
    return " ".join(cap.left_parts("tok"))
