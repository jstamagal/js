"""The watcher of a jswarm run (`jswarm -W MODEL`): a model outside the swarm
that looks in each time the swarm goes quiet and answers with one verdict.

A look is one model call with three tools and no others: `done(evidence)`
ends the run, `next(prompt)` posts the prompt on the board, `goal(new_goal,
prompt)` replaces the goal and posts the prompt. The reply ends the look:
the call is read off it and nothing is sent back to the model. A reply with
no verdict gets one reminder; a second one without is taken as done.

The watcher is the agent `util/swarm-watcher`, loaded once, before the swarm
starts. It and its settings come from stock and the home, never from the
swarm's directory, which the swarm can write. What it is shown is the digest:
the task, the goal, the run's `slices.md` (one entry per earlier look, which
stands in for earlier digests), the board, each worker's last message and
git's view of the directory.
"""

from __future__ import annotations

import json
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

import ai

from . import (
    config,
    generate_route,
    jailed_git,
    model_client,
    paths,
    persona,
    retry,
    routing,
    setting_layers,
    turn_settings,
)
from .cli_options import RunOptions, invocation

# The agent `jswarm -W` runs.
AGENT = "util/swarm-watcher"
SLICES_FILE = "slices.md"
# The digest a look is shown, and each part of it, at most this many characters.
DIGEST_MAX = 12000
TASK_MAX = 2500
SLICES_MAX = 4000
RESULT_MAX = 300
BOARD_MAX = 3000
FINAL_MAX = 400
GIT_MAX = 1200

ENDS = "Calling it ends your turn: make no other call and write nothing after it."
TOOLS = [
    {"type": "function", "function": {
        "name": "done",
        "description": f"The goal is met and the proof is in front of you. The run ends. {ENDS}",
        "parameters": {"type": "object", "required": ["evidence"], "properties": {
            "evidence": {"type": "string", "description": "What you saw that proves the goal is met."}}}}},
    {"type": "function", "function": {
        "name": "next",
        "description": "The goal is not met. The prompt goes on the swarm's board as a new task and the "
                       f"agents wake to it; you look again when they are quiet. {ENDS}",
        "parameters": {"type": "object", "required": ["prompt"], "properties": {
            "prompt": {"type": "string",
                       "description": "The one next step: what to do, where, and what shows it is finished."}}}}},
    {"type": "function", "function": {
        "name": "goal",
        "description": "The goal itself has to change. It is replaced by new_goal and the prompt is posted "
                       f"as next posts it. {ENDS}",
        "parameters": {"type": "object", "required": ["new_goal", "prompt"], "properties": {
            "new_goal": {"type": "string", "description": "The goal from now on."},
            "prompt": {"type": "string", "description": "The first step toward it."}}}}},
]
REMINDER = ("Your reply called none of the tools. Call exactly one of done, next or goal now, "
            "and write nothing after it.")


@dataclass(frozen=True)
class Verdict:
    kind: str        # done | next | goal
    text: str        # done: the evidence; next and goal: the prompt to post
    goal: str = ""   # goal: the new goal
    note: str = ""   # what the log says besides: a verdict that was not given


def settings() -> tuple[dict, tuple[routing.Ask, ...]]:
    """The watcher's settings, and what they ask of the route: stock, the home
    and the environment."""
    # Not config.run_asks(): the swarm can write its directory's .js/ and .isolate.
    layers: list[setting_layers.RouteLayer] = []
    values = setting_layers.collect_settings(layers=layers)
    return values, config.configured_asks(layers, values)


def route(model: str, values: dict, asks: tuple[routing.Ask, ...]) -> routing.ModelRoute:
    """The watcher's route: ``model`` as `-m` takes it, or an endpoint URL as `-u` does."""
    if "://" in model:
        return generate_route.resolve(asks=asks, url=model, explicit_model=None, default_model=None, values=values,
                                      missing="the watcher's URL names no model")
    return generate_route.resolve(asks=asks, url=None, explicit_model=model, default_model=None, values=values,
                                  missing="the watcher needs a model")


