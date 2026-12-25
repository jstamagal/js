"""Naming a chat by itself: the tiny role writes a title after the first
exchange, the way `/name` would.

The prompts are T3 Code's thread-title prompts (pingdotgg/t3code,
packages/provider-core/src/server/textGenerationPrompts.ts and
threadTitleContext.ts), with "T3 Code thread" read as "chat", the rules
about linked PRs and tools left out, since the title model here has no tools,
and titles as long as the top bar has room for, where theirs fit a sidebar.
The model answers JSON, `{"title": ..., "needsRefinement": ...}`; a title
that could only guess (an unexplained "fix this") asks for one more try,
which is made from the whole chat after the next turn.

With AUTO_TITLE_CHECK, every so many messages of the user's the model is shown
the title and the last exchanges (`check_prompt`), and says whether a new
subject has taken over: "new" renames the chat, and "unsure" is put to the
next check, which can settle it. A title the user gave is never looked at.

The REPL calls `after_turn` once a turn is saved (AUTO_TITLE on); `/name
auto` calls `title_now`. Either writes the title with
`session_catalog.append_title`, so /name, the session picker and the top bar
all show it.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from pathlib import Path
from typing import Any

from . import (
    history_record,
    model_roles,
    output,
    paths,
    session_catalog,
    session_text,
    settings as _settings,
)

ROLE = "tiny"
MAX_TITLE = 120
MAX_CONTEXT = 8_000
MAX_MESSAGE = 2_000
MIN_LATER_USER = 160
TRUNCATED = "\n[Content truncated]\n"
OMITTED = "[Earlier content truncated]\n\n"
# What a check reads: the last exchanges, whole but for a huge paste.
CHECK_EXCHANGES = 20
MAX_PASTE = 8_000

# A chat whose first title asked for refinement: retried once.
_REFINE: set[Path] = set()
# Chats being titled now, and why the last try at a chat's title failed.
_BUSY: set[Path] = set()
_FAILED: dict[Path, str] = {}
# How many tries in a row failed; after TRIES_MAX js asks no more by itself.
_TRIES: dict[Path, int] = {}
TRIES_MAX = 2
_TASKS: set[asyncio.Task] = set()
# How many messages the user had written when a check kept the title, and the
# title for the new subject the last check was unsure of.
_KEPT: dict[Path, int] = {}
_UNSURE: dict[Path, str] = {}


def _style_rules() -> str:
    return """- Write a natural, specific title in the user's language, in sentence case, that really says what the chat is about. There is room for about 70 characters: use what the subject needs of it, and do not pad a small subject.
- Put the most telling words first, since lists and narrow windows cut the end. When the work has several parts, name the whole and then its parts, as in "Rebuilding the export dialog: formats, live preview, error texts".
- Identify what would make a similar title wrong and keep that distinction: the affected platform rather than the working one, an exact code name, or both sides of a comparison. Use "vs" for a true comparison.
- Cut generic verbs, process words, and redundant modifiers. Never clip a word or use ellipses."""


def _avoid_rule(project: str | None, others: str) -> str:
    name = (project or "").strip()
    if name:
        return f"- The UI shows the project's directory, {json.dumps(name)}, beside the title: name the project only where the title needs it to make sense. Avoid {others}."
    return f"- Avoid {others}."


def initial_prompt(project: str | None) -> str:
    """T3 Code's prompt for a thread's first title."""
    return f"""Generate a title that will help the user recognize this chat weeks later.
Return JSON with keys title and needsRefinement.
Set needsRefinement to true only if the subject is still unknown, such as an unresolved link, "fix this", or an unexplained attachment. Otherwise set it to false.

Before answering, silently reduce the request to:
- Subject: What system, feature, or problem is this really about?
- Outcome: What does the user ultimately want to understand or change?
- Incidental instructions: What only describes how the agent should do the work?

Title the subject and outcome. Discard incidental instructions.

