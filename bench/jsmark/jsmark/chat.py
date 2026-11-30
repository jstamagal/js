"""The chats JS Mark loads: the standard chat and the deep one.

The standard chat is a made-up working session of the shape a real one has:
``PROMPTS`` prompts, about two replies each, most of them reasoning first,
answers in paragraphs with tables, lists and fenced code now and then, and
tool calls (shell, read, fs_search, patch, task, kernel) whose results run
from one line to over a thousand. It is seeded, so every run of every commit
gets the same messages. The deep chat is the standard chat ``DEEP`` times
over, each copy's prompts marked with its copy number.

``write(path, messages)`` saves messages with the js under test's own
session writer (`memory.persist_messages`), so the file is what that js
writes and reads.
"""

from __future__ import annotations

import json
import random
from typing import Any

PROMPTS = 40
REPLIES_PER_PROMPT = (1, 2, 2, 3)
REASONING_SHARE = 0.7
TABLE_SHARE = 0.2
CODE_SHARE = 0.15
LIST_SHARE = 0.35
TOOLS = (("shell", 10), ("read", 6), ("fs_search", 4), ("patch", 3), ("task", 2), ("kernel", 2))
DEEP = 100

_WORDS = ("the screen redraws the rows a fold changes while the model streams its answer and a tool "
          "runs in the background so every key must still reach the prompt within a frame on a wide "
          "terminal holding a long chat").split()


def _sentence(rng: random.Random, words: int) -> str:
    text = " ".join(rng.choice(_WORDS) for _ in range(words))
    return text[0].upper() + text[1:] + "."


def _paragraph(rng: random.Random, sentences: int) -> str:
    return " ".join(_sentence(rng, rng.randint(7, 20)) for _ in range(sentences))


def _answer(rng: random.Random, n: int) -> str:
    parts = [f"jsmark answer {n}. " + _paragraph(rng, rng.randint(1, 4))]
    if rng.random() < TABLE_SHARE:
        parts.append("| what | before | after |\n|---|---|---|\n" + "\n".join(
            f"| `{rng.choice(_WORDS)}_{i}` | {rng.randint(1, 900)} ms | {rng.randint(1, 90)} ms |"
            for i in range(rng.randint(3, 8))))
    if rng.random() < CODE_SHARE:
        parts.append("```python\n" + "\n".join(f"def {rng.choice(_WORDS)}_{i}(x):\n    return x + {i}"
                                               for i in range(rng.randint(2, 6))) + "\n```")
    if rng.random() < LIST_SHARE:
        parts.append("\n".join(f"- **{rng.choice(_WORDS)}**: {_sentence(rng, rng.randint(4, 12))}"
                               for _ in range(rng.randint(2, 5))))
    return "\n\n".join(parts)


def _lines(rng: random.Random) -> int:
    return max(1, min(1500, int(rng.lognormvariate(2.4, 1.3))))


def _tool(rng: random.Random, name: str, n: int) -> tuple[dict, str]:
    lines = _lines(rng)
    if name == "shell":
        body = "\n".join(f"js/{rng.choice(_WORDS)}.py:{i + 1}: {_sentence(rng, rng.randint(3, 10))}"
                         for i in range(lines))
        return {"command": f"rg -n {rng.choice(_WORDS)} js/"}, f"shell=/usr/bin/bash\nexit=0\n--- stdout ---\n{body}\n"
    if name == "read":
        return ({"file_path": f"/work/js/{rng.choice(_WORDS)}.py"},
                "\n".join(f"{i + 1}|    return {rng.choice(_WORDS)}({i})" for i in range(lines)))
    if name == "fs_search":
        return ({"pattern": rng.choice(_WORDS), "path": "/work/js"},
                "\n".join(f"/work/js/{rng.choice(_WORDS)}_{i}.py" for i in range(min(lines, 200))))
    if name == "patch":
        return ({"file_path": f"/work/js/{rng.choice(_WORDS)}.py", "old_string": _sentence(rng, 6),
                 "new_string": _sentence(rng, 6)}, f"patched /work/js/file{n}.py (1 replacement, hash 0123abcd)")
    if name == "task":
        return {"tasks": [_paragraph(rng, 2)]}, _answer(rng, n)
    return {"code": "\n".join(f"x{i} = {i}" for i in range(rng.randint(2, 8)))}, "\n".join(
        f"{i}: {_sentence(rng, 5)}" for i in range(min(lines, 300)))


def standard(seed: int = 2026) -> list[dict]:
    rng = random.Random(seed)
    pool = [name for name, count in TOOLS for _ in range(count)]
    messages: list[dict] = []
    calls = 0
    for prompt in range(PROMPTS):
        messages.append({"role": "user", "content": f"jsmark prompt {prompt}: " + _sentence(rng, rng.randint(6, 30))})
        replies = rng.choice(REPLIES_PER_PROMPT)
        for step in range(replies):
            reply: dict[str, Any] = {"role": "assistant", "content": ""}
            if rng.random() < REASONING_SHARE:
                reply["reasoning_content"] = _paragraph(rng, rng.randint(2, 6))
            if step == replies - 1:
                reply["content"] = _answer(rng, prompt)
                messages.append(reply)
                continue
            batch = [rng.choice(pool) for _ in range(rng.choice((1, 1, 2, 3)))]
            reply["tool_calls"] = []
            results = []
            for name in batch:
                calls += 1
                args, result = _tool(rng, name, calls)
                call_id = f"call_{calls}"
                reply["tool_calls"].append({"id": call_id, "type": "function",
                                            "function": {"name": name, "arguments": json.dumps(args)}})
                results.append({"role": "tool", "tool_call_id": call_id, "name": name, "content": result})
            messages.append(reply)
            messages.extend(results)
    return messages


def deep(times: int = DEEP) -> list[dict]:
    one = standard()
    out: list[dict] = []
    for copy in range(times):
        for message in one:
            if message["role"] == "user":
                message = {**message, "content": f"[copy {copy}] {message['content']}"}
            elif message.get("tool_calls"):
                message = {**message, "tool_calls": [{**c, "id": f"{c['id']}_{copy}"} for c in message["tool_calls"]]}
            elif message["role"] == "tool":
                message = {**message, "tool_call_id": f"{message['tool_call_id']}_{copy}"}
            out.append(message)
    return out


WRITER = """
import sys
from pathlib import Path
from js import memory, paths
paths.configure_home(sys.argv[3])
sys.path.insert(0, sys.argv[4])
from jsmark import chat
cwd, name, which = Path(sys.argv[1]), sys.argv[5], sys.argv[2]
path = paths.sessions_root() / paths.project_slug(paths.project_namespace(cwd)) / name / "session.jsonl"
path.parent.mkdir(parents=True, exist_ok=True)
memory.persist_messages(path, chat.standard() if which == "standard" else chat.deep())
print(path)
"""


def install(python: str, env: dict, home, cwd, name: str, which: str) -> str:
    """Write the ``which`` chat (standard or deep) into ``home`` as chat
    ``name`` of the project ``cwd`` is in, with the js under test's writer;
    the session file's path."""
    import subprocess
    from pathlib import Path

    here = str(Path(__file__).resolve().parent.parent)
    done = subprocess.run([python, "-c", WRITER, str(cwd), which, str(home), here, name], env=env,
                          capture_output=True, text=True, check=True)
    return done.stdout.strip().splitlines()[-1]