def agent_roots() -> tuple[Path, ...]:
    """Where the watcher's agent is looked up: stock, then the home."""
    # Not paths.agent_roots(): the swarm can write its directory's .js/ and .isolate.
    return (paths.stock_agents_dir(), paths.global_agents_dir())


def agent(model: routing.ModelRoute, values: dict, work: Path) -> persona.PromptSpec:
    """The watcher's agent for a swarm in ``work``, loaded for ``model``."""
    # Loaded before the swarm starts: a directive in its prompt runs outside the swarm's jail.
    with invocation(RunOptions(agent=AGENT, no_tools=True)):
        return persona.load_configured_prompt_spec(config.Config(
            model=model.model, agent_id=AGENT, provider_id=model.provider_id, provider_base_url=model.base_url,
            settings=values, prompt_roots=agent_roots(), project_dir=work, **turn_settings.project(values)))


def cut(text: str, limit: int, *, tail: bool = False) -> str:
    """``text`` cut to ``limit`` characters with a marker where it was cut;
    ``tail`` keeps the end rather than the start."""
    text = text.strip()
    if len(text) <= limit:
        return text
    marker = f"[... {len(text) - limit} characters cut ...]"
    return f"{marker}\n{text[-limit:]}" if tail else f"{text[:limit]}\n{marker}"


