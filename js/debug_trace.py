"""The request trace of --debug-file. A write that fails ends the trace, never the turn."""

from __future__ import annotations

import contextlib
import json
import sys
from pathlib import Path
from typing import Any

import ai
from ai.models.core import params as ai_params

from . import output


class DebugTraceSink:
    """The --debug-file, open to append, one system call a write. It stands in
    for a stdout-like stream, so it can also receive the turn's redirected output."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._file = open(path, "ab", buffering=0)  # noqa: SIM115 - close() closes it

    def write(self, text: str) -> None:
        if self._file.closed:
            return
        try:
            self._file.write(text.encode("utf-8", "backslashreplace"))
        except (OSError, ValueError) as exc:
            self.close()
            output.failed_once(f"debug trace {self._file.name}", exc)

    def flush(self) -> None:
        pass

    def isatty(self) -> bool:
        return False

    def close(self) -> None:
        with contextlib.suppress(OSError):
            self._file.close()


def open_trace(path: str | Path | None) -> DebugTraceSink | None:
    try:
        return DebugTraceSink(Path(path).expanduser()) if path else None
    except OSError as exc:
        output.failed_once(f"debug trace {path}", exc)
        return None


class StderrTee:
    def __init__(self, sink: DebugTraceSink) -> None:
        self._stderr = sys.stderr
        self._trace = sink
        self.flush = self._stderr.flush
        self.isatty = self._stderr.isatty

    def write(self, text: str) -> None:
        self._stderr.write(text)
        self._trace.write(text)


def _debug_json(value: Any) -> str:
    return json.dumps(value, indent=2, default=str, ensure_ascii=False)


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
    """The request js hands the SDK, not its wire format, with nothing clipped:
    the messages from ``dump_from`` on, and for ``dump_schemas`` (once a turn)
    the system prompt as text and the tools."""
    try:
        tools = tools or []
        header = {
            "model_id": model_id,
            "provider_id": provider_id,
            "base_url": provider_base_url or "provider-default",
            "message_count": len(messages),
            "tool_count": len(tools),
            "tool_names": [tool.name for tool in tools],
        }
        if params is not None:
            header["params"] = str(params)
        blocks = ["\n━━ REQUEST (model_client) ━━", _debug_json(header)]
        if dump_schemas:
            system = [part.text for message in messages[:1] if message.role == "system" for part in message.parts]
            schemas = [{"name": tool.name, "description": tool.spec.description, "parameters": tool.spec.params}
                       for tool in tools]
            blocks += ["── SYSTEM PROMPT (unclipped) ──", "\n".join(system),
                       f"── TOOL SCHEMAS ({len(tools)}) ──", _debug_json(schemas)]
        sent = [message.model_dump(mode="json", fallback=str) for message in messages[dump_from:]]
        blocks += [f"── MESSAGES (+{len(sent)}) ──", _debug_json(sent)]
        sink.write("\n".join(blocks) + "\n")
    except Exception as exc:
        output.failed_once("debug trace", exc)
