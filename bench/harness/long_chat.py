"""A long chat for the ``longchat`` scenario: its messages, and the replay
that draws them on a REPL screen through the events a live turn emits.

The stock chat is made up, seeded, and has the mix of a real hour-long chat
(a REPL session of 2026-11-29: 119 user lines, 226 replies, 163 of them
reasoning first, 114 answers with 22 tables and 12 code blocks, 174 tool
calls whose results run from a line to 50 KB). ``JS_BENCH_LONGCHAT_SESSION``
names a ``session.jsonl`` to replay instead; it is only read.
"""

from __future__ import annotations

import asyncio
import json
import random
from pathlib import Path
from typing import Any

# One chat's worth, as the session above has it.
USER_LINES = 119
REPLIES = 226
REASONING_SHARE = 163 / 226
ANSWER_SHARE = 114 / 226
TABLE_SHARE = 22 / 114
CODE_SHARE = 12 / 114
TOOL_CALLS = 174
TOOL_MIX = (("shell", 84), ("task", 59), ("kernel", 29), ("fetch", 1), ("read", 1))

_WORDS = ("the scrollback keeps each block as it was drawn and a fold redraws only the rows that change "
          "while the window follows its tail and the model streams reasoning about tabs spaces tables "
          "and the cost of every frame on a terminal that is two hundred columns wide").split()


def _sentence(rng: random.Random, words: int) -> str:
    text = " ".join(rng.choice(_WORDS) for _ in range(words))
    return text[0].upper() + text[1:] + "."


def _paragraph(rng: random.Random, sentences: int) -> str:
    return " ".join(_sentence(rng, rng.randint(8, 22)) for _ in range(sentences))


def _answer(rng: random.Random) -> str:
    parts = [_paragraph(rng, rng.randint(1, 4))]
    if rng.random() < TABLE_SHARE:
        rows = rng.randint(3, 9)
        parts.append("| what | before | after | note |\n|---|---|---|---|\n" + "\n".join(
            f"| `{rng.choice(_WORDS)}_{i}` | {rng.randint(1, 5000)} ms | {rng.randint(1, 50)} ms | "
            f"{_sentence(rng, rng.randint(3, 12))} |" for i in range(rows)))
    if rng.random() < CODE_SHARE:
        parts.append("```python\n" + "\n".join(
            f"def {rng.choice(_WORDS)}_{i}(x):\n    return x + {i}  # {_sentence(rng, 5)}" for i in range(rng.randint(2, 8)))
            + "\n```")
    if rng.random() < 0.4:
        parts.append("\n".join(f"- **{rng.choice(_WORDS)}**: {_sentence(rng, rng.randint(5, 18))}"
                               for _ in range(rng.randint(2, 6))))
    return "\n\n".join(parts)


def _output_lines(rng: random.Random) -> int:
    """Lines of one tool result: mostly a screenful, now and then thousands."""
    return max(1, min(1500, int(rng.lognormvariate(2.6, 1.4))))


