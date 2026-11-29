#!/usr/bin/env python3
"""Run one js prompt headless and return the parsed result.

A reference driver for scripts and other agents. It uses `--json-stream`,
because plain `--json` drops the error message (that goes to stderr only),
while the stream carries it as an `error` event.

    python3 run_js.py "summarise README.md"                  # answer on stdout
    python3 run_js.py -C ~/some/repo --session audit-1 "go on"
    python3 run_js.py --js "just run" --extra TURN_ROUNDS_MAX=40 "task"

As a library:

    from run_js import run_js
    result = run_js("task", cwd="/path/to/repo", session="my-run")
    result.answer, result.ok, result.exit_code, result.session, result.error

Exit status mirrors js: 0 answered, 1 no answer or turn error, 2 usage or
config error, 130 interrupted.
"""
from __future__ import annotations

import argparse
import json
import shlex
import subprocess
import sys
from dataclasses import dataclass, field


@dataclass
class JsResult:
    answer: str = ""
    ok: bool = False
    exit_code: int = 1
    session: str | None = None      # pass back as --session to resume
    error: str | None = None        # message of the last `error` event
    tool_calls: list[dict] = field(default_factory=list)
    end: dict = field(default_factory=dict)  # the full final object
    stderr: str = ""


def run_js(prompt: str, *, js: str = "js", cwd: str | None = None, jail: str | None = None,
           session: str | None = None, agent: str | None = None, model: str | None = None,
           url: str | None = None,
           reasoning: str | None = None, extra: list[str] | None = None, no_save: bool = False,
           home: str | None = None, timeout: float | None = None) -> JsResult:
    """Run `prompt` through js and collect the stream.

    `jail` is `-C DIR` (tools confined to DIR); `cwd` only sets the start
    directory. The prompt goes in on stdin (`-p -`), so it may start with `-`
    or hold any quoting, and stdin is closed afterwards: js never waits on it.
    """
    argv = shlex.split(js)
    if home:
        argv += ["--home", home]
    if jail:
        argv += ["-C", jail]
    if agent:
        argv += ["--agent", agent]
    if model:
        argv += ["--model", model]
    if url:
        argv += ["-u", url]
    if reasoning:
        argv += ["-r", reasoning]
    for item in extra or []:
        argv += ["--extra", item]
    if session:
        argv += ["--session", session]
    if no_save:
        argv.append("-n")
    argv += ["-q", "--json-stream", "-p", "-"]

    proc = subprocess.run(argv, input=prompt, capture_output=True, text=True, cwd=cwd, timeout=timeout)
    result = JsResult(exit_code=proc.returncode, stderr=proc.stderr)
    for line in proc.stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue  # not a stream line (e.g. --loop attempt lines)
        kind = event.get("type")
        if kind == "start" and event.get("id"):
            result.session = event["id"]
        elif kind == "tool_call":
            result.tool_calls.append(event)
        elif kind == "error":
            result.error = event.get("message")
        elif kind == "end":
            result.end = event
            result.answer = event.get("answer") or ""
            result.ok = bool(event.get("ok"))
            result.exit_code = event.get("exit_code", proc.returncode)
            result.session = event.get("session", result.session)
    if result.error is None and not result.ok:
        tail = [line for line in proc.stderr.splitlines() if line.strip()]
        result.error = tail[-1] if tail else None
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="Run one js prompt headless.")
    parser.add_argument("prompt", help="the prompt; '-' reads it from stdin")
    parser.add_argument("--js", default="js", help="the js command, e.g. 'just run' or 'uv run js'")
    parser.add_argument("-C", dest="jail", help="jail the run's tools in DIR")
    parser.add_argument("--cwd", help="start directory (no jail)")
    parser.add_argument("--session")
    parser.add_argument("--agent")
    parser.add_argument("--model")
    parser.add_argument("-u", "--url", help="endpoint spec, e.g. openai+http://qwen3:27b@box:11434/v1")
    parser.add_argument("-r", "--reasoning")
    parser.add_argument("--extra", action="append", default=[], metavar="KEY=VALUE")
    parser.add_argument("--home")
    parser.add_argument("-n", "--no-save", action="store_true")
    parser.add_argument("--json", action="store_true", help="print the final object instead of the answer")
    args = parser.parse_args()
    prompt = sys.stdin.read() if args.prompt == "-" else args.prompt
    result = run_js(prompt, js=args.js, cwd=args.cwd, jail=args.jail, session=args.session,
                    agent=args.agent, model=args.model, url=args.url, reasoning=args.reasoning, extra=args.extra,
                    no_save=args.no_save, home=args.home)
    if args.json:
        print(json.dumps(result.end or {"ok": False, "exit_code": result.exit_code, "error": result.error}))
    elif result.answer:
        print(result.answer)
    if not result.ok and result.error:
        print(f"js: {result.error}", file=sys.stderr)
    if result.session:
        print(f"session: {result.session}", file=sys.stderr)
    return result.exit_code


if __name__ == "__main__":
    sys.exit(main())
