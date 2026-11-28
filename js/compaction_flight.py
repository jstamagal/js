"""Durable, correlated records of every compaction attempt."""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
import traceback
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import asdict, is_dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from uuid import uuid4

from . import archive, messages as msgs, output, paths, session_store, setcmd
from .console import compaction_events

ACTIVE_FLIGHT: ContextVar[CompactionFlight | None] = ContextVar("compaction_flight", default=None)


def _json(value):
    if is_dataclass(value) and not isinstance(value, type):
        return asdict(value)
    if isinstance(value, Path):
        return str(value)
    return str(value)


_URL = re.compile(r"[a-z][a-z0-9+.-]*://[^\s<>\"]+", re.IGNORECASE)
_SENSITIVE_QUERY = frozenset({
    "key", "apikey", "xapikey", "xgoogapikey", "token", "accesstoken", "refreshtoken",
    "password", "passwd", "secret", "clientsecret", "auth", "authorization", "signature", "sig",
})


def _diagnostic_url(match):
    text = match.group()
    try:
        parsed = urlsplit(text)
        netloc = parsed.netloc
        if "@" in netloc:
            netloc = "redacted@" + netloc.rsplit("@", 1)[1]
        pairs = parse_qsl(parsed.query, keep_blank_values=True)
        masked = [
            (key, "[redacted]" if re.sub(r"[-_]", "", key.casefold()) in _SENSITIVE_QUERY else value)
            for key, value in pairs
        ]
        query = urlencode(masked) if masked != pairs else parsed.query
        if netloc == parsed.netloc and query == parsed.query:
            return text
        return urlunsplit((parsed.scheme, netloc, parsed.path, query, parsed.fragment))
    except ValueError:
        return "[redacted URL]"