def _tool(rng: random.Random, name: str, n: int) -> tuple[dict, str]:
    lines = _output_lines(rng)
    if name == "shell":
        command = f"cd ~/js && rg -n {rng.choice(_WORDS)} js/ | head -{lines}"
        body = "\n".join(f"js/{rng.choice(_WORDS)}_{i % 40}.py:{i + 1}:    {_sentence(rng, rng.randint(4, 14))}"
                         for i in range(lines))
        return ({"command": command, "description": _sentence(rng, 5)},
                f"shell=/usr/bin/bash\nexit=0\n--- stdout ---\n{body}\n")
    if name == "task":
        return ({"agent": "coder", "prompt": _paragraph(rng, 3)}, _answer(rng) + "\n\n" + _paragraph(rng, lines // 4 + 1))
    if name == "kernel":
        code = "\n".join(f"x{i} = {rng.choice(_WORDS)}({i})" for i in range(rng.randint(2, 12)))
        return {"code": code}, "\n".join(f"{i}: {_sentence(rng, 6)}" for i in range(lines))
    if name == "read":
        return ({"file_path": f"js/{rng.choice(_WORDS)}.py"},
                "\n".join(f"{i + 1}|    return {rng.choice(_WORDS)}({i})" for i in range(lines)))
    return {"url": f"https://example.com/{n}"}, _paragraph(rng, lines // 3 + 1)


def synthetic(scale: int = 1, seed: int = 166) -> list[dict]:
    """``scale`` chats' worth of messages in the session's message form."""
    rng = random.Random(seed)
    tools = [name for name, count in TOOL_MIX for _ in range(count)]
    messages: list[dict] = []
    calls = 0
    for _ in range(scale):
        rng.shuffle(tools)
        pending = list(tools)
        replies_left, users_left = REPLIES, USER_LINES
        while users_left:
            messages.append({"role": "user", "content": _sentence(rng, rng.randint(6, 40))})
            steps = max(1, round(replies_left / users_left))
            users_left -= 1
            for step in range(steps):
                replies_left -= 1
                reply: dict[str, Any] = {"role": "assistant", "content": ""}
                if rng.random() < REASONING_SHARE:
                    reply["reasoning_content"] = _paragraph(rng, rng.randint(2, 7))
                last = step == steps - 1
                if last or rng.random() < ANSWER_SHARE / 2:
                    reply["content"] = _answer(rng)
                if not last and pending:
                    batch = [pending.pop() for _ in range(min(len(pending), rng.choice((1, 1, 1, 2, 3))))]
                    results = []
                    reply["tool_calls"] = []
                    for name in batch:
                        calls += 1
                        args, result = _tool(rng, name, calls)
                        call_id = f"call_{calls}"
                        reply["tool_calls"].append({"id": call_id, "type": "function",
                                                    "function": {"name": name, "arguments": json.dumps(args)}})
                        results.append({"role": "tool", "tool_call_id": call_id, "name": name, "content": result})
                    messages.append(reply)
                    messages.extend(results)
                    continue
                messages.append(reply)
    return messages


def from_session(path: Path, scale: int = 1) -> list[dict]:
    """The messages of a saved chat, ``scale`` times over."""
    messages = []
    with path.open(encoding="utf-8") as lines:
        for line in lines:
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if record.get("kind") == "message" and isinstance(record.get("message"), dict):
                messages.append(record["message"])
    return messages * scale


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(part.get("text", "") for part in content if isinstance(part, dict))
    return ""


def _pieces(text: str, size: int) -> list[str]:
    return [text[i:i + size] for i in range(0, len(text), size)] or [""]


async def replay(telemetry: Any, messages: list[dict], *, chunk: int = 400) -> None:
    """Draw ``messages`` as the turns that made them drew them: each user
    line echoed, each reply's reasoning and answer streamed in pieces of
    ``chunk`` characters, and each tool call through the turn's tool trace
    with its result. ``telemetry`` carries the screen's factories."""
    from js import console, output

    results = {m.get("tool_call_id"): m for m in messages if m.get("role") == "tool"}

    def emit(name: str, **fields: Any) -> None:
        with output.LOCK:
            console.emit_event(telemetry, name, **fields)

    for message in messages:
        role = message.get("role")
        if role == "user":
            console.settle_tool_trace(telemetry)
            emit("user_echo", text=_text(message.get("content"))[:2000])
        elif role == "assistant":
            stream = output.Key()
            emit("stream_open", stream=stream)
            reasoning = message.get("reasoning_content") or ""
            if reasoning:
                for piece in _pieces(reasoning, chunk):
                    emit("reasoning", stream=stream, text=piece, level=1, suppressed=False)
            answer = _text(message.get("content"))
            emit("answer_started", stream=stream, suppressed=False)
            if reasoning:
                emit("reasoning_end", stream=stream, tokens=len(reasoning) // 4)
            if answer.strip():
                for piece in _pieces(answer, chunk):
                    emit("answer", stream=stream, text=piece, markdown=True, suppressed=False)
                emit("answer_end", stream=stream, suppressed=False)
            for call in message.get("tool_calls") or ():
                function = call.get("function") or {}
                name = function.get("name") or "shell"
                try:
                    args = json.loads(function.get("arguments") or "{}")
                except ValueError:
                    args = {}
                key = console.trace_call(telemetry, None, name, args)
                result = results.get(call.get("id"))
                if result is not None:
                    console.trace_result(telemetry, None, name, _text(result.get("content")), args=args, exchange=key)
        # The writers queue their changes on the loop; let it apply them.
        await asyncio.sleep(0)
    console.settle_tool_trace(telemetry)
    await asyncio.sleep(0)
