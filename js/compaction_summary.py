"""The summary a compaction replaces history with: the operator's hint command, the prompt, and the summarizer's call.

The summary request is the conversation's last request extended to the
current history, with the summary instructions as one more user message
(`replay_messages`). That request starts with the prefix the provider just
cached, so the summary reads it from the cache, and the summarizer sees every
tool result whole. Without such a request (another summarizer model, a history
rewritten since, ``COMPACTION_REUSE_CACHE`` off), or when it does not fit, the
history goes out as a plain-text transcript in a request of its own."""

from __future__ import annotations

import os
import re
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

import ai

from . import (
    compaction_attempt,
    compaction_settings,
    history_record,
    media,
    messages as msgs,
    model_client,
    model_metadata,
    model_roles,
    provider_errors,
    retry,
    routing,
    settings as _settings,
    snippets,
    usage as usage_mod,
)
from .capped_process import run_capped, truncation_marker
from .config import Config

if TYPE_CHECKING:
    from .cache_keepalive import CachedRequest
    from .turn_call import ModelRequest


_HEADING_LINES = """\
## Goal
## What the user asked for and said
## Decisions and rationale
## Files and code
## Commands and outcomes
## Errors and fixes
## Pending and next step"""


# Bound recursive partitions when the summary request itself overflows.
_SUMMARY_SPLIT_DEPTH = 3


def run_pre_hook(cfg: Config) -> str:
    """The compact pre-hook's stdout, the guidance for the summarizer. A hook
    that fails or times out warns the user and gives no guidance: its error
    text is not instructions for the model."""
    hook = compaction_settings.get(cfg, "COMPACTION_HINT_COMMAND")
    if not isinstance(hook, str) or not hook.strip():
        return ""
    shell_path = compaction_settings.get(cfg, "COMPACTION_HINT_SHELL_PROGRAM") or os.environ.get("SHELL", "/bin/sh")
    cap = int(_settings.knob_attr(cfg, "max_bash_output_bytes", "SHELL_OUTPUT_MAX"))
    try:
        result = run_capped(
            [shell_path, "-c", hook.strip()],
            None,
            timeout=compaction_settings.get_int(cfg, "COMPACTION_HINT_TIMEOUT"),
            cwd=str(cfg.project_dir),
            env=None,
            cap=cap,
        )
    except Exception as exc:  # noqa: BLE001
        compaction_attempt.notice(msgs.FAILED_WARN, error=f"COMPACTION_HINT_COMMAND failed: {type(exc).__name__}: {exc}")
        return ""
    stdout, stderr = (
        text.rstrip("\n") + f"\n{truncation_marker(cap)}\n" if cut else text for text, cut in (
            (result.stdout.decode("utf-8", errors="replace"), result.stdout_truncated),
            (result.stderr.decode("utf-8", errors="replace"), result.stderr_truncated)))
    if result.returncode != 0:
        compaction_attempt.notice(msgs.FAILED_WARN,
                  error=f"COMPACTION_HINT_COMMAND exited {result.returncode}: {(stderr or stdout).strip()}")
        return ""
    return stdout.strip()


_SUMMARY_OPEN = "<compaction-summary>"
_FILES_OPEN = "<post-compaction-files>"


def _clip(text: str, limit: int) -> str:
    """``text`` cut to its head and tail when it is longer than ``limit``."""
    if limit <= 0 or len(text) <= limit:
        return text
    head = limit // 2
    return f'{text[:head]}\n[... {len(text) - limit} chars clipped ...]\n{text[len(text) - (limit - head):]}'


def _part_text(part: Any) -> str:
    if isinstance(part, str):
        return part
    text = part.get("text") if isinstance(part, dict) else getattr(part, "text", None)
    if isinstance(text, str):
        return text
    kind = part.get("type") if isinstance(part, dict) else type(part).__name__
    return f"[{kind or 'non-text'} part]"


def _content_text(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, (list, tuple)):
        return "\n".join(text for text in (_part_text(p) for p in content) if text)
    return _part_text(content)


