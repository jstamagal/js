"""Render the network channel's notices and failures."""

from __future__ import annotations

import contextlib
import json
import socket
import sys
from collections.abc import Callable
from dataclasses import dataclass

import ai
import httpx2

from . import display, fset, messages as msgs, provider_errors, routing
from .text_bytes import elide


@dataclass(frozen=True)
class LabelledLine:
    label: str
    line: object


def draw(line: str, *, debug: bool = False, fallback: bool = False) -> None:
    """Draw a network notice through the installed channel or its stderr
    ``fallback``; one marked ``debug``, of no turn's, only while DEBUG is on."""
    if debug and not fallback and not display.debugging():
        return
    if installed_sink is not None:
        with contextlib.suppress(Exception):  # a display failure never fails the request
            installed_sink(_net_line(line))
    elif fallback:
        shown = msgs.for_stream(_net_line(line), sys.stderr)
        display.between_answers(lambda: print(shown, file=sys.stderr, flush=True))


# The line of the wait being counted, from its seconds; None when none.
_countdown = None


def countdown_start(line_for, seconds: float) -> None:
    """Count a wait (a retry down, a first byte up) on one stderr row,
    redrawn in place and erased when it ends. Only on a terminal with no
    channel installed (`js -p`): the REPL's status bar counts both."""
    global _countdown
    if installed_sink is not None or not msgs.is_terminal(sys.stderr):
        return
    _countdown = line_for
    countdown_tick(seconds)


def counting() -> bool:
    """Whether a wait is being counted on its stderr row."""
    return _countdown is not None


def countdown_tick(seconds: float) -> None:
    if _countdown is not None:
        sys.stderr.write("\r\033[2K" + msgs.for_stream(_net_line(_countdown(seconds)), sys.stderr))
        sys.stderr.flush()


def countdown_end() -> None:
    global _countdown
    if _countdown is not None:
        _countdown = None
        sys.stderr.write("\r\033[2K")
        sys.stderr.flush()


def said_line(line: object) -> msgs.Said:
    """A network line as the entry that shows it."""
    if isinstance(line, LabelledLine):
        line = msgs.NET_LABELLED.said(label=line.label,
                                      text=line.line if isinstance(line.line, msgs.Said) else str(line.line))
    return line if isinstance(line, msgs.Said) else msgs.NET_LINE.said(text=line)


def _net_line(line: str) -> str:
    """A network line on the screen: its entry's runs."""
    said = said_line(line)
    return fset.to_ansi(said.message.runs(**said.fields))


def describe_failure(exc: BaseException, *, whole: bool = False) -> msgs.Said:
    """One line naming a failed model request: status and the server's own
    words, js's own timeout, DNS, timeout or connect; cut to a line unless
    ``whole``. A `said()` entry: NET_STATUS_FAILURE or NET_FAILURE."""
    chain = provider_errors.error_chain(exc)
    for err in chain:
        status = provider_errors.error_status(err)
        if status is None:
            status = getattr(err, "status_code", None)
        if isinstance(status, int):
            said = provider_errors.error_message(err)
            return msgs.NET_STATUS_FAILURE.said(status=msgs.NET_FAILURE_STATUS.said(status=status),
                                                reason=said if whole else _capped(said))
    for err in chain:
        if isinstance(err, provider_errors.RequestTimeoutError):
            return _failure(msgs.NET_TIMEOUT, _one_line(err))
    host = next((h for h in (_request_host(e) for e in chain) if h), "")
    for err in chain:
        text = str(err)
        if isinstance(err, socket.gaierror) or any(needle in text for needle in (
            "Name or service not known", "nodename nor servname",
            "Temporary failure in name resolution", "No address associated with hostname",
        )):
            return _failure(msgs.NET_DNS_FAILURE, host)
    for err in chain:
        if isinstance(err, (httpx2.TimeoutException, TimeoutError)):
            return _failure(msgs.NET_TIMEOUT, host)
    for err in chain:
        if isinstance(err, (httpx2.TransportError, ConnectionError)):
            return _failure(msgs.NET_CONNECT_FAILED, f"{host} {_one_line(err)}".strip())
    return msgs.NET_FAILURE.said(kind=msgs.NET_FAILURE_TYPE.said(name=type(exc).__name__), detail=_one_line(exc))


def of_model(exc: BaseException, failure: msgs.Said) -> msgs.Said:
    """``failure`` after the model whose request failed with ``exc``."""
    verdict = provider_errors.verdict(exc)
    return failure if verdict is None else msgs.FAILURE_OF_MODEL.said(model=verdict.model, failure=failure)


_DETAIL_WIDTH = 160


def _one_line(err: BaseException) -> str:
    """``err`` as one capped line: a provider error often carries a
    multi-line JSON body, and the failure is one banner line. Whitespace runs,
    newlines included, become one space, so a JSON body still reads."""
    return _capped(str(err)).rstrip(".")


def _capped(text: str) -> str:
    return elide(" ".join(text.split()), _DETAIL_WIDTH)


def _failure(kind: msgs.Message, detail: str) -> msgs.Said:
    """A failure line: the kind of failure, then what it names."""
    return msgs.NET_FAILURE.said(kind=kind.said(), detail=detail)


def _request_host(err: BaseException) -> str:
    try:
        request = err.request  # httpx2 raises RuntimeError when none is attached
    except Exception:  # noqa: BLE001
        return ""
    return getattr(getattr(request, "url", None), "host", "") or ""


def failure_text(e: BaseException) -> str:
    """What ``e`` says for itself: a provider's own one-line message as it is,
    a failed model request as `describe_failure` has it, any other error
    after its kind; a `said()` entry inside keeps its format (`msgs.of_error`)."""
    said = msgs.of_error(e)
    if isinstance(e, (routing.ProviderNotLoggedInError, msgs.AskedWrong)):
        return said
    judged = provider_errors.verdict(e) is not None
    if isinstance(e, ai.ProviderStatusError) or judged and (
            isinstance(e, (ai.ProviderAPIError, httpx2.TransportError)) or provider_errors.error_status(e) is not None):
        failure = describe_failure(e, whole=True)
        added = getattr(e, "added", "")
        return failure if not added else msgs.NET_LINE.said(text=f"{str(failure).rstrip('.')}. {added}")
    if judged and isinstance(e, ValueError):
        return said
    return msgs.ERROR_OF_KIND.said(kind=type(e).__name__, error=said)


def error_text(e: BaseException) -> str:
    """``e`` for the line that ends a run or a turn: `failure_text`, and for a
    failed model request the model before it and what js does after it."""
    from . import failures

    verdict, text = provider_errors.verdict(e), failure_text(e)
    if verdict is None:
        return text
    limited = verdict.login is not None and verdict.answer == failures.SWITCH
    return msgs.FAILURE_ENDS.said(
        failure=of_model(e, text),
        ends=msgs.FAILURE_LOGIN_LIMITED.said(login=verdict.login[0]) if limited else verdict.stopped or msgs.FAILURE_STOPPED.said())


def error_payload(error: BaseException) -> dict[str, object]:
    """What the `error` event says of ``error``: the line that ends the turn
    (`error_text`), and as ``body`` all a provider sent with its refusal."""
    payload = {"error": msgs.words_of(error_text(error)), "retryable": getattr(error, "is_retryable", False)}
    if body := getattr(error, "body", None):
        payload["body"] = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False, default=str)
    return payload


# Where network lines go: the REPL's scrollback; None is stderr.
installed_sink: Callable[[str], None] | None = None


def install_sink(sink: Callable[[str], None] | None) -> None:
    global installed_sink
    installed_sink = sink