Editorial rules:
{_style_rules()}
- Capture the umbrella goal when the request lists several symptoms or steps.
- Name the product change, not the mock, plan, report, branch, or PR used to produce it.
- Models, subagents, tools, output formats, and monitoring instructions do not belong in the title unless they are themselves the topic.
- For reviews, name what is being reviewed and the relevant concern. Avoid generic titles such as "Review PR 123" when linked or attached context reveals the subject.
- For research, name the question domain rather than the requested research process.
- Do not claim the work is complete.
- Do not copy and truncate the user's message.
{_avoid_rule(project, "quotes, labels, filler, and trailing punctuation")}
- Use attached images as primary context for UI issues.
- Local git history is not evidence of what a linked PR or issue is about. Never title the thread after branch names, commit messages, or merged commits found in the checkout."""


def regenerate_prompt(previous: str | None, project: str | None) -> str:
    """T3 Code's prompt for titling a thread again from its contents."""
    before = (f"The previous title was {json.dumps(previous)}."
              if previous else "The chat has no title yet; the previous title below means none.")
    return f"""Regenerate the title for an existing chat so the user can recognize it weeks later.
{before}
Return JSON with keys title and needsRefinement. Set needsRefinement to false.

Determine the title in this order:
1. Read all USER messages first, from first to last, and find the durable subject they share. When the user explicitly switches to a new goal, the new goal is the subject. When the requests grew past the opening one into a broader body of work, such as many changes across one product, that broader work is the subject; the opening and latest requests are each only part of it. Weigh how many requests touch a topic, not how much text, assistant output, or linked context one request has.
2. Use ASSISTANT messages to resolve vague links, unnamed code, and discovered product nouns. Do not promote one assistant finding into the thread subject unless the user adopts it as a new goal.
3. Compare that subject with the previous title. Preserve accurate scope words, especially when earlier content is truncated. Replace the previous title when it is generic, artifact-based, a completion update, or contradicted by the thread.
4. Title the durable subject and desired outcome, not the current workflow state.

Editorial rules:
{_style_rules()}
- Preserve the umbrella subject when later messages focus on one finding, provider, platform, or implementation detail.
- A thread progressing through research, planning, implementation, review, CI, merge, and monitoring has usually not changed subjects.
- Ignore deliverables and operations such as mocks, plans, HTML, branches, PRs, tests, CI, commits, merging, and monitoring unless they are the actual topic.
- Models, subagents, tools, output formats, and monitoring instructions do not belong in the title unless they are themselves the topic.
- Treat final operational follow-ups and assistant completion summaries as weak evidence of subject.
- For reviews, name the reviewed feature or system and its durable concern, not one finding from the review.
- For research, name the question domain rather than the research process.
- Do not claim the work is complete.
- Do not copy and truncate a thread message.
{_avoid_rule(project, "PR numbers, quotes, labels, filler, and trailing punctuation")}
- Use attached images as primary context for UI issues.
- Keep the previous title unchanged if it still covers the thread and follows the title rules. Otherwise preserve the accurate details while correcting the scope or style.

Examples of the distinction:
- A subagent-monitoring review that finds a Codex roster bug remains "Subagent monitoring risks: lost exits and stale rosters," not "Codex roster bug."
- A vague failing-test request later identified as a lazy thread-feed mismatch becomes "Failing thread feed test: lazy loading and its fixture disagree," not "Mobile feed regressions."
- A QR-sharing overhaul that ends with CI and merge work remains about QR sharing, not the PR lifecycle."""