def serialize_conversation(messages: list[dict], *, tool_result_chars: int) -> str:
    """The history as plain text for a summary request.

    Tool results, tool-call arguments and reasoning longer than
    ``tool_result_chars`` keep their head and tail. A re-attached files message
    is reduced to the paths it carried."""
    parts: list[str] = []
    for message in messages:
        role = message.get("role")
        text = history_record.said(message) if role == "assistant" else message.get("content")
        if type(text) is not str:
            text = _content_text(text)
        if role == "user":
            if text.startswith(_FILES_OPEN):
                paths = re.findall(r"^### (.+)$", text, re.MULTILINE)
                parts.append('[Files re-attached after the previous summary]: ' + ", ".join(paths))
            elif text:
                parts.append(f'[User]: {text}')
        elif role == "assistant":
            if reasoning := message.get("reasoning_content"):
                parts.append(f'[Assistant thinking]: {_clip(str(reasoning), tool_result_chars)}')
            if text:
                parts.append(f'[Assistant]: {text}')
            if calls := message.get("tool_calls"):
                calls = [f"{fn.get('name', '')}({_clip(str(fn.get('arguments', '')), tool_result_chars)})"
                         for fn in (call.get("function") or {} for call in calls)]
                parts.append('[Assistant tool calls]: ' + "; ".join(calls))
        elif role == "tool":
            if text.startswith(media.IMAGE_RESULT_PREFIX):
                text = '[image result]'
            parts.append(f"[Tool result {message.get('name', '')}]: {_clip(text, tool_result_chars)}")
        elif role == "system" and text:
            parts.append(f'[System]: {text}')
    return "\n\n".join(parts)


def _is_summary(message: dict) -> bool:
    """Whether ``message`` is the summary an earlier compaction left."""
    content = message.get("content")
    return message.get("role") == "user" and isinstance(content, str) and content.startswith(_SUMMARY_OPEN)


def _split_previous_summary(messages: list[dict]) -> tuple[str, list[dict]]:
    """(previous summary text, the messages without it)."""
    previous: list[str] = []
    rest: list[dict] = []
    for message in messages:
        if message.get("role") == "user" and _is_summary(message):
            body = message["content"][len(_SUMMARY_OPEN):]
            previous.append(body.removesuffix("</compaction-summary>").strip())
        else:
            rest.append(message)
    return "\n\n".join(previous), rest


def _summary_prompt(conversation: str, previous: str, extra: str, *, tool_result_chars: int) -> str:
    body = f'<conversation>\n{conversation}\n</conversation>\n'
    if previous:
        body += f'\n<previous-summary>\n{previous}\n</previous-summary>\n'
        task = snippets.render('compaction-update')
    else:
        task = snippets.render('compaction-start')
    clipped = (snippets.render('compaction-clipping', CHARACTERS=tool_result_chars) if tool_result_chars > 0 else "")
    return snippets.render('compaction-summary', CLIPPED=clipped, BODY=body, TASK=task,
                           HEADINGS=_HEADING_LINES, EXTRA=extra)


def replay_messages(cached: CachedRequest, history: Sequence[dict]) -> list | None:
    """The SDK messages of ``cached`` followed by those of the records
    ``history`` has added since, or None when ``history`` no longer starts
    with the records that request was built from."""
    sent = cached.history
    if len(history) < len(sent) or any(a != b for a, b in zip(sent, history, strict=False)):
        return None
    added = list(history[len(sent):])
    return [*cached.messages, *(cached.convo.render(added) if added else [])]


def _replay_prompt(history: Sequence[dict], extra: str) -> str:
    task = snippets.render('compaction-replay-update' if any(map(_is_summary, history)) else 'compaction-start')
    return snippets.render('compaction-replay', TASK=task, HEADINGS=_HEADING_LINES, EXTRA=extra)


