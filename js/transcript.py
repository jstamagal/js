"""Visible-screen transcript logging.

This is intentionally separate from the raw session JSONL and the debug request
autolog. It records visible answers and tool output with IRC-style speaker tags
for user and assistant turns. Display-only reasoning bypasses this sink; its
original text lives in the session JSONL.
"""

from __future__ import annotations

import contextlib
import os
import sys
import threading
import weakref
from collections.abc import Callable, Iterator
from contextvars import ContextVar
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import (
    archive,
    control_sequences,
    messages as msgs,
    network_display,
    output,
    paths as _paths,
    session_store as _session_store,
    settings as _settings,
    tool_display,
    toolkit as _toolkit,
)
from .console import (
    call_stats_fields,
    run_line_rows,
    subagent_finished_fields,
    subagent_started_fields,
)

if TYPE_CHECKING:
    from . import runtime
    from .config import Config


class TranscriptLogSink:
    """Thread-safe append-only transcript sink.

    Every write swallows IO failures. TRANSCRIPT_DISABLE_ALL_ON_ERROR decides
    whether a failing file disables the whole sink or only that file.
    """

    def __init__(self, files: list, paths: list[Path], *, settings: dict | None = None) -> None:
        self.settings = settings
        self._files = files
        self.paths = paths
        self._lock = threading.Lock()
        self._failures: list[tuple[str, BaseException]] = []
        self._plain_at_line_start = True
        self._speaker_at_line_start: dict[str, bool] = {}
        self._mute = threading.local()
        # One escape cleaner per stream, each plain source (`plain:NAME`) and
        # each speaker, so an escape cut between two writes is still taken
        # whole and one stream's open escape never swallows another's text.
        self._cleaners: dict[str, control_sequences.StreamCleaner] = {}

    def emit(self, event: output.OutputEvent) -> None:
        fields = dict(event.fields)
        if event.name == "transcript_plain":
            self.write_plain(fields["text"], source=fields.get("source", ""))
        elif event.name == "transcript_user":
            self.write_user(fields["text"])
        elif event.name == "transcript_assistant":
            self.write_assistant(fields["text"])

    def _cleaned(self, stream: str, text: str) -> str:
        cleaner = self._cleaners.setdefault(stream, control_sequences.StreamCleaner(controls=True))
        return cleaner.feed(text)

    def _flushed(self, stream: str) -> str:
        cleaner = self._cleaners.pop(stream, None)
        return cleaner.flush() if cleaner is not None else ""

    def _stamp(self) -> str:
        return datetime.now().strftime(_settings.knob(self.settings, "TRANSCRIPT_TIMESTAMP_FORMAT"))

    def _disable_locked(self) -> None:
        for f in self._files:
            try:
                f.close()
            except Exception:
                pass
        self._files = []

    def _write_locked(self, text: str) -> None:
        if not text or not self._files:
            return
        for f in list(self._files):
            try:
                f.write(text)
                f.flush()
            except Exception as exc:
                if self._failed_locked(f, exc):
                    break

    @contextlib.contextmanager
    def _locked(self) -> Iterator[None]:
        """Hold the lock, then report the files that failed under it. The
        report is printed after release because the tee may write it back
        into this sink."""
        with self._lock:
            yield
            failures, self._failures = self._failures, []
        for name, exc in failures:
            output.failed_once(f"transcript log {name}", exc)

    def _failed_locked(self, failed: Any, exc: BaseException) -> bool:
        """Disable failed destinations; return whether the whole sink stopped."""
        self._failures.append((str(getattr(failed, "name", "")), exc))
        if _settings.knob(self.settings, "TRANSCRIPT_DISABLE_ALL_ON_ERROR"):
            self._disable_locked()
            return True
        with contextlib.suppress(Exception):
            failed.close()
        self._files = [f for f in self._files if f is not failed]
        return False

    def write_plain(self, text: str, *, source: str = "") -> None:
        """Write non-speaker visible text, line-prefixed with a cheap timestamp.
        ``source`` names the stream it came from: each has its own cleaner."""
        if not text or self.is_muted():
            return
        with self._locked():
            self._plain_locked(self._cleaned(f"plain:{source}", str(text)))

    def _plain_locked(self, clean: str) -> None:
        # One write for the text: a write and a flush a line cost more than the line.
        out: list[str] = []
        open_speakers = [speaker for speaker, at_start in self._speaker_at_line_start.items() if not at_start]
        if clean and open_speakers:
            # Text written while a speaker's line is open starts a row of its
            # own; the speaker's next text starts one under its prefix again.
            out.append("\n")
            self._plain_at_line_start = True
            for speaker in open_speakers:
                self._speaker_at_line_start[speaker] = True
        for part in clean.splitlines(keepends=True):
            if self._plain_at_line_start:
                out.append(self._stamp())
                self._plain_at_line_start = False
            out.append(part)
            if part.endswith("\n"):
                self._plain_at_line_start = True
        self._write_locked("".join(out))

    def write_turn(self, speaker: str, text: str) -> None:
        self._write_speaker_chunk(speaker, text)
        self.end_speaker_stream(speaker)

    def write_user(self, text: str) -> None:
        self.write_turn(_settings.knob(self.settings, "TRANSCRIPT_USER_LABEL"), text)

    def write_assistant(self, text: str) -> None:
        self.write_turn(_settings.knob(self.settings, "TRANSCRIPT_ASSISTANT_LABEL"), text)

    def write_assistant_chunk(self, text: str) -> None:
        self._write_speaker_chunk(_settings.knob(self.settings, "TRANSCRIPT_ASSISTANT_LABEL"), text)

    def end_assistant_stream(self) -> None:
        self.end_speaker_stream(_settings.knob(self.settings, "TRANSCRIPT_ASSISTANT_LABEL"))

    def _write_speaker_chunk(self, speaker: str, text: str) -> None:
        if not text:
            return
        with self._locked():
            self._speaker_locked(speaker, self._cleaned(speaker, str(text)))

    def _speaker_locked(self, speaker: str, clean: str) -> None:
        prefix = _settings.knob(self.settings, "TRANSCRIPT_SPEAKER_FORMAT").replace("{speaker}", speaker)
        at_line_start = self._speaker_at_line_start.get(speaker, True)
        for part in clean.splitlines(keepends=True):
            if at_line_start:
                self._write_locked(self._stamp() + prefix)
                at_line_start = False
            self._write_locked(part)
            at_line_start = part.endswith("\n")
        self._speaker_at_line_start[speaker] = at_line_start

    def end_speaker_stream(self, speaker: str) -> None:
        with self._locked():
            self._speaker_locked(speaker, self._flushed(speaker))
            if not self._speaker_at_line_start.get(speaker, True):
                self._write_locked("\n")
                self._speaker_at_line_start[speaker] = True

    def flush(self) -> None:
        with self._locked():
            for f in list(self._files):
                try:
                    f.flush()
                except Exception as exc:
                    if self._failed_locked(f, exc):
                        break

    def isatty(self) -> bool:
        return False

    def is_muted(self) -> bool:
        return bool(getattr(self._mute, "depth", 0))

    @contextlib.contextmanager
    def mute_tee(self) -> Iterator[None]:
        self._mute.depth = int(getattr(self._mute, "depth", 0)) + 1
        try:
            yield
        finally:
            self._mute.depth -= 1

    def close(self) -> None:
        with self._locked():
            for stream in list(self._cleaners):
                if stream.startswith("plain:"):
                    self._plain_locked(self._flushed(stream))
                else:
                    self._speaker_locked(stream, self._flushed(stream))
            for speaker in list(self._speaker_at_line_start):
                if not self._speaker_at_line_start.get(speaker, True):
                    self._write_locked("\n")
                    self._speaker_at_line_start[speaker] = True
            self._disable_locked()


