"""The history record of a message, and the SDK message it becomes.

A turn keeps its conversation as records: OpenAI-shaped dicts (role,
content, tool_calls, tool_call_id, name) with js's own fields. An assistant
record may carry ``reasoning_content``; signed reasoning as
``reasoning_parts``, with the ``reasoning_layout`` and ``part_metadata`` of the
reply it came in; Claude's ``reasoning_blocks``; ``reasoning_from``, the
provider and model its signed reasoning came from; the reply's
``provider_metadata``; and an ``incomplete_reason``. A user record the user
did not write names its ``author`` (`js_message`), and so may a reply
(`credit_reply`); a user record may be ``steered`` or a ``resume_nudge``, and a
user or tool record may list media (`media.MEDIA_KEY`).

`assistant_record` writes the record of a model reply, `history_to_ai_messages`
turns records into the SDK messages every request sends, and
`drop_signed_reasoning` and `restart_thinking_turn` edit records whose signed
reasoning can no longer be replayed.
"""

from __future__ import annotations

import itertools
import json
import re
from collections.abc import Sequence
from pathlib import PurePath
from typing import TYPE_CHECKING, Any

import ai
import ai.types.messages

# reasoning imports only after settings, which tool_args loads.
from . import media, message_times, reasoning, routing, snippets, tool_args
from .text_bytes import byte_prefix, byte_size, byte_suffix

if TYPE_CHECKING:
    from .tool_calls import PendingToolCall

# Where js keeps an assistant message's `reasoning_blocks` on the SDK message.
JS_METADATA_KEY = "js"
_REASONING_BLOCK_TYPES = frozenset({"thinking", "redacted_thinking"})


def _command_error(name: str, content: str) -> bool:
    """Whether the tool result ``content`` of the tool ``name`` is an error:
    it starts with ERROR and is not what a command printed."""
    from .toolkit import results, tool_screen

    return results.result_text(content, command=tool_screen.declared(name).result == "command")[1]


def valid_reasoning_blocks(blocks: Any) -> list[dict[str, Any]] | None:
    """``blocks`` when it is a non-empty list of thinking blocks, else None."""
    valid = isinstance(blocks, list) and all(
        isinstance(b, dict) and b.get("type") in _REASONING_BLOCK_TYPES for b in blocks)
    return blocks if valid and blocks else None


# What an assistant record keeps only for the provider and model it came from:
# the reasoning parts with their provider metadata, that provider and model
# (`reasoning.reasoning_origin`), and where each part of the reply stood.
SIGNED_REASONING_KEYS = frozenset({"reasoning_parts", "reasoning_from", "reasoning_blocks", "reasoning_layout", "part_metadata"})


def _kept_metadata(part: Any) -> dict | None:
    """The provider metadata of a text or tool call part. Of an OpenAI
    Responses item that is a text's ``phase``: the part holds the rest."""
    kept = dict(part.provider_metadata or {})
    phase = ((kept.pop("openai", None) or {}).get("raw_item") or {}).get("phase")
    if phase is not None:
        kept["openai"] = {"raw_item": {"phase": phase}}
    return json.loads(json.dumps(kept, default=str)) or None


