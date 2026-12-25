"""One attempt to compact a chat: its notices, and its record in the chat's
session.jsonl."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any
from uuid import uuid4

from . import memory, messages as msgs, output

ACTIVE: ContextVar[CompactionAttempt | None] = ContextVar("compaction_attempt", default=None)

NOTICE = "compaction_notice"


class CompactionAttempt:
    """Its facts are written as one `compaction` event when it finishes."""

    def __init__(self, cfg: Any, operation: str, emit: Callable[..., Any] | None, facts: dict) -> None:
        self.cfg = cfg
        self.emit = emit
        self.id = uuid4().hex[:12]
        self.started = time.monotonic()
        self.facts = {"id": self.id, "operation": operation, "model": cfg.model, **facts}

    def note(self, **facts: Any) -> None:
        self.facts.update(facts)

    def notice(self, stage: str, detail: Any = "") -> None:
        if self.emit is not None:
            self.emit(NOTICE, stage=stage, id=self.id, operation=self.facts["operation"], detail=detail)

    def finish(self, stage: str, detail: Any) -> None:
        memory.append_event(self.cfg.session_file, "compaction", stage=stage, detail=str(detail),
                            elapsed_s=round(time.monotonic() - self.started, 3), **self.facts)
        self.notice(stage, detail)


@contextmanager
def attempt(cfg: Any, operation: str, *, emit: Callable[..., Any] | None, **facts: Any) -> Iterator[CompactionAttempt]:
    """The attempt this task's compaction code notes facts on. One that raises is recorded too."""
    current = CompactionAttempt(cfg, operation, emit, facts)
    token = ACTIVE.set(current)
    try:
        yield current
    except BaseException as exc:
        cancelled = isinstance(exc, (asyncio.CancelledError, KeyboardInterrupt))
        current.finish("cancelled" if cancelled else "failure", f"{type(exc).__name__}: {exc}")
        raise
    finally:
        ACTIVE.reset(token)


def note(**facts: Any) -> None:
    if current := ACTIVE.get():
        current.note(**facts)


def notice(message: msgs.Message, /, *, stderr: bool = True, **fields: Any) -> None:
    line = output.event("notice", message=message, fields=fields, stderr=stderr, flush=True)
    current = ACTIVE.get()
    if current and current.emit:
        current.emit("compaction_output", output=line)
    else:
        output.emit(line)
