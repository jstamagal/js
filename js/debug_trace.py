"""The request trace of --debug-file: the unclipped system prompt, the full
tool-schema JSON and the messages of each call. It is far too large for the
terminal, so it goes to that file only. A write that fails ends the trace,
never the turn."""

from __future__ import annotations

import contextlib
import json
import sys
import threading
from pathlib import Path
from typing import Any

import ai
from ai.models.core import params as ai_params

from . import output


class DebugTraceSink:
    """The --debug-file, open to append. It stands in for a stdout-like stream,
    so it can also receive the turn's redirected output."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._file = open(path, "a", encoding="utf-8", errors="backslashreplace")  # noqa: SIM115 - close() closes it
        self._lock = threading.Lock()

    def write(self, text: str) -> None:
        failed = None
        with self._lock:
            if self._file.closed:
                return
            try:
                self._file.write(text)
                self._file.flush()
            except (OSError, ValueError) as exc:
                failed = exc
                with contextlib.suppress(OSError):
                    self._file.close()
        # Reported after the lock is released: the report can be written back into this sink.
        if failed is not None:
            output.failed_once(f"debug trace {self._file.name}", failed)

    def flush(self) -> None:
        """Every write is flushed as it is made."""

    def isatty(self) -> bool:
        return False

    def close(self) -> None:
        with self._lock, contextlib.suppress(OSError):
            self._file.close()


def open_trace(path: str | Path | None) -> DebugTraceSink | None:
    """The trace open on ``path``; None without one, or when it does not open."""
    if not path:
        return None
    try:
        return DebugTraceSink(Path(path).expanduser())
    except OSError as exc:
        output.failed_once(f"debug trace {path}", exc)
        return None


class StderrTee:
    """stderr, where TRACE shows the concise trace as the model runs, and the
    --debug-file that keeps a copy."""

    def __init__(self, sink: DebugTraceSink) -> None:
        self._stderr = sys.stderr
        self._trace = sink

    def write(self, text: str) -> None:
        self._stderr.write(text)
        self._trace.write(text)

    def flush(self) -> None:
        self._stderr.flush()

    def isatty(self) -> bool:
        return self._stderr.isatty()


def _debug_json(value: Any) -> str:
    return json.dumps(value, indent=2, default=str, ensure_ascii=False)


def _message_to_debug(msg: ai.messages.Message) -> Any:
    """Best-effort full serialization of one outgoing message. Never raises."""
    try:
        return msg.model_dump(mode="json")
    except Exception:
        parts = []
        for part in getattr(msg, "parts", None) or []:
            parts.append(
                {k: getattr(part, k) for k in ("text", "tool_name", "tool_args", "tool_call_id")
                 if hasattr(part, k)}
            )
        return {"role": getattr(msg, "role", "?"), "parts": parts}


def _tool_to_debug(tool: ai.types.tools.Tool) -> dict:
    spec = getattr(tool, "spec", None)
    return {
        "name": getattr(tool, "name", "?"),
        "description": getattr(spec, "description", ""),
        "parameters": getattr(spec, "params", {}),
    }


def emit_request_trace(
    *,
    sink: Any,
    model_id: str,
    provider_id: str | None,
    provider_base_url: str | None,
    params: ai_params.InferenceRequestParams | None,
    messages: list[ai.messages.Message],
    tools: list[ai.types.tools.Tool] | None,
    dump_schemas: bool,
    dump_from: int,
) -> None:
    """Byte-honest dump of the request as it leaves js for the SDK: the resolved
    provider/model/params, and — once per turn — the unclipped system prompt and
    FULL tool spec JSON (descriptions and all), then the messages newly sent this
    call. This is the instrument the tool-contract audit reads, so it must not
    clip or summarize. Never raises: a debug trace may not break a turn.

    Written ONLY to ``sink`` (--debug-file), never to stdout —
    this dump is far too large for the terminal. If ``sink`` is None it is a no-op.

    Note: for custom providers this shows the request js hands the SDK,
    including the resolved base_url — the provider's own in-SDK reshaping to its
    wire format happens downstream and is not captured here.
    """
    if sink is None:
        return
    try:
        header = {
            "model_id": model_id,
            "provider_id": provider_id,
            "base_url": provider_base_url or "provider-default",
            "message_count": len(messages),
            "tool_count": len(tools) if tools else 0,
            "tool_names": [tool.name for tool in tools] if tools else [],
        }
        if params is not None:
            try:
                header["params"] = params.model_dump(mode="json")
            except Exception:
                header["params"] = str(params)
        blocks = ["\n━━ REQUEST (model_client) ━━", _debug_json(header)]
        if dump_schemas:
            sys_txt = ""
            if messages and getattr(messages[0], "role", None) == "system":
                first_parts = getattr(messages[0], "parts", None) or []
                sys_txt = getattr(first_parts[0], "text", "") if first_parts else ""
            blocks.append("── SYSTEM PROMPT (unclipped) ──")
            blocks.append(sys_txt)
            blocks.append(f"── TOOL SCHEMAS ({len(tools) if tools else 0}) ──")
            blocks.append(_debug_json([_tool_to_debug(t) for t in (tools or [])]))
        new_msgs = messages[dump_from:] if dump_from else messages
        blocks.append(f"── MESSAGES (+{len(new_msgs)}) ──")
        blocks.append(_debug_json([_message_to_debug(m) for m in new_msgs]))
        sink.write("\n".join(blocks) + "\n")
    except Exception:
        pass