def assistant_record(message: ai.messages.Message, calls: Sequence[PendingToolCall], *,
                     reasoning_content: str, reasoning_blocks: list[dict[str, Any]] | None,
                     provider_metadata: Any, incomplete_reason: str | None,
                     provider_id: str | None, model_id: str | None) -> dict:
    """The history record of the model reply ``message``, its parts in the
    order they came. ``calls`` are the calls it makes, normalized: each
    stands for the tool call part at its ``source_index``, and a part none
    stands for was dropped. ``reasoning_blocks`` are Claude's thinking blocks
    from a chat-completions reply.

    A reply with provider metadata on a part (an Anthropic signature, an
    OpenAI Responses item) also keeps its layout: the length of each text, and
    "reasoning" or "tool_call" for each part `reasoning_parts` and
    `tool_calls` hold, in order. Metadata after a dropped or renamed call is
    left out, and signed reasoning with it: it covers the parts before it."""
    kept = {call.source_index: call for call in calls}
    texts: list[str] = []
    layout: list[int | str] = []
    thoughts: list[dict] = []
    metadata: list[dict | None] = []
    source_index = 0
    signed = changed = False
    for part in message.parts:
        if isinstance(part, ai.types.messages.ToolCallPart):
            call = kept.get(source_index)
            source_index += 1
            changed = changed or call is None or call.id != part.tool_call_id
            if call is None:
                continue
            layout.append("tool_call")
            metadata.append(None if changed else _kept_metadata(part))
        elif isinstance(part, ai.types.messages.TextPart):
            texts.append(part.text)
            layout.append(len(part.text))
            metadata.append(None if changed else _kept_metadata(part))
        elif isinstance(part, ai.types.messages.ReasoningPart):
            if changed and part.provider_metadata:
                continue
            thought: dict[str, Any] = {"text": part.text}
            if part.provider_metadata:
                thought["provider_metadata"] = json.loads(json.dumps(part.provider_metadata, default=str))
                signed = True
            thoughts.append(thought)
            layout.append("reasoning")
            metadata.append(None)
    record: dict = {"role": "assistant", "content": "".join(texts)}
    if calls:
        record["tool_calls"] = [
            {"id": call.id, "type": "function", "function": {"name": call.name, "arguments": call.arguments()}}
            for call in calls
        ]
    if reasoning_content:
        record["reasoning_content"] = reasoning_content
    if reasoning_blocks:
        record["reasoning_blocks"] = reasoning_blocks
    if isinstance(provider_metadata, dict) and provider_metadata:
        record["provider_metadata"] = provider_metadata
    if incomplete_reason:
        record["incomplete_reason"] = incomplete_reason
    if signed or any(metadata):
        if thoughts:
            record["reasoning_parts"] = thoughts
        record["reasoning_layout"] = layout
        if any(metadata):
            record["part_metadata"] = metadata
    if "reasoning_layout" in record or reasoning_blocks:
        record["reasoning_from"] = reasoning.reasoning_origin(provider_id, model_id)
    return record


def said(message: dict) -> Any:
    """What an assistant record says: its content, with Claude's narration
    (`reasoning.is_narration`) where it stood. The record keeps that among its
    reasoning, as the provider gets it back."""
    content = message.get("content")
    if not (message.get("reasoning_parts") or message.get("reasoning_blocks")):
        return content
    narrated = [thought["text"] for thought in message.get("reasoning_parts") or ()
                if reasoning.narrates(thought.get("provider_metadata"))]
    narrated += [block.get("thinking") or "" for block in message.get("reasoning_blocks") or ()
                 if reasoning.is_narration(block.get("signature"))]
    if not narrated:
        return content
    parts = _reply_parts(message)
    if parts is None:
        return "".join(narrated) + (content or "")
    return "".join(part.text for part in parts if isinstance(part, ai.types.messages.TextPart)
                   or isinstance(part, ai.types.messages.ReasoningPart) and reasoning.narrates(part.provider_metadata))


def _coerce_parts(content: Any) -> list[Any]:
    """Build ``ai`` message parts from string content or mixed values."""
    if isinstance(content, str):
        return [ai.types.messages.TextPart(text=content)]
    if isinstance(content, (list, tuple)):
        parts: list[Any] = []
        for item in content:
            if isinstance(item, str):
                parts.append(ai.types.messages.TextPart(text=item))
            elif isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str):
                parts.append(ai.types.messages.TextPart(text=item["text"]))
            elif hasattr(item, "kind"):
                parts.append(item)
            else:
                raise ValueError(f"unsupported message content item: {item!r}")
        return parts
    if hasattr(content, "kind"):
        return [content]
    raise ValueError(f"unsupported message content: {content!r}")


def _reply_parts(msg: dict) -> list[Any] | None:
    """The parts of the reply an assistant record was written from, in their
    order; None when the record holds no layout, or one its content, calls
    and reasoning no longer fill."""
    layout, content = msg.get("reasoning_layout"), msg.get("content")
    calls, thoughts = msg.get("tool_calls") or [], msg.get("reasoning_parts") or []
    metadata = msg.get("part_metadata")
    if not (isinstance(layout, list) and isinstance(content, str)
            and (metadata is None or len(metadata) == len(layout))
            and layout.count("reasoning") == len(thoughts)
            and layout.count("tool_call") == len(calls)
            and sum(item for item in layout if type(item) is int) == len(content)):
        return None
    next_thought, next_call = iter(thoughts), iter(calls)
    parts: list[Any] = []
    position = 0
    for item, own in zip(layout, metadata or [None] * len(layout), strict=True):
        if item == "reasoning":
            thought = next(next_thought)
            part = ai.thinking(thought["text"], provider_metadata=thought.get("provider_metadata"))
        elif item == "tool_call":
            part = _tool_call_part(next(next_call))
        else:
            part = ai.types.messages.TextPart(text=content[position:position + item])
            position += item
        parts.append(part.model_copy(update={"provider_metadata": own}) if own else part)
    return parts


