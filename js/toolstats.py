"""Summarize one js session's tool traffic as a single JSON object.

    uv run python -m js.toolstats PATH.jsonl
    uv run python -m js.toolstats --latest [--data-dir DIR] [--agent NAME]

Counts what the model did with its tools: calls per tool, results that came
back as errors and results that answered no (`toolkit.outcome`: a shell exit
SHELL_ANSWER_EXITS lists is an answer, any other non-zero exit an error),
assistant turns, bytes of arguments sent and results received,
and shell commands that reached for a plain Unix tool where a dedicated tool
may exist (cat/head/tail, grep/rg, find/fd, sed -i, cd, rm, redirects). Those
shell habits are reported raw: whether they were redundant depends on which
tools were on the surface, which the caller knows and this file does not.

The bench sandbox runs this after every agent run with ``--tag TOOLSTATS`` so
the one-line result lands in the agent's captured stdout, where the bench
runner joins it onto RepoRacer's pass/fail record.
"""
from __future__ import annotations

import contextlib
import json
import operator
import re
from collections import Counter
from pathlib import Path

from . import messages as msgs, paths as _paths, session_catalog, session_store
from .toolkit import outcome as _outcome
from .toolkit.tool_screen import outcome_of

_SEGMENT_SPLIT = re.compile(r"\s*(?:\|\||&&|\||;)\s*")
_HABITS = {
    **dict.fromkeys(("cat", "head", "tail", "less", "more", "bat"), "read_via_shell"),
    **dict.fromkeys(("grep", "rg", "ag", "egrep", "fgrep"), "search_via_shell"),
    **dict.fromkeys(("find", "fd", "fdfind", "locate"), "find_via_shell"),
    **dict.fromkeys(("rm", "rmdir", "unlink"), "rm"),
}
_REDIRECT = re.compile(r"(?<![<>&\d])>{1,2}(?!>)\s*(?!&|/dev/)\S")  # a file redirect; not 2>&1, not >/dev/null
_HEREDOC = re.compile(r"<<-?\s*['\"]?\w")
_EDIT_INPLACE = re.compile(r"\b(?:sed|perl)\b[^|;&]*\s-[a-zA-Z]*i")