def _diagnostic(value):
    """A diagnostic-only copy with credentials removed from URL strings."""
    if is_dataclass(value) and not isinstance(value, type):
        value = asdict(value)
    if isinstance(value, Path):
        value = str(value)
    if isinstance(value, str):
        return _URL.sub(_diagnostic_url, value) if "://" in value else value
    if isinstance(value, dict):
        return {key: _diagnostic(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_diagnostic(item) for item in value]
    return value


def _redact(value):
    if isinstance(value, dict):
        return {key: "[redacted]" if any(word in key.lower() for word in
                ("api_key", "authorization", "password", "secret", "access_token", "refresh_token"))
                else _redact(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_redact(item) for item in value]
    return value


def _snapshot_settings(settings: dict) -> dict:
    """The settings a flight records: each secret setting masked the way
    `/set` shows it, and credential-named keys dropped."""

    return setcmd.masked_store(_redact(settings), masked=True)


_LIFECYCLE = frozenset({"start", "success", "failure", "cancelled", "skipped"})


def _saved(cfg) -> bool:
    session = getattr(cfg, "session_file", None)
    return bool(session) and Path(session) != Path(os.devnull)


def _stem(cfg) -> str:
    """The chat's name, or `<agent>-<pid>` for a one-shot run with no
    persisted session (whose session file is /dev/null), the same rule as the
    debug autolog in debug_trace.py."""
    if not _saved(cfg):
        return f"{cfg.agent_id}-{os.getpid()}"
    return session_store.chat_label(Path(cfg.session_file))


def flight_log_dir(cfg) -> Path:
    """The directory js writes its flight logs to: ``COMPACTION_LOG_DIR``,
    else the chat's `compactions/`, else for a run that saves no chat
    ``~/.js/logs/<agent>/compactions``."""
    settings = getattr(cfg, "settings", {}) or {}
    override = settings.get("COMPACTION_LOG_DIR")
    if override:
        return Path(override).expanduser()
    if _saved(cfg):
        return session_store.chat_of(Path(cfg.session_file)) / paths.COMPACTIONS_DIR
    return paths.logs_root() / cfg.agent_id / "compactions"


def _flight_file(cfg, directory: Path, flight_id: str, number: int) -> Path:
    """A flight log's name: in a chat's own `compactions/`, the local time it
    started, `-number` from the second in one second; elsewhere the chat's
    name and the flight's id."""
    if _saved(cfg) and directory == session_store.chat_of(Path(cfg.session_file)) / paths.COMPACTIONS_DIR:
        stamp = time.strftime("%Y-%m-%d-%H-%M-%S")
        return directory / (f"{stamp}.jsonl" if number == 1 else f"{stamp}-{number}.jsonl")
    return directory / f"{_stem(cfg)}-{flight_id}.jsonl"


NOTICE = "compaction_notice"


def printing(emit: Callable[..., Any] | None = None, *,
             warn: Callable[..., Any] | None = None) -> Callable[..., Any]:
    """The console adapter for compaction's callback protocol."""

    return compaction_events(emit, warn=warn)


class CompactionFlight:
    """One compaction attempt. With a ``directory`` it is recorded to a JSONL
    file there; with None nothing is written. Notices go to ``emit`` as
    ``NOTICE`` events."""

    def __init__(self, cfg, system, messages, *, trigger, forced, focus, preserve_from, details,
                 directory: Path | None, emit: Callable[..., Any] | None = None, operation="summary"):
        self.operation = operation
        self.id = uuid4().hex
        self.started = time.monotonic()
        self.cfg = cfg
        self.emit = emit
        self.path = None
        self.stream = None
        if directory is None:
            return
        settings = getattr(cfg, "settings", {}) or {}
        directory = Path(directory).expanduser()
        try:
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            for number in range(1, 1000):
                self.path = _flight_file(cfg, directory, self.id, number)
                try:
                    fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                except FileExistsError:
                    continue
                break
            else:
                raise FileExistsError(str(self.path))
            self.stream = os.fdopen(fd, "w", encoding="utf-8", errors="backslashreplace")
            self._start(system, messages, settings, operation=operation, trigger=trigger, forced=forced,
                        focus=focus, preserve_from=preserve_from, details=details)
        except OSError as exc:
            self._disable(exc)
        except BaseException:
            # The caller never gets this object, so nobody else would close it.
            self.close()
            raise

    def _start(self, system, messages, settings, *, operation, trigger, forced, focus, preserve_from, details):
        cfg = self.cfg
        self.record("start", operation=operation, model=cfg.model, provider=cfg.provider_id,
                    base_url=cfg.provider_base_url, session=str(cfg.session_file),
                    pid=os.getpid(), parent_pid=os.getppid(),
                    trigger=trigger, forced=forced, focus=focus, preserve_from=preserve_from,
                    settings=_snapshot_settings(settings),
                    max_output_tokens=cfg.max_output_tokens,
                    model_context_window=getattr(cfg, "model_context_window", None),
                    caller_stack=traceback.format_stack(), details=details,
                    disk_compaction_source_sha256=hashlib.sha256(Path(__file__).with_name("compaction.py").read_bytes()).hexdigest())
        self.snapshot("before", system, messages)

    def _disable(self, error):
        stream, self.stream = self.stream, None
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass
        notice = output.event("notice", message=msgs.FLIGHT_LOG_FAILED,
                              fields={"error": error}, stderr=True, flush=True)
        try:
            if self.emit is None:
                output.emit(notice)
            else:
                self.emit("compaction_output", output=notice)
        except OSError:
            pass

    def record(self, event, **payload):
        if self.stream is None:
            return
        try:
            self._record(event, **payload)
        except OSError as exc:
            self._disable(exc)

    def _record(self, event, **payload):
        self.stream.write(json.dumps({"version": 1, "id": self.id, "event": event,
                                      "ts": time.time(), **_diagnostic(payload)}, ensure_ascii=False,
                                     default=lambda value: _diagnostic(_json(value))) + "\n")
        self.stream.flush()
        if event not in _LIFECYCLE and event not in {"before", "after"}:
            # Streamed chunks and traces: flushed, not fsynced. One fsync per
            # summary chunk was thousands per compaction; the lifecycle events
            # and snapshots below still reach the disk.
            return
        os.fsync(self.stream.fileno())
        if event in _LIFECYCLE:
            settings = getattr(self.cfg, "settings", {}) or {}
            from .debug_trace import chat_log_path

            request_log = chat_log_path(self.cfg, paths.DEBUG_LOG, settings.get("REQUEST_LOG_DIR"),
                                        paths.logs_root() / self.cfg.agent_id)
            if settings.get("REQUEST_LOG", True):
                try:
                    request_log.parent.mkdir(parents=True, exist_ok=True)
                    # A rotated log is put back first, so the append continues it.
                    archive.restore(request_log)
                    with request_log.open("a", encoding="utf-8") as log:
                        log.write("FLIGHT " + json.dumps({"ts": time.time(), "kind": "compaction_" + event,
                                  "attempt_id": self.id, "flight_path": str(self.path),
                                  "operation": self.operation, "model": self.cfg.model, "session": str(self.cfg.session_file)}, default=_json) + "\n")
                except OSError as exc:
                    notice = output.event("notice", message=msgs.FLIGHT_AUTOLOG_FAILED,
                                          fields={"error": exc, "path": self.path}, stderr=True, flush=True)
                    if self.emit is None:
                        output.emit(notice)
                    else:
                        self.emit("compaction_output", output=notice)

    def snapshot(self, phase, system, messages):
        if self.stream is None:
            return
        encoded = json.dumps({"system": system, "messages": messages}, ensure_ascii=False,
                             default=_json).encode("utf-8", "backslashreplace")
        self.record(phase, system=system, messages=messages, message_count=len(messages),
                    utf8_bytes=len(encoded), sha256=hashlib.sha256(encoded).hexdigest())

    def notice(self, event, detail=""):
        if self.emit is not None:
            self.emit(NOTICE, stage=event, id=self.id[:12], operation=self.operation, detail=detail,
                      path=self.path)

    def write(self, text):
        if text:
            self.record("summary_trace", text=text)

    def flush(self):
        if self.stream is not None:
            try:
                self.stream.flush()
            except OSError as exc:
                self._disable(exc)

    def finish(self, event, system, messages, **payload):
        self.snapshot("after", system, messages)
        self.record(event, elapsed_s=time.monotonic() - self.started, **payload)
        self.notice(event, payload.get("error") or payload.get("result", ""))

    def close(self):
        if self.stream is not None:
            stream, self.stream = self.stream, None
            try:
                stream.close()
            except OSError as exc:
                self._disable(exc)


def notice(message: msgs.Message, /, *, emit=None, stderr=True, flush=True, **fields) -> None:
    """Send a compaction message through the attempt's callback or output sink."""
    flight = ACTIVE_FLIGHT.get()
    if emit is None and flight is not None:
        emit = flight.emit
    notice = output.event("notice", message=message, fields=fields, stderr=stderr, flush=flush)
    if emit is None:
        output.emit(notice)
    else:
        emit("compaction_output", output=notice)