def check_prompt(title: str, unsure: str | None, said: list[tuple[str, str]], project: str | None) -> str:
    """The request that asks whether ``title`` still fits the chat, of which
    ``said`` is what the user and the agent wrote; ``unsure`` is the title the
    last check would have given."""
    users = [index for index, (role, _text) in enumerate(said) if role == "user"]
    latest = said[users[-CHECK_EXCHANGES:][0] if users else 0:]
    before = (f"\nThe last look was unsure: it could have changed to {json.dumps(unsure)}. If the chat has gone on with "
              'that and no longer looks to come back, answer "new"; if it came back or went elsewhere, "keep".'
              if unsure else "")
    return f"""Decide whether the title of a chat between a user and an agent still says what the chat is about. The user recognizes the chat by it weeks later, so it changes only when the chat's subject has.
The title is {json.dumps(title)}. The latest exchanges are below, oldest first.{before}
Return JSON with keys verdict and title.

verdict is one of:
- "keep": the title still fits. The latest exchanges are about its subject, a part of it, or the next step of it. Or they are a side trip: a question, a broken tool, a quick fix or a small extra the user stopped for, however many messages it takes, with the work the title names not finished or dropped.
- "unsure": the user seems to have moved to another subject, but it can still be a side trip.
- "new": another subject has clearly taken over. The user set it as the new goal, or the exchanges have long been about it alone, and the subject of the title is finished or left behind.

A finished step, a new finding, another file or tool, and more detail than the title has are not another subject. If in doubt between "keep" and "unsure", answer "keep".
title is the title as it is for "keep", else a title for the subject that took over.

Rules for a new title:
{_style_rules()}
- Name the subject and the outcome the user wants, not the current step of the work.
{_avoid_rule(project, "quotes, labels, filler, and trailing punctuation")}

Latest exchanges:
{"\n\n".join(f"{role.upper()}:\n{limit(text, MAX_PASTE)}" for role, text in latest)}"""


def limit(text: str, budget: int) -> str:
    """``text`` in at most ``budget`` characters: its head and tail with a
    truncation mark between (T3 Code's limitTitleMessage)."""
    if len(text) <= budget:
        return text
    if budget <= len(TRUNCATED):
        return ""
    tail = (budget - len(TRUNCATED)) // 2
    return text[:budget - len(TRUNCATED) - tail] + TRUNCATED + text[len(text) - tail:]


def _content_text(content: Any) -> tuple[str, list[str]]:
    """A message's text and the names of what it attached."""
    if isinstance(content, str):
        return content, []
    texts: list[str] = []
    attached: list[str] = []
    for part in content if isinstance(content, list) else []:
        if not isinstance(part, dict):
            continue
        kind = part.get("type")
        if kind == "text" and isinstance(part.get("text"), str):
            texts.append(part["text"])
        elif kind in ("image", "image_url", "file"):
            attached.append(str(part.get("name") or part.get("filename") or kind))
    return "\n".join(texts), attached


# What js adds to a user's message for the model alone.
_NOTES = re.compile(r"<(js-reminder|post-compaction-files)>.*?(?:</\1>|\Z)", re.DOTALL)


def thread_sections(messages: list[dict]) -> list[tuple[str, str]]:
    """The chat as (ROLE, text) for the title model: user and assistant text
    only; tool calls, tool results, system prompts, reasoning and what js
    itself wrote left out, a compaction's summary kept."""
    out: list[tuple[str, str]] = []
    for message in messages:
        role = message.get("role")
        if role not in ("user", "assistant") or history_record.author(message):
            continue
        text, attached = _content_text(history_record.said(message))
        text = _NOTES.sub("", text).strip()
        if attached:
            text = "\n".join(filter(None, [text, f"[Attachments: {', '.join(attached)}]"]))
        if text:
            out.append((role.upper(), text))
    return out


def format_context(sections: list[tuple[str, str]]) -> str:
    """The chat in at most MAX_CONTEXT characters, as T3 Code's
    formatThreadTitleContext picks it: the first user message, then later
    user messages newest first with an even share each, then assistant
    messages newest first."""
    selected: dict[int, str] = {}
    remaining = MAX_CONTEXT - len(OMITTED)

    def add(index: int, budget: int) -> None:
        nonlocal remaining
        if index in selected:
            return
        role, text = sections[index]
        prefix = f"{role}:\n"
        room = min(budget, remaining) - len(prefix) - 2
        if room <= len(TRUNCATED):
            return
        body = limit(text, room)
        if body:
            selected[index] = prefix + body
            remaining -= len(prefix + body) + 2

    users = [i for i, (role, _) in enumerate(sections) if role == "USER"]
    if users:
        add(users[0], MAX_MESSAGE)
    later = users[1:]
    share = max(MIN_LATER_USER, (remaining - 2_000) // max(1, len(later)))
    for index in reversed(later):
        add(index, min(MAX_MESSAGE, share, remaining - 2_000))
    for index in reversed(range(len(sections))):
        if sections[index][0] == "ASSISTANT":
            add(index, MAX_MESSAGE)
    kept = [selected[i] for i in sorted(selected)]
    truncated = len(kept) < len(sections) or any(
        selected[i] != f"{sections[i][0]}:\n{sections[i][1]}" for i in selected)
    return (OMITTED if truncated else "") + "\n\n".join(kept)


def build_prompt(messages: list[dict], previous: str | None, project: str | None,
                 *, regenerate: bool = False) -> str | None:
    """The whole request for a title; None when the chat has no user text."""
    sections = thread_sections(messages)
    users = [text for role, text in sections if role == "USER"]
    if not users:
        return None
    if not regenerate and previous is None and len(users) == 1:
        return f"{initial_prompt(project)}\n\nUser message:\n{limit(users[0], 8_000)}"
    return f"{regenerate_prompt(previous, project)}\n\nThread contents:\n{format_context(sections)}"


_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)