# Ids for the messages and parts sent: no provider is told them, and the SDK's
# own cost more to draw than a text part to make.
_ids = map("js_{}".format, itertools.count())


def _message(role: str, parts: list[Any], metadata: dict | None = None) -> ai.messages.Message:
    return ai.messages.Message(id=next(_ids), role=role, parts=parts, provider_metadata=metadata)


def _text_part(text: str) -> ai.types.messages.TextPart:
    return ai.types.messages.TextPart(id=next(_ids), text=text)


def _tool_call_part(tc: dict) -> ai.types.messages.ToolCallPart:
    fn = tc.get("function", {})
    return ai.types.messages.ToolCallPart(
        id=next(_ids), tool_call_id=tc.get("id", ""), tool_name=fn.get("name", ""),
        tool_args=tool_args.sdk_safe_tool_args(fn.get("arguments", "")))


def _file_parts(record: dict, vision: bool) -> list[ai.types.messages.FilePart]:
    """The file parts for the media a history record lists; none without
    ``vision``. A part whose bytes the store no longer has is left out."""
    if not vision:
        return []
    parts = []
    for part in record.get(media.MEDIA_KEY) or ():
        data = media.load(part) if media.is_part(part) else None
        if data is not None:
            parts.append(ai.types.messages.FilePart(data=data, media_type=part["mime"]))
    return parts


def _told_of_media(content: Any, record: dict, vision: bool) -> Any:
    """``content``, saying so when ``record`` lists media the model is not sent."""
    if not vision and record.get(media.MEDIA_KEY) and isinstance(content, str):
        return f"{content}\n[Not shown to you: this model accepts text only, so the attached image was dropped.]"
    return content


# The longest tool call id a media label names; the text budgets count every
# label at this width.
MEDIA_LABEL_ID_MAX = 64
# The most bytes of a result's first line a media label repeats.
MEDIA_LABEL_HEAD_MAX = 120


def _middle_cap(text: str, budget: int) -> str:
    """``text`` in at most ``budget`` bytes, its middle elided."""
    if byte_size(text) <= budget:
        return text
    remaining = budget - byte_size("…")
    front = remaining // 2
    return byte_prefix(text, front) + "…" + byte_suffix(text, remaining - front)


def _media_label_head(text: str) -> str:
    """The first line of ``text`` in MEDIA_LABEL_HEAD_MAX bytes. A long
    VISUAL_FILE line keeps its file's name, which tells one result's media
    from another's, before its directory and then its mime and size."""
    head = text.split("\n", 1)[0]
    if byte_size(head) <= MEDIA_LABEL_HEAD_MAX:
        return head
    if head.startswith("VISUAL_FILE "):
        path, separator, metadata = head[len("VISUAL_FILE "):].rpartition(" mime=")
        if separator and re.fullmatch(r"[A-Za-z0-9.+_-]+/[A-Za-z0-9.+_-]+(?: size=\d+ bytes)?", metadata):
            prefix = "VISUAL_FILE …/"
            head = prefix + _middle_cap(PurePath(path).name, MEDIA_LABEL_HEAD_MAX - byte_size(prefix))
            trailer = " mime=" + metadata
            return head + trailer if byte_size(head + trailer) <= MEDIA_LABEL_HEAD_MAX else head
    return _middle_cap(head, MEDIA_LABEL_HEAD_MAX)


def media_label(tool_call_id: str, text: str) -> str:
    """The text of the user message that carries a tool result's media. A
    batch's media messages all follow its tool messages, so the label names
    the call and the first line of the result's text."""
    head = _media_label_head(text)
    return f'[media of tool result {byte_prefix(tool_call_id, MEDIA_LABEL_ID_MAX)}: {head}]'


class SentMessages(list):
    """The SDK messages of one turn. It only grows: a rewrite of the history
    makes a new one, and no message in it changes. ``written`` is what the
    provider keeps of the messages it has written out (`chat_completions`)."""

    written: Any = None

    def take_written(self, other: list | None, count: int) -> None:
        """Go on with what is written of ``other``, whose first ``count``
        messages these start with. When a request after them failed, more may
        be written, which these need not go on with: it is written anew."""
        if isinstance(other, SentMessages) and other.written is not None and other.written.count <= count:
            self.written, other.written = other.written, None