class ToolRecordsOnly:
    """A transcript as a run sees it that records its answer and user line
    itself afterwards (plain `js -p`): the tool calls go in, whole, as they
    finish; the streamed answer does not, so it is not recorded twice."""

    def __init__(self, sink: TranscriptLogSink) -> None:
        self._sink = sink

    def write_plain(self, text: str, *, source: str = "") -> None:
        self._sink.write_plain(text, source=source)

    def mute_tee(self):
        return self._sink.mute_tee()

    def flush(self) -> None:
        self._sink.flush()


# A write to a stream whose reader has gone (`js -p | head`) or that is closed:
# the text has nowhere to go. Any other write failure is raised.
READER_GONE = (BrokenPipeError, ValueError)


_stdio_unlogged = ContextVar("js_transcript_stdio_unlogged", default=False)


@contextlib.contextmanager
def unlogged_stdio() -> Iterator[None]:
    """Keep display-only stdout and stderr out of the transcript in this context."""
    token = _stdio_unlogged.set(True)
    try:
        yield
    finally:
        _stdio_unlogged.reset(token)


class StreamTee:
    """Write to a real stream and to the log sink `_sink` names, when it names one."""

    def __init__(self, primary) -> None:
        self._primary = primary

    def _sink(self) -> Any:
        raise NotImplementedError

    def _log(self, text: str) -> None:
        sink = self._sink()
        if sink is not None:
            sink.emit(output.event("transcript_plain", text=text, source=f"tee:{id(self)}"))

    def write(self, text: str) -> None:
        with contextlib.suppress(*READER_GONE):
            self._primary.write(text)
        self._log(text)

    def write_unlogged(self, text: str) -> None:
        """Write display-only material without feeding any nested tee's log."""
        with contextlib.suppress(*READER_GONE):
            getattr(self._primary, "write_unlogged", self._primary.write)(text)

    def flush(self) -> None:
        with contextlib.suppress(*READER_GONE):
            self._primary.flush()
        sink = self._sink()
        if sink is not None:
            sink.flush()

    def isatty(self) -> bool:
        try:
            return bool(self._primary.isatty())
        except Exception:
            return False