def _json_answer(text: str) -> dict:
    """The JSON object in the model's answer; {} without one that has a title."""
    found = re.search(r"\{.*\}", text, re.DOTALL)
    try:
        data = json.loads(found.group(0)) if found else None
    except json.JSONDecodeError:
        data = None
    return data if isinstance(data, dict) and isinstance(data.get("title"), str) else {}


def parse_check(raw: str) -> tuple[str, str | None]:
    """A check's verdict and title; "keep" for an answer that is neither
    "new" nor "unsure" with a title."""
    data = _json_answer(raw)
    title = parse_answer(raw)[0] if data.get("verdict") in ("new", "unsure") else None
    return (data["verdict"], title) if title else ("keep", None)


def parse_answer(raw: str) -> tuple[str | None, bool]:
    """The title and needsRefinement from the model's answer (T3 Code's
    sanitizeThreadTitle). A title of "title" (the schema's key echoed back)
    or nothing at all is None."""
    text = _FENCE.sub("", (raw or "").strip())
    data = _json_answer(text)
    title, refine = data.get("title", text), bool(data.get("needsRefinement"))
    lines = title.strip().splitlines()
    line = lines[0].strip() if lines else ""
    line = re.sub(r"""^(['"`])(.*)\1$""", r"\2", line).strip()
    line = " ".join(line.split()).rstrip(".")
    if not line or line.lower() == "title":
        return None, refine
    if len(line) > MAX_TITLE:
        line = line[:MAX_TITLE - 3].rsplit(" ", 1)[0].rstrip() + "..."
    return line, refine


def project_name() -> str | None:
    root = paths.project_root()
    return root.name if root is not None else None


async def make_title(cfg: Any, messages: list[dict], *, regenerate: bool = False) -> tuple[str | None, bool]:
    """Ask the tiny role for a title of ``messages``: (title, needsRefinement).
    (None, False) when the role is unset or the chat has nothing to name."""
    session_file = getattr(cfg, "session_file", None)
    previous = session_catalog.session_title(session_file) if session_file else None
    prompt = build_prompt(messages, previous, project_name(), regenerate=regenerate)
    if prompt is None:
        return None, False
    # No output cap and no effort forced: the model thinks as it would, and
    # MODEL_ROLES sets an effort for tiny when the owner wants one. A small
    # cap once starved a thinking model, whose thinking counts against it.
    answer = await model_roles.ask(ROLE, prompt, cfg)
    if answer is None:
        return None, False
    return parse_answer(answer)


def _saved(cfg: Any) -> Path | None:
    found = Path(getattr(cfg, "session_file", None) or os.devnull)
    return None if found == Path(os.devnull) else found


def _setting(cfg: Any, name: str) -> Any:
    return _settings.knob(getattr(cfg, "settings", None) or {}, name)


def _waiting(cfg: Any) -> Path | None:
    """The saved chat of ``cfg`` when js may title it by itself now: AUTO_TITLE
    on, no title being written, and not TRIES_MAX failures behind it."""
    session_file = _saved(cfg)
    if (session_file is None or session_file in _BUSY or not _setting(cfg, "AUTO_TITLE")
            or _TRIES.get(session_file, 0) >= TRIES_MAX):
        return None
    return session_file