def history_to_ai_messages(
    system: str, messages: list[dict], *, provider_id: str | None = None,
    model_id: str | None = None, vision: bool = False,
) -> list[ai.messages.Message]:
    """Convert the harness JSONL history into ``ai.messages.Message`` objects.

    The harness history uses OpenAI-shaped dicts. We translate them at the
    provider boundary so the runtime itself keeps the stable JSONL schema.
    OpenAI chat-completions transports replay all reasoning to preserve the
    generated prefix; other transports retain tool-call reasoning only.

    * ``role == "system"`` -> ``ai.system_message(system)``
    * ``role == "user"`` -> ``ai.user_message(content)``
    * ``role == "assistant"`` -> ``ai.assistant_message`` with text,
      reasoning, and tool call parts. Signed reasoning (``reasoning_parts``)
      replays whole, signatures included, when the record's
      ``reasoning_from`` is this ``provider_id`` and ``model_id``; so do
      Claude's thinking blocks (``reasoning_blocks``).
    * ``role == "tool"`` -> ``ai.tool_message`` with a ``ToolResultPart``.

    With ``vision``, the media a user record lists (`js.media`) follow its
    text as file parts. A tool record's media go in a user message after the
    last tool message of its batch: tool results must stay contiguous, and
    the providers' tool-result converters send text only. The same records
    give the same messages on every turn, so the provider's prompt cache
    keeps matching past an image.
    """
    preserve_reasoning = routing.resolve_wire(provider_id).chat_completions
    out: list[ai.messages.Message] = []
    if system:
        out.append(ai.system_message(system))
    batch_media: list[ai.messages.Message] = []

    for msg in messages:
        role = msg.get("role")
        if role != "tool" and batch_media:
            out.extend(batch_media)
            batch_media = []
        if role == "system":
            # History system entries are rare; treat like explicit system text.
            out.append(ai.system_message(str(msg.get("content", ""))))
        elif role == "user":
            content = _told_of_media(msg.get("content", ""), msg, vision)
            files = _file_parts(msg, vision)
            if isinstance(content, str) and not files:
                out.append(_message("user", [_text_part(content)]))
            else:
                out.append(ai.user_message(*(_coerce_parts(content) if content else []), *files))
        elif role == "assistant":
            calls = msg.get("tool_calls", []) or []
            own = reasoning.replays_signed_reasoning(msg.get("reasoning_from"), provider_id, model_id)
            parts = _reply_parts(msg) if own else None
            if parts is None:
                parts = []
                reasoning_text = msg.get("reasoning_content")
                if reasoning_text and (preserve_reasoning or calls):
                    parts.append(ai.types.messages.ReasoningPart(id=next(_ids), text=str(reasoning_text)))
                if content := said(msg):
                    parts.extend([_text_part(content)] if isinstance(content, str) else _coerce_parts(content))
                parts.extend(map(_tool_call_part, calls))
            if not calls and not any(isinstance(part, ai.types.messages.TextPart) and part.text for part in parts):
                # A reply cancelled while it was still thinking holds only
                # reasoning. Providers refuse an assistant message with no
                # content and no tool calls (llama.cpp: "Assistant message must
                # contain either 'content' or 'tool_calls'"), so it is not sent.
                continue
            metadata = msg.get("provider_metadata")
            # The record's top-level reasoning_blocks is the one copy js
            # replays; a js entry here is never read.
            metadata = ({k: v for k, v in metadata.items() if k != JS_METADATA_KEY} if isinstance(metadata, dict) else {})
            # Claude's thinking blocks are signed: they go back only to the
            # provider and model that wrote them, as signed reasoning parts do.
            if own and (blocks := valid_reasoning_blocks(msg.get("reasoning_blocks"))) is not None:
                metadata[JS_METADATA_KEY] = {"reasoning_blocks": blocks}
            out.append(_message("assistant", parts, metadata or None))
        elif role == "tool":
            content = _told_of_media(msg.get("content"), msg, vision)
            name = msg.get("name", "")
            is_error = isinstance(content, str) and content.startswith("ERROR") and _command_error(str(name), content)
            out.append(_message("tool", [ai.types.messages.ToolResultPart(
                id=next(_ids), tool_call_id=msg.get("tool_call_id", ""), tool_name=name, result=content,
                result_kind="error" if is_error else "json")]))
            files = _file_parts(msg, vision)
            if files:
                label = media_label(str(msg.get("tool_call_id", "")), str(content or ""))
                batch_media.append(ai.user_message(ai.types.messages.TextPart(text=label), *files))
        else:
            raise ValueError(f"unsupported history role: {role!r}")

    out.extend(batch_media)
    return out


