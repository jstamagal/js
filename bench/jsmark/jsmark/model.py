"""The scripted model: an OpenAI-compatible chat-completions server that
answers what the prompt tells it to, so nothing calls a real model and every
run repeats exactly.

    python -m jsmark.model --log FILE          # prints its port, serves until killed

Standard library only; it runs in a process of its own, off the cores js is
given. A conversation is scripted by a directive in its last user message
(for a subagent, its first): ``jsmark:VERB key=value ...`` on one line.

    (none)                          a one-line answer, ``jsmark-answer m=N``: N the messages sent
    answer n=20 rate=0 kind=plain   n chunks: plain, structure, table or code;
                                    rate chunks a second (0: flat out)
    reason n=20 rate=0 then=answer  reasoning chunks, then an answer
    call b64=<json>                 one tool call (``{"name", "arguments"}``, or
                                    a list of them for a batch), then ``jsmark-done``
    calls b64=<json> rounds=N       the same call(s) N rounds in a row
    worker id=W rounds=N chunks=C rate=R sleep=S fail=1 nest=D agent=A
                                    a subagent: N rounds of C chunks at R a second
                                    and a shell call each, S seconds of pause
                                    before its answer; fail=1 answers HTTP 500;
                                    nest=D starts one worker of its own, D-1 deep
    fail                            HTTP 500

Every request is one line of ``--log``: ``{"t0", "t1", "agent", "verb"}``,
CLOCK_MONOTONIC nanoseconds from its arrival to the end of its stream, so a
mark can take model time out of what it measures. ``--events`` gets one line
``{"tag", "t"}`` for each chunk that opens with a tag (``jsmark-0007``) as it
is sent, so REPL Mark can time each chunk from the model to the screen.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import re
import sys
import time

TAG = re.compile(r"[A-Za-z][\w.]*-\d{4}")
FILLER = "lorem ipsum dolor sit amet consectetur adipiscing elit sed do eiusmod tempor "


def directive(text: str) -> tuple[str, dict[str, str]] | None:
    at = text.find("jsmark:")
    if at < 0:
        return None
    line = text[at + len("jsmark:"):].splitlines()[0].strip() if text[at + 7:].strip() else ""
    words = line.split()
    if not words:
        return None
    return words[0], dict(w.split("=", 1) for w in words[1:] if "=" in w)


def encode(value) -> str:
    return base64.urlsafe_b64encode(json.dumps(value).encode()).decode()


def decode(text: str):
    return json.loads(base64.urlsafe_b64decode(text.encode()).decode())


def _text(message: dict) -> str:
    content = message.get("content")
    if isinstance(content, list):
        return " ".join(str(p.get("text") or "") for p in content if isinstance(p, dict))
    return str(content or "")


def piece(tag: str, index: int, size: int) -> str:
    head = f"{tag}-{index:04d} "
    return head + (FILLER * (size // len(FILLER) + 2))[: max(0, size - len(head) - 1)] + " "


def chunks(kind: str, n: int, tag: str, size: int = 48) -> list[str]:
    """The answer chunks of each kind, every one tagged so a screen can find it."""
    out: list[str] = []
    if kind == "plain":
        for i in range(n):
            out.append(piece(tag, i, size) + ("\n\n" if i % 6 == 5 else ""))
    elif kind == "structure":
        forms = ("## {t} heading\n\n", "- {t} list item\n", "1. {t} numbered\n", "> {t} quoted line\n\n",
                 "[{t} link](https://example.invalid/{i})\n\n", "\n---\n\n", "**{t} bold** and *italic*\n\n")
        for i in range(n):
            out.append(forms[i % len(forms)].format(t=f"{tag}-{i:04d}", i=i))
    elif kind in ("table", "wide-table"):
        cols = 3 if kind == "table" else 9
        out.append("\n| " + " | ".join(f"col{c}" for c in range(cols)) + " |\n|" + "---|" * cols + "\n")
        for i in range(n):
            out.append("| " + " | ".join(f"{tag}-{i:04d}" if c == 0 else FILLER[: 12 + 4 * c].strip()
                                         for c in range(cols)) + " |\n")
        out.append("\n")
    elif kind in ("code", "code-plain"):
        out.append("\n```python\n" if kind == "code" else "\n```\n")
        for i in range(n):
            out.append(f"x_{i} = '{tag}-{i:04d}'  # {FILLER[:40]}\n")
        out.append("```\n")
    out.append(f"\n{tag}-end\n")
    return out


def _reminder(message: dict) -> bool:
    """A user message js put in the conversation itself: a `<js-reminder>`."""
    return _text(message).lstrip().startswith("<js-reminder>")


class Script:
    def __init__(self, log: str, events: str = "") -> None:
        self.log = open(log, "a", encoding="utf-8") if log else None  # noqa: SIM115 - closed with the process
        self.events = open(events, "a", encoding="utf-8") if events else None  # noqa: SIM115
        self.count = 0

    def sent(self, text: str, t: int) -> None:
        """Log that the chunk ``text`` was sent at ``t`` (monotonic ns)."""
        if self.events is None:
            return
        found = TAG.search(text[:60])
        if found is not None:
            self.events.write(json.dumps({"tag": found[0], "t": t}) + "\n")
            self.events.flush()

    def note(self, t0: int, agent: str, verb: str) -> None:
        if self.log is not None:
            self.log.write(json.dumps({"t0": t0, "t1": time.monotonic_ns(), "agent": agent, "verb": verb}) + "\n")
            self.log.flush()

    def plan(self, body: dict) -> tuple[str, list[tuple]]:
        """(agent, steps): steps are ("text"|"reasoning", chunk), ("pause", s),
        ("calls", [(name, arguments)]) or ("fail",)."""
        messages = body.get("messages") or []
        # A message js steers in on its own (the board's `<js-reminder>`) is
        # not the operator's: the directive is in the last one that is.
        users = [m for m in messages if m.get("role") == "user" and not _reminder(m)]
        first = directive(_text(users[0])) if users else None
        agent = (first[1].get("id") if first and first[0] == "worker" else "") or "main"
        if first is not None and first[0] == "worker":
            return agent, self.worker(first[1], messages)
        found = directive(_text(users[-1])) if users else None
        if found is None:
            # how many messages it was sent: a resumed chat proves which chat it is
            return agent, [("text", f"jsmark-answer m={len(messages)}")]
        verb, opts = found
        rounds = 0
        for m in reversed(messages):
            if m.get("role") == "user" and not _reminder(m):
                break
            if m.get("role") == "assistant" and m.get("tool_calls"):
                rounds += 1
        tag = opts.get("tag", "jsmark")
        rate = float(opts.get("rate", "0"))
        gap = 1.0 / rate if rate > 0 else 0.0
        if verb == "fail":
            return agent, [("fail",)]
        if verb in ("call", "calls"):
            if rounds < int(opts.get("rounds", "1")):
                calls = decode(opts["b64"])
                calls = calls if isinstance(calls, list) else [calls]
                return agent, [("calls", [(c["name"], c.get("arguments", {})) for c in calls])]
            return agent, [("text", f"{tag}-done")]
        if verb in ("answer", "reason"):
            steps: list[tuple] = []
            if verb == "reason":
                for i in range(int(opts.get("n", "20"))):
                    steps += [("reasoning", piece(f"{tag}r", i, 48))] + ([("pause", gap)] if gap else [])
            kind = opts.get("kind", "plain")
            for c in chunks(kind, int(opts.get("n", "20")) if verb == "answer" else int(opts.get("answer", "3")), tag):
                steps += [("text", c)] + ([("pause", gap)] if gap else [])
            return agent, steps
        return agent, [("text", f"jsmark: no directive {verb}")]

    def worker(self, opts: dict, messages: list[dict]) -> list[tuple]:
        done = sum(1 for m in messages if m.get("role") == "assistant" and m.get("tool_calls"))
        tag = opts.get("id", "worker")
        if opts.get("fail") == "1":
            return [("fail",)]
        nest = int(opts.get("nest", "0"))
        steps: list[tuple] = []
        if nest > 0 and done == 0:
            child = {k: v for k, v in opts.items() if k not in ("nest", "id")}
            spec = " ".join(f"{k}={v}" for k, v in child.items())
            text = f"jsmark:worker id={tag}.n{nest - 1} nest={nest - 1} {spec}"
            args = {"tasks": [text], "labels": [f"{tag} child"]}
            if opts.get("agent"):
                args["agent_id"] = opts["agent"]
            return [("calls", [("task", args)])]
        rounds = int(opts.get("rounds", "1"))
        start = 1 if nest > 0 else 0
        rate = float(opts.get("rate", "0"))
        n = int(opts.get("chunks", "4"))
        for i in range(n):
            steps.append(("text", piece(f"{tag}r{done}", i, 40)))
            if rate > 0:
                steps.append(("pause", 1.0 / rate))
        if done - start < rounds:
            return steps + [("calls", [("shell", {"command": f"echo {tag}-{done}"})])]
        sleep = float(opts.get("sleep", "0"))
        if sleep:
            steps.append(("pause", sleep))
        return steps + [("text", f"{tag}-finished")]


def _sse(obj: dict) -> bytes:
    return b"data: " + json.dumps(obj, separators=(",", ":")).encode() + b"\n\n"


async def _stream(writer: asyncio.StreamWriter, script: Script, body: dict, t0: int) -> None:
    script.count += 1
    rid = f"chatcmpl-{script.count}"
    agent, steps = script.plan(body)
    if steps and steps[0][0] == "fail":
        payload = b'{"error": {"message": "jsmark scripted failure", "type": "server_error"}}'
        writer.write(b"HTTP/1.1 500 Internal Server Error\r\nContent-Type: application/json\r\n"
                     + f"Content-Length: {len(payload)}\r\nConnection: close\r\n\r\n".encode() + payload)
        await writer.drain()
        script.note(t0, agent, "fail")
        return
    base = {"id": rid, "object": "chat.completion.chunk", "created": int(time.time()), "model": body.get("model")}

    def chunk(delta: dict, finish: str | None = None) -> bytes:
        return _sse({**base, "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]})

    writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nCache-Control: no-cache\r\n"
                 b"Connection: close\r\n\r\n")
    writer.write(chunk({"role": "assistant", "content": ""}))
    calls: list = []
    tokens = 0
    for step in steps:
        if step[0] == "pause":
            await writer.drain()
            await asyncio.sleep(step[1])
            continue
        if step[0] == "calls":
            calls = step[1]
            continue
        kind, text = step
        # stamped before it is written: js can read and draw it before a stamp taken after
        sent_at = time.monotonic_ns()
        writer.write(chunk({"reasoning_content": text} if kind == "reasoning" else {"content": text}))
        if script.events is not None:
            await writer.drain()
            script.sent(text, sent_at)
        tokens += 1
    for index, (name, arguments) in enumerate(calls):
        writer.write(chunk({"tool_calls": [{"index": index, "id": f"call_{script.count}_{index}", "type": "function",
                                            "function": {"name": name, "arguments": json.dumps(arguments)}}]}))
    writer.write(chunk({}, "tool_calls" if calls else "stop"))
    writer.write(_sse({**base, "choices": [], "usage": {"prompt_tokens": 1000, "completion_tokens": tokens + 1,
                                                         "total_tokens": 1001 + tokens}}))
    writer.write(b"data: [DONE]\n\n")
    await writer.drain()
    script.note(t0, agent, "calls" if calls else "answer")


async def _handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, script: Script) -> None:
    try:
        head = await reader.readuntil(b"\r\n\r\n")
        lines = head.decode("latin-1").split("\r\n")
        method, path = lines[0].split(" ")[:2]
        length = next((int(line.split(":", 1)[1]) for line in lines if line.lower().startswith("content-length:")), 0)
        raw = await reader.readexactly(length) if length else b""
        # Model time starts once the request is in: sending it is js's time.
        t0 = time.monotonic_ns()
        if method == "GET" or not path.endswith("/chat/completions"):
            payload = json.dumps({"object": "list", "data": [{"id": "fake", "object": "model"}]}).encode()
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                         + f"Content-Length: {len(payload)}\r\nConnection: close\r\n\r\n".encode() + payload)
            await writer.drain()
        else:
            await _stream(writer, script, json.loads(raw or b"{}"), t0)
    except (asyncio.IncompleteReadError, ConnectionError):
        pass
    finally:
        try:
            writer.close()
        except Exception:  # noqa: BLE001
            pass


async def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--log", default="")
    ap.add_argument("--events", default="")
    args = ap.parse_args(argv)
    script = Script(args.log, args.events)
    server = await asyncio.start_server(lambda r, w: _handle(r, w, script), "127.0.0.1", args.port, backlog=1024)
    print(server.sockets[0].getsockname()[1], flush=True)
    async with server:
        await server.serve_forever()


def model_intervals(log_path, since: int, until: int, agent: str | None = None) -> list[tuple[int, int]]:
    """The requests of ``log_path`` that overlap [since, until], clipped to
    it; only ``agent``'s (``main`` is the conversation itself, a worker is
    its ``id``) when given."""
    out = []
    try:
        lines = open(log_path, encoding="utf-8").read().splitlines()
    except OSError:
        return out
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if agent is not None and row.get("agent") != agent:
            continue
        a, b = max(row["t0"], since), min(row["t1"], until)
        if b > a:
            out.append((a, b))
    return out


def union_ns(intervals: list[tuple[int, int]]) -> int:
    total, end = 0, None
    for a, b in sorted(intervals):
        if end is None or a > end:
            total += b - a
            end = b
        elif b > end:
            total += b - end
            end = b
    return total


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        sys.exit(0)