def due(cfg: Any) -> bool:
    """Whether the chat wants a title now: AUTO_TITLE on, a saved chat, and
    no title yet or a first title that asked for refinement."""
    if (session_file := _waiting(cfg)) is None:
        return False
    chat = session_text.current(session_file)
    return chat.title is None or chat.title_auto and session_file in _REFINE


def check_due(cfg: Any) -> bool:
    """Whether the title js gave the chat is to be looked at now: the user has
    written AUTO_TITLE_CHECK messages since it was written or last kept."""
    session_file, every = _waiting(cfg), _setting(cfg, "AUTO_TITLE_CHECK")
    if session_file is None or not every:
        return False
    chat = session_text.current(session_file)
    return chat.title_auto and len(chat.typed) - max(chat.titled_at, _KEPT.get(session_file, 0)) >= every


async def _title(cfg: Any, messages: list[dict], regenerate: bool, *, asked: bool = False) -> str | None:
    """Title the chat; a title the user gave it while the model wrote stays,
    unless they ``asked`` for this one."""
    session_file = _saved(cfg)
    if session_file is None:
        return None
    _BUSY.add(session_file)
    try:
        title, refine = await make_title(cfg, messages, regenerate=regenerate)
        chat = session_text.current(session_file)
        if title is None or chat.title is not None and not chat.title_auto and not asked:
            return None
        if title != chat.title or not chat.title_auto:
            session_catalog.append_title(session_file, title, auto=True)
        # One retry for a title that could only guess, never a second.
        if refine and not regenerate and session_file not in _REFINE:
            _REFINE.add(session_file)
        else:
            _REFINE.discard(session_file)
        return title
    finally:
        _BUSY.discard(session_file)


async def _check(cfg: Any) -> None:
    """Ask whether the title still fits, and rename the chat when another
    subject has taken over; what one check is unsure of the next one is told."""
    session_file = _saved(cfg)
    _BUSY.add(session_file)
    try:
        chat = session_text.current(session_file)
        title, written, unsure = chat.title, len(chat.typed), _UNSURE.get(session_file)
        said = await asyncio.to_thread(session_text.last_prose, session_file, CHECK_EXCHANGES)
        answer = await model_roles.ask(ROLE, check_prompt(title, unsure, said, project_name()), cfg)
        verdict, new = parse_check(answer or "")
        chat = session_text.current(session_file)
        if chat.title != title or not chat.title_auto:
            return
        _UNSURE.pop(session_file, None)
        _KEPT[session_file] = written
        if verdict == "new":
            session_catalog.append_title(session_file, new, auto=True)
        elif verdict == "unsure":
            _UNSURE[session_file] = new
    finally:
        _BUSY.discard(session_file)


def failure(session_file: Path) -> str | None:
    """Why the last try to title the chat after a turn failed, in a few words."""
    return _FAILED.get(session_file)


def after_turn(cfg: Any, messages: list[dict]) -> asyncio.Task | None:
    """Start naming the chat in the background when it is `due`, or looking at
    its title when that is (`check_due`); the turn loop does not wait for it.
    After a failure the next turn tries once more, then js asks no more by
    itself; the top bar shows it (`failure`) while the chat has no title."""
    session_file = _saved(cfg)
    untitled = due(cfg)
    if not untitled and not check_due(cfg):
        return None

    async def run() -> None:
        try:
            with output.using_sink(output.Unattended()):
                await (_title(cfg, list(messages), session_file in _REFINE) if untitled else _check(cfg))
            _TRIES.pop(session_file, None)
        except Exception as exc:  # noqa: BLE001 - a title is a nicety; never break the REPL
            _TRIES[session_file] = _TRIES.get(session_file, 0) + 1
            _FAILED[session_file] = getattr(exc, "brief", type(exc).__name__)

    task = asyncio.get_running_loop().create_task(run())
    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)
    return task


async def title_now(cfg: Any, messages: list[dict]) -> str | None:
    """Name the chat now from its whole contents (`/name auto`), which hands a
    title of the user's own back to js. Returns the title, or None when the
    tiny role is unset or the chat has no user text yet. Provider errors raise."""
    return await _title(cfg, list(messages), True, asked=True)