def _summary_text(result: model_client.ModelStreamResult) -> str | None:
    """The summary in ``result``, or None when the reply calls a tool or has nothing but the headings asked for."""
    lines = {line.strip() for line in result.text.splitlines()}
    return None if result.tool_calls or lines <= {"", *_HEADING_LINES.splitlines()} else result.text.strip()


def _record_response(result: model_client.ModelStreamResult, *, model: str, provider_id: str | None, cfg: Config) -> None:
    usage_mod.record(result.usage, model=model, provider_id=provider_id,
                     session_file=cfg.session_file, seconds=result.elapsed_s)
    # The summary itself is in the compaction mark; a reply that was refused is only here.
    compaction_attempt.note(reply=result.text, finish_reason=result.finish_reason,
                            incomplete_reason=result.incomplete_reason)


def _max_output(cfg: Config, model: str, provider_id: str | None) -> int:
    """The output cap a summary request to ``model`` sends:
    COMPACTION_SUMMARY_TOKENS_MAX, held to the model's own output limit where
    that is known."""
    cap = min(compaction_settings.get_int(cfg, "COMPACTION_SUMMARY_TOKENS_MAX"),
              compaction_settings.get_int(cfg, "COMPACTION_SUMMARY_REQUEST_TOKENS_MAX"))
    known = model_metadata.resolve_max_output(model, provider_id)
    return min(cap, known) if known else cap


def _fills_headings(text: str) -> bool:
    """Whether ``text`` has something under one of the headings asked for. The
    chat's own system prompt is in force when its request is replayed, so a
    reply can be the agent going on with its work, or the headings left blank:
    neither may take the place of the history."""
    asked = _HEADING_LINES.splitlines()
    lines = [line.strip() for line in text.splitlines()]
    first = next((n for n, line in enumerate(lines) if line in asked), len(lines))
    return any(line not in asked and any(map(str.isalnum, line)) for line in lines[first:])


async def _summarize_replayed(cfg: Config, cached: CachedRequest, replayed: list, history: Sequence[dict],
                              extra: str) -> str | None:
    """The summary from ``replayed`` plus the instructions, sent as ``cached``
    went out but for its output cap; None when the provider takes no
    request like it or its reply is no summary."""
    request = cached.request
    prompt = _replay_prompt(history, extra)
    compaction_attempt.note(replayed_messages=len(replayed))
    try:
        result = await retry.call(lambda: model_client.stream_model_async(
            **request.call_arguments(),
            messages=[*replayed, ai.user_message(prompt)],
            tools=list(cached.tools) if cached.tools else None,
            max_output_tokens=_max_output(cfg, request.model, request.provider_id),
            on_text=lambda text: None,
            stream_limits=cached.stream_limits,
            session_file=cfg.session_file,
        ), retry.Budget.from_settings(cfg.settings))
    except ai.ProviderAPIError as exc:
        compaction_attempt.note(replay_refused=str(exc))
        if not provider_errors.refuses_request(exc):
            raise
        # Too long, or a shape this endpoint does not take (two user messages
        # in a row): the transcript request is one user message.
        return None
    _record_response(result, model=request.model, provider_id=request.provider_id, cfg=cfg)
    text = None if result.incomplete_reason else _summary_text(result)
    return text if text and _fills_headings(text) else None


def _replayable(cfg: Config, request: ModelRequest, route: Any) -> bool:
    """Whether ``request`` can carry the summary: reuse is on, the summarizer
    is the model the request went to, at the same provider, endpoint and
    key and under the same headers, and the output cap leaves room above a
    fixed thinking budget."""
    if not compaction_settings.get_bool(cfg, "COMPACTION_REUSE_CACHE"):
        return False
    if ((route.model, route.provider_id, route.base_url, route.api_key)
            != (request.model, request.provider_id, request.base_url, request.api_key)):
        return False
    if model_client.turn_headers(route.headers, cfg) != dict(request.headers or {}):
        return False
    return (request.thinking_budget is None
            or _max_output(cfg, request.model, request.provider_id) > request.thinking_budget)