def drop_signed_reasoning(messages: list[dict], start: int = 0) -> int:
    """Remove the signed reasoning of every message from ``start`` on, in place.

    A signature (an Anthropic thinking signature, an OpenAI Responses encrypted item) is
    bound to the history before it, so once js edits an earlier message the
    signed reasoning after that edit cannot be replayed. Each changed message
    is replaced by a copy that keeps ``reasoning_content`` and what it `said`. Returns how many
    messages changed.
    """
    signed = [(index, msg) for index, msg in enumerate(messages[start:] if start else messages, start)
              if not SIGNED_REASONING_KEYS.isdisjoint(msg)]
    for index, msg in signed:
        messages[index] = {k: v for k, v in (msg | {"content": said(msg)}).items() if k not in SIGNED_REASONING_KEYS}
    return len(signed)


def js_message(content: str, *, author: str = "js", **flags: bool) -> dict:
    """A user message the user did not write: ``author`` is `js`, or the name
    of the agent it is from. ``flags`` are the record's own (``steered``). A
    message with no author is the user's; no provider is sent the field."""
    return {"role": "user", "content": content, "author": author, **flags}


def newest_reply(messages: list[dict]) -> int | None:
    """Where the newest reply in ``messages`` is."""
    return next((at for at in reversed(range(len(messages))) if messages[at].get("role") == "assistant"), None)


def credit_reply(messages: list[dict], agent: str) -> None:
    """Name ``agent`` the author of the newest reply, unless it has one: in a
    chat kept in no file, no record says who wrote it."""
    at = newest_reply(messages)
    if at is not None and author(messages[at]) is None:
        messages[at] = {**messages[at], "author": agent}


def author(message: dict) -> str | None:
    """Who wrote a message, None for the user and for a reply no one is
    credited with. A ``resume_nudge`` from before the field is js's."""
    return message.get("author") or ("js" if message.get("resume_nudge") else None)


def opens_turn(message: dict) -> bool:
    """Whether a user message opened a turn. A ``steered`` one or a
    ``resume_nudge`` joined a turn already running."""
    return message.get("role") == "user" and not message.get("steered") and not message.get("resume_nudge")


def turn_answer(messages: list[dict]) -> str:
    """The answer of the turn that ended ``messages``: the text of its last
    assistant message, after the text of each one before it that the output
    cap cut short. "" when they have none."""
    parts: list[str] = []
    resumed = True
    for message in reversed(messages):
        role = message.get("role")
        if role == "assistant" and resumed:
            content = said(message)
            parts.append(content if isinstance(content, str) else "")
            resumed = False
        elif message.get("resume_nudge"):
            resumed = True
        elif role == "user" or parts:
            break
    return "".join(reversed(parts))


def restart_thinking_turn(messages: list[dict], *, require_tool_calls: bool) -> int:
    """Recast an unrestorable assistant turn as user context with completed results.

    Earlier turns keep their signed blocks. The new user context contains the
    visible replies, calls and results so the next reply can use work already done.
    """

    latest = newest_reply(messages)
    if latest is None or (require_tool_calls and not messages[latest].get("tool_calls")):
        return 0

    start = next((at + 1 for at in range(latest - 1, -1, -1) if opens_turn(messages[at])), 0)
    end = next((i for i in range(latest + 1, len(messages)) if opens_turn(messages[i])), len(messages))
    tail = messages[start:end]
    rewritten: list[dict] = []
    context: list[dict] = []

    def flush_context() -> None:
        if context:
            rewritten.append(message_times.note_time(js_message(
                snippets.render('flush-context') + json.dumps(context, ensure_ascii=False))))
            context.clear()

    for msg in tail:
        if msg.get("role") == "user":
            flush_context()
            rewritten.append(msg)
        else:
            context.append({key: value for key, value in (msg | {"content": said(msg)}).items()
                            if key in {"role", "content", "tool_calls", "tool_call_id", "name"}})
    flush_context()
    messages[start:end] = rewritten
    return len(tail)