class TranscriptTee(StreamTee):
    """The tee of the current transcript sink. The screen's
    folded blocks and held notices (`write_folded`, `write_notice`) pass
    through when the stream takes them; the log gets the whole block, and
    the notice when it is written."""

    def __init__(self, primary, sink_getter: Callable[[], TranscriptLogSink | None]) -> None:
        super().__init__(primary)
        self._sink_getter = sink_getter
        if callable(getattr(primary, "write_folded", None)):
            self.write_folded = self._write_folded
        if callable(getattr(primary, "write_notice", None)):
            self.write_notice = self._write_notice

    def _sink(self) -> TranscriptLogSink | None:
        return None if _stdio_unlogged.get() else self._sink_getter()

    def _write_folded(self, folded: str, whole: str) -> None:
        self._primary.write_folded(folded, whole)
        self._log(whole)

    def _write_notice(self, text: str) -> None:
        self._primary.write_notice(text)
        self._log(text)


class TranscriptSink:
    """The transcript log's record of a turn's output events: every traced tool
    call whole as it finishes, the streamed answer, and the lines selected by
    transcript stdio capture. It writes to the
    telemetry's ``transcript_log``, the one it had when the answer's turn
    began; a log without a method for a record (`ToolRecordsOnly` has no
    answer) skips that record. What the console draws does not change what is
    recorded."""

    def __init__(self, telemetry: Any) -> None:
        self._telemetry = telemetry
        # Per turn: [the log its answer goes to, an answer is being written].
        self._streams: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()

    def emit(self, event: Any) -> None:
        handler = getattr(self, f"_on_{event.name}", None)
        if handler is not None:
            handler(**dict(event.fields))

    def _plain(self, text: str, *, stderr: bool = False) -> None:
        log = getattr(self._telemetry, "transcript_log", None)
        stream = sys.stderr if stderr else sys.stdout
        seen = set()
        while stream is not None and id(stream) not in seen:
            seen.add(id(stream))
            if isinstance(stream, TranscriptTee) and stream._sink_getter() is log and log is not None:
                log.emit(output.event("transcript_plain", text=text, source=f"tee:{id(stream)}"))
                return
            stream = getattr(stream, "_primary", None)

    def _on_run_line(self, *, fields: list[str]) -> None:
        for row in run_line_rows(fields):
            self._plain(row + "\n")

    def _on_call_stats(self, **fields: Any) -> None:
        if (said := call_stats_fields(**fields)) is not None:
            self._plain(msgs.CALL_STATS.line(**said) + "\n")

    def _on_notice(self, *, message: msgs.Message, fields: dict, stderr: bool, flush: bool) -> None:
        self._plain(message.line(**fields) + "\n", stderr=stderr)

    def _on_subagent_start(self, **fields: Any) -> None:
        self._plain(msgs.SUBAGENT_STARTED.line(**subagent_started_fields(fields)) + "\n", stderr=True)

    def _on_subagent_end(self, **fields: Any) -> None:
        self._plain(msgs.SUBAGENT_FINISHED.line(**subagent_finished_fields(fields)) + "\n", stderr=True)

    def _on_network(self, *, level: int, line: Any, fallback: bool) -> None:
        if fallback and network_display.installed_sink is None:
            self._plain(network_display._net_line(line) + "\n", stderr=True)

    def _on_retry_wait(self, *, n: int, attempts: int, delay: float, error: BaseException, label: str) -> None:
        line = msgs.RETRY_WAIT.said(n=n, of=attempts, seconds=delay, failure=network_display.describe_failure(error))
        self._plain(network_display._net_line(network_display.LabelledLine(label, line) if label else line)
                    + "\n", stderr=True)

    def _on_retry_gave_up(self, *, n: int, error: BaseException, label: str) -> None:
        line = msgs.RETRY_GAVE_UP.said(n=n, failure=network_display.describe_failure(error))
        self._plain(network_display._net_line(network_display.LabelledLine(label, line) if label else line)
                    + "\n", stderr=True)

    def _on_tool_result(self, *, name: str, args: dict | None, result: Any, malformed: bool,
                        context: Any, traced: bool = True, **_fields: Any) -> None:
        if not traced:
            return
        write_plain = getattr(getattr(self._telemetry, "transcript_log", None), "write_plain", None)
        if not callable(write_plain):
            return
        settings = getattr(getattr(context or _toolkit.STOCK_CONTEXT, "config", None), "settings", None)
        level = tool_display.tools_level(settings)
        if level <= 0:
            return
        # Every call whole, at every level.
        # The log keeps no colour, so the exchange is rendered without any.
        record = tool_display.render_exchange(name, args, result, level=3, malformed=malformed,
                                              settings=settings, plain=True)
        write_plain(tool_display.for_transcript(record))

    def _on_stream_open(self, *, stream: Any) -> None:
        self._streams[stream] = [getattr(self._telemetry, "transcript_log", None), False]

    def _on_answer(self, *, stream: Any, text: str, suppressed: bool, **_fields: Any) -> None:
        if suppressed:
            return
        if stream not in self._streams:
            self._on_stream_open(stream=stream)
        record = self._streams[stream]
        record[1] = True
        write_chunk = getattr(record[0], "write_assistant_chunk", None)
        if callable(write_chunk):
            write_chunk(text)

    def _on_answer_end(self, *, stream: Any, suppressed: bool) -> None:
        record = self._streams.get(stream)
        if record is None or suppressed or not record[1]:
            return
        record[1] = False
        end_stream = getattr(record[0], "end_assistant_stream", None)
        if callable(end_stream):
            end_stream()