def git(work: Path, *args: str) -> str:
    try:
        done = jailed_git.run(work, *args, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"(git failed: {exc})"
    out, err = (text.decode("utf-8", "replace").strip() for text in (done.stdout, done.stderr))
    return out if done.returncode == 0 else f"(git: {err})"


def head(work: Path) -> str:
    """The commit ``work`` has checked out; empty outside a repository or before its first commit."""
    out = git(work, "rev-parse", "HEAD")
    return "" if out.startswith("(") else out


def changes(work: Path, since: str) -> str:
    """git's view of ``work``: status, the diff's stat, and the commits made since ``since``."""
    if git(work, "rev-parse", "--git-dir").startswith("("):
        return f"{work} is not a git repository."
    log = git(work, "log", "--oneline", f"{since}..HEAD") if since else git(work, "log", "--oneline")
    parts = [("git status --short", git(work, "status", "--short")),
             ("git diff --stat", git(work, "diff", "--stat")),
             (f"git log --oneline since the run started ({since[:12] or 'no commit then'})", log)]
    return "\n\n".join(f"## {title}\n{cut(text, GIT_MAX) or '(nothing)'}" for title, text in parts)


def held(claim: dict | None, now: float) -> str:
    """How long a taken task's claim has been held: ` (held N min)`."""
    since = (claim or {}).get("since")
    return f" (held {int((now - float(since)) // 60)} min)" if since else ""


def digest(*, look: int, task: str, goal: str, slices: str, cells: list, claims: dict, finals: dict[str, str],
           work: Path, since: str) -> str:
    """What look number ``look`` is shown, at most DIGEST_MAX characters. A
    cut takes from the parts before the directory's git view, which is
    always shown whole."""
    now = time.time()
    board = "\n".join(
        f"#{c.id} {c.status}{' ' + c.holder if c.holder else ''}"
        f"{held(claims.get(c.key), now) if c.status == 'taken' else ''}: {c.title}"
        + (f"\n   finished with: {cut(c.result, RESULT_MAX)}" if c.result.strip() else "")
        for c in cells) or "(nothing was posted)"
    last = "\n\n".join(f"{name}: {cut(text, FINAL_MAX)}" for name, text in finals.items()) or "(none yet)"
    parts = [
        f"This is look {look}.",
        f"# The task\n{cut(task, TASK_MAX)}",
        f"# The current goal\n{cut(goal, TASK_MAX) if goal.strip() != task.strip() else 'The task as given.'}",
        f"# Your log of earlier looks ({SLICES_FILE})\n{cut(slices, SLICES_MAX, tail=True) or '(none: this is your first look)'}",
        f"# The board\n{cut(board, BOARD_MAX)}",
        f"# Each worker's last message\n{last}",
    ]
    evidence = f"# The directory {work}\n{changes(work, since)}"
    before = cut("\n\n".join(parts), DIGEST_MAX - len(evidence) - 2)
    return f"{before}\n\n{evidence}"


def verdict_of(result: model_client.ModelStreamResult) -> Verdict | None:
    """The first verdict call in ``result``; None when it has none."""
    for call in result.tool_calls:
        try:
            args = json.loads(call.arguments or "{}")
        except ValueError:
            continue
        if not isinstance(args, dict):
            continue
        if call.name == "done":
            return Verdict("done", str(args.get("evidence") or ""))
        if call.name == "next" and str(args.get("prompt") or "").strip():
            return Verdict("next", str(args["prompt"]))
        if call.name == "goal" and str(args.get("new_goal") or "").strip() and str(args.get("prompt") or "").strip():
            return Verdict("goal", str(args["prompt"]), goal=str(args["new_goal"]))
    return None


def look(model: routing.ModelRoute, values: dict, watcher: persona.PromptSpec, shown: str) -> Verdict:
    """One look: the verdict of the agent ``watcher`` on the digest ``shown``.
    A role in ``model`` goes on to its next entry when a request fails for good."""
    def now() -> routing.ModelRoute:
        return generate_route.routed(model.asks, values) if model.pick is not None else model

    model = now()
    messages = [ai.system_message(watcher.system), ai.user_message(shown)]
    tools = model_client.tool_specs_to_ai_tools(TOOLS)

    def ask() -> model_client.ModelStreamResult:
        nonlocal model
        while True:
            try:
                return model_client.stream_model(
                    model_id=model.model, provider_id=model.provider_id, provider_base_url=model.base_url,
                    provider_api_key=model.api_key, provider_headers=model_client.turn_headers(model.headers, None),
                    messages=messages, tools=tools,
                    max_output_tokens=watcher.max_output_tokens or values.get("OUTPUT_TOKENS_MAX"),
                    reasoning_effort=model.pick and model.pick.effort or watcher.reasoning_effort or values.get("EFFORT"),
                    on_text=lambda _: None, retry_budget=retry.Budget.from_settings(values),
                    stream_limits=retry.StreamLimits.from_settings(values), settings=values)
            except Exception as exc:
                if routing.after_failure(model.asks, model.pick, exc) is None:
                    raise
                model = now()

    result = ask()
    if (verdict := verdict_of(result)) is not None:
        return verdict
    if not result.tool_calls:
        messages.append(result.assistant_message)
    messages.append(ai.user_message(REMINDER))
    result = ask()
    if (verdict := verdict_of(result)) is not None:
        return verdict
    said = " ".join(result.text.split())
    return Verdict("done", said, note="no verdict after a reminder; taken as done")


def looks_so_far(slices: Path) -> int:
    """How many looks ``slices`` has logged."""
    try:
        return sum(line.startswith("## Look ") for line in slices.read_text(encoding="utf-8").splitlines())
    except OSError:
        return 0


def log_slice(slices: Path, number: int, verdict: Verdict) -> None:
    """Append look ``number`` and its verdict to ``slices``."""
    when = time.strftime("%Y-%m-%d %H:%M:%S")
    body = verdict.text.strip()
    if verdict.kind == "goal":
        body = f"New goal: {verdict.goal.strip()}\n\n{body}"
    if verdict.note:
        body = f"({verdict.note})\n\n{body}".strip()
    with open(slices, "a", encoding="utf-8") as f:
        f.write(f"## Look {number}, {when}: {verdict.kind}\n\n{body}\n\n")
