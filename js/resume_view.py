"""What a resumed session's last exchanges hold to draw."""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

from .control_sequences import clean
from .history_record import author, said


def content_text(content: Any) -> str:
    if not isinstance(content, list):
        return "" if content is None else str(content)
    return "\n".join(part["text"] for part in content
                     if isinstance(part, dict) and isinstance(part.get("text"), str))


def call_args(call: dict) -> tuple[str, dict]:
    """A recorded tool call's name and arguments, {} for what is no JSON object."""
    function = call.get("function") or {}
    raw = function.get("arguments")
    try:
        args = json.loads(raw) if isinstance(raw, str) else raw
    except json.JSONDecodeError:
        args = None
    return str(function.get("name") or "?"), args if isinstance(args, dict) else {}


def resume_parts(messages: list[dict], count: int) -> Iterator[tuple[str, Any]]:
    """The last `count` exchanges of `messages` in the order a turn drew
    them: ("user", text), ("reasoning", text), ("answer", text) and ("call",
    (name, args, result)), result None when none came back. An exchange starts
    at a user message that was not steered into a turn. User messages that js
    or an agent wrote are left out: the turn did not show them either."""
    messages = [message for message in messages if not message.get("resume_nudge")]
    starts = [i for i, message in enumerate(messages)
              if message.get("role") == "user" and not message.get("steered")]
    if count <= 0 or not starts:
        return
    tail = messages[starts[-min(count, len(starts))]:]
    results = {message.get("tool_call_id"): content_text(message.get("content")) for message in tail
               if message.get("role") == "tool" and message.get("tool_call_id")}
    for message in tail:
        role = message.get("role")
        text = clean(content_text(said(message))).strip("\n")
        if role == "user":
            if author(message) is None:
                yield "user", text
        elif role == "assistant":
            if message.get("reasoning_content"):
                yield "reasoning", message["reasoning_content"]
            if text.strip():
                yield "answer", text + "\n"
            for call in message.get("tool_calls") or []:
                yield "call", (*call_args(call), results.get(call.get("id")))