async def summarize(cfg: Config, model: str, messages: list[dict], focus: str, guidance: str, *,
                    cached: CachedRequest | None = None, history: Sequence[dict] = ()) -> str:
    """The summary of ``messages``, the history before the kept tail.

    ``cached`` is the conversation's last request and ``history`` the whole
    current history. When `replay_messages` can extend that request to
    ``history``, the summary request replays it."""

    ask = routing.Ask("compaction", model=model, whole=model == cfg.model, here=True, beside=True)
    return await model_roles.run((*routing.asks_of(cfg), ask), lambda route: _summarize_on(
        route, cfg, messages, focus, guidance, cached=cached, history=history))


async def _summarize_on(route: routing.ModelRoute, cfg: Config, messages: list[dict], focus: str, guidance: str, *,
                        cached: CachedRequest | None, history: Sequence[dict]) -> str:
    """`summarize` on one route."""
    extra = ""
    if focus:
        extra += f'\nFocus: {focus.strip()}\n'
    if guidance:
        extra += f'\nPre-hook guidance/stdout:\n{guidance}\n'
    if cached is not None and _replayable(cfg, cached.request, route):
        replayed = replay_messages(cached, history)
        if replayed is not None:
            summary = await _summarize_replayed(cfg, cached, replayed, history, extra)
            if summary is not None:
                return summary
    previous, rest = _split_previous_summary(list(messages))
    tool_result_chars = compaction_settings.get_nonnegative_int(cfg, "COMPACTION_SUMMARY_RESULT_CHARS_MAX")
    limits = retry.StreamLimits.from_settings(cfg.settings)
    budget = retry.Budget.from_settings(cfg.settings)

    async def summarize_chunk(head: list[dict], depth: int, previous: str) -> str:
        prompt = _summary_prompt(serialize_conversation(head, tool_result_chars=tool_result_chars),
                                 previous, extra, tool_result_chars=tool_result_chars)
        try:
            result = await retry.call(lambda: model_client.stream_model_async(
                model_id=route.model,
                provider_id=route.provider_id,
                provider_base_url=route.base_url,
                provider_api_key=route.api_key,
                messages=[ai.user_message(prompt)],
                tools=None,
                max_output_tokens=_max_output(cfg, route.model, route.provider_id),
                reasoning_effort=route.pick.effort if route.pick is not None else None,
                on_text=lambda text: None,
                provider_headers=model_client.turn_headers(route.headers, cfg),
                provider_extra=routing.provider_extra_params(cfg),
                stream_limits=limits,
                settings=cfg.settings,
                session_file=cfg.session_file,
            ), budget)
        except ai.ProviderAPIError as exc:
            if not provider_errors.is_context_overflow_error(exc) or depth >= _SUMMARY_SPLIT_DEPTH or len(head) < 2:
                raise
            middle = len(head) // 2
            compaction_attempt.note(split_depth=depth + 1, split_error=str(exc))
            compaction_attempt.notice(msgs.SUMMARY_SPLIT, depth=depth + 1, stderr=False)
            # The older half is summarized first and its summary is the
            # previous summary the newer half updates, so the result is one
            # summary under one set of headings.
            older = await summarize_chunk(head[:middle], depth + 1, previous)
            try:
                return await summarize_chunk(head[middle:], depth + 1, older)
            except ai.ProviderAPIError as again:
                if not provider_errors.is_context_overflow_error(again):
                    raise
                # The newer half has no room for the older half's summary
                # beside it: it is summarized alone and the two are joined.
                return older + "\n\n" + await summarize_chunk(head[middle:], depth + 1, "")
        _record_response(result, model=route.model, provider_id=route.provider_id, cfg=cfg)
        if result.incomplete_reason:
            raise ValueError(msgs.SUMMARY_RESPONSE_INCOMPLETE.words(value=result.incomplete_reason))
        text = _summary_text(result)
        if text is None:
            raise ValueError(msgs.SUMMARY_RESPONSE_NO_TEXT.words())
        return text

    return await summarize_chunk(rest, 0, previous)