def classify_shell_command(command: str) -> Counter:
    """Which plain-Unix habits one shell command shows. Keys are stable names
    the bench report aggregates on."""
    habits: Counter = Counter()
    text = command.strip()
    if not text:
        return habits
    if re.search(r"(^|[;&|]\s*)cd\s", text):
        habits["cd"] += 1
    if _EDIT_INPLACE.search(text):
        habits["edit_via_shell"] += 1
    if _HEREDOC.search(text) or _REDIRECT.search(text):
        habits["write_via_shell"] += 1
    firsts = []
    for segment in _SEGMENT_SPLIT.split(text):
        words = segment.split()
        # skip leading env assignments and sudo/env wrappers
        while words and (re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=\S*", words[0]) or words[0] in {"env", "sudo", "nohup", "time"}):
            words = words[1:]
        if words:
            firsts.append(Path(words[0]).name)
    habits.update(_HABITS[first] for first in firsts if first in _HABITS)
    # echo/printf as the whole command and nothing written: talking through the shell
    if firsts and "write_via_shell" not in habits and all(first in {"echo", "printf"} for first in firsts):
        habits["echo_only"] += 1
    return habits


def summarize(path: Path) -> dict:
    calls: Counter = Counter()
    errors: Counter = Counter()
    answers: Counter = Counter()
    habits: Counter = Counter()
    shell_args: dict[str, dict] = {}    # a shell call's arguments by its id
    turns = 0
    args_bytes = 0
    result_bytes = 0
    first_ts = last_ts = None
    model = None
    final_text = ""
    with open(path, "rb") as stream:
        records = [record for _, _, record in session_store.records(stream) if record is not None]
    for record in records:
        ts = record.get("ts")
        if isinstance(ts, (int, float)):
            first_ts = ts if first_ts is None else min(first_ts, ts)
            last_ts = ts if last_ts is None else max(last_ts, ts)
        if record.get("kind") == "session_metadata":
            model = record.get("model", model)
            continue
        message = record.get("message")
        if not isinstance(message, dict):
            continue
        role = message.get("role")
        if role == "assistant":
            turns += 1
            if isinstance(message.get("content"), str) and message["content"].strip():
                final_text = message["content"]
            for call in message.get("tool_calls") or []:
                function = call.get("function") or {}
                name = str(function.get("name") or "?")
                arguments = function.get("arguments") or ""
                calls[name] += 1
                args_bytes += len(str(arguments).encode("utf-8"))
                if name == "shell":
                    try:
                        parsed = json.loads(arguments) if isinstance(arguments, str) else dict(arguments)
                    except (json.JSONDecodeError, TypeError, ValueError):
                        parsed = {}
                    if isinstance(parsed, dict):
                        habits.update(classify_shell_command(str(parsed.get("command") or "")))
                        shell_args[str(call.get("id"))] = parsed
        elif role == "tool":
            content = message.get("content")
            text = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
            result_bytes += len(text.encode("utf-8"))
            name = str(message.get("name") or "?")
            state = outcome_of(name, text, shell_args.pop(str(message.get("tool_call_id")), None)).state
            if state == _outcome.ERROR:
                errors[name] += 1
            elif state == _outcome.NO:
                answers[name] += 1
    return {
        "session": str(path),
        "agent": session_catalog.last_agent(path),
        "model": model,
        "turns": turns,
        "tool_calls": sum(calls.values()),
        "calls_by_tool": dict(sorted(calls.items())),
        "tool_errors": sum(errors.values()),
        "errors_by_tool": dict(sorted(errors.items())),
        "tool_answers_no": sum(answers.values()),
        "answers_no_by_tool": dict(sorted(answers.items())),
        "shell_habits": dict(sorted(habits.items())),
        "args_bytes": args_bytes,
        "result_bytes": result_bytes,
        "final_text_chars": len(final_text),
        "duration_s": round(last_ts - first_ts, 1) if first_ts is not None and last_ts is not None else None,
    }


def latest_session(data_dir: Path, agent: str | None) -> Path | None:
    """The most recently written session under `data_dir/var/sessions`, of `agent` when given."""
    written = []
    for path in session_store.chats(data_dir / "var" / "sessions"):
        with contextlib.suppress(OSError):    # rotated or deleted: no live file
            written.append((path.stat().st_mtime, path))
    written.sort(key=operator.itemgetter(0), reverse=True)
    return next((path for _, path in written if not agent or session_catalog.last_agent(path) == agent), None)


def main(argv: list[str] | None = None) -> int:
    parser = msgs.ArgumentParser(prog="js.toolstats", description=msgs.TOOLSTATS_DESCRIPTION.words())
    parser.add_argument("path", nargs="?", help=msgs.OPT_TOOLSTATS_PATH.words())
    parser.add_argument("--latest", action="store_true", help=msgs.OPT_TOOLSTATS_LATEST.words())
    parser.add_argument("--data-dir", type=Path, default=None, help=msgs.OPT_TOOLSTATS_DATA_DIR.words())
    parser.add_argument("--agent", default=None, help=msgs.OPT_TOOLSTATS_AGENT.words())
    parser.add_argument("--tag", default="", help=msgs.OPT_TOOLSTATS_TAG.words())
    parser.add_argument("--extra", action="append", default=[], metavar="K=V", help=msgs.OPT_TOOLSTATS_EXTRA.words())
    args = parser.parse_args(argv)

    if args.latest:
        path = latest_session(args.data_dir or _paths.home(), args.agent)
        if path is None:
            msgs.warn(msgs.TOOLSTATS_NO_SESSION)
            return 1
    elif args.path:
        path = Path(args.path)
    else:
        parser.error(msgs.TOOLSTATS_NEEDS_PATH.words())
    summary = summarize(path)
    for item in args.extra:
        key, _, value = item.partition("=")
        summary[key] = value
    line = json.dumps(summary, ensure_ascii=False, separators=(",", ":"))
    print(f"{args.tag} {line}" if args.tag else line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