def open_log_sink(kind: Callable[[list, list[Path]], Any], paths: list[Path]) -> Any:
    """Each path opened for append in one ``kind`` of log sink; None when none
    opens: a bad log path degrades to no logging, never a crash."""
    files: list = []
    opened: list[Path] = []
    for path in paths:
        with contextlib.suppress(OSError):
            files.append(archive.open_log(path))
            opened.append(path)
    return kind(files, opened) if files else None


def sync_log_sink(telemetry: runtime.Telemetry, slot: str, kind: type, paths: list[Path]) -> None:
    """``telemetry``'s ``slot`` a ``kind`` of log sink open on exactly
    ``paths``: the one there when it already is, so a long session keeps one
    open handle, else a new one, and the old one closed."""
    old = getattr(telemetry, slot, None)
    if isinstance(old, kind) and old.paths == paths:
        return
    setattr(telemetry, slot, open_log_sink(kind, paths))
    if isinstance(old, kind):
        old.close()


def chat_log_path(cfg: Config, name: str, override: str | None, unsaved_root: Path) -> Path:
    """Where a chat's log ``name`` goes: in the chat's directory, or as
    `<chat>.log` in the directory ``override`` names. A run that saves no
    chat logs to `<agent>-<pid>.log` in ``override`` or ``unsaved_root``."""
    session = cfg.session_file
    if not session or Path(session) == Path(os.devnull):
        root = Path(override).expanduser() if override else unsaved_root
        return root / f"{cfg.agent_id}-{os.getpid()}.log"
    if override:
        return Path(override).expanduser() / f"{_session_store.chat_label(Path(session))}.log"
    return _session_store.chat_of(Path(session)) / name


def sync_transcript_sink(cfg: Config, live_settings: dict, telemetry: runtime.Telemetry) -> None:
    """The telemetry's transcript log open on the chat's `screen.log`
    (`chat_log_path`), or closed when TRANSCRIPT_LOG is off."""
    paths: list[Path] = []
    if _settings.live_bool_setting(live_settings, ("TRANSCRIPT_LOG",), getattr(cfg, "transcript_log", True)):
        override = _settings.live_optional_str_setting(
            live_settings, ("TRANSCRIPT_LOG_DIR",), getattr(cfg, "transcript_log_dir", None))
        paths = [chat_log_path(cfg, _paths.SCREEN_LOG, override, _paths.transcript_root() / cfg.agent_id)]
    sync_log_sink(telemetry, "transcript_log", TranscriptLogSink, paths)
    if (sink := transcript_sink(telemetry)) is not None:
        sink.settings = live_settings


def transcript_sink(telemetry: runtime.Telemetry):
    sink = getattr(telemetry, "transcript_log", None)
    return sink if isinstance(sink, TranscriptLogSink) else None


def enter_transcript_stdio(stack: contextlib.ExitStack, telemetry: runtime.Telemetry,
                           logged: Callable[[], bool] = lambda: True) -> None:
    """Tee stdout and stderr into the telemetry's transcript log; a write made
    while ``logged()`` is false is not logged."""
    def sink() -> TranscriptLogSink | None:
        return transcript_sink(telemetry) if logged() else None

    stack.enter_context(contextlib.redirect_stdout(TranscriptTee(sys.stdout, sink)))
    stack.enter_context(contextlib.redirect_stderr(TranscriptTee(sys.stderr, sink)))


@contextlib.contextmanager
def transcript_stdio(telemetry: runtime.Telemetry, logged: Callable[[], bool] = lambda: True):
    with contextlib.ExitStack() as stack:
        enter_transcript_stdio(stack, telemetry, logged)
        yield
