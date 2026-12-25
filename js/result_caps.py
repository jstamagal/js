from __future__ import annotations

import base64
import math
import os
from dataclasses import replace
from typing import Any

from . import imagefit, tool_result_messages, toolkit as T
from .capped_process import truncation_marker
from .media import IMAGE_RESULT_PREFIX
from .text_bytes import byte_size, cap_text, elide, fits, well_formed
from .toolkit.core import Output, Page, ToolContext, ToolResult, is_image_marker
from .toolkit.results import cap_result_text, is_spilled, spill_oversized_result

# Media blocks use TOOL_MEDIA_MAX, not the text budgets; a resource blob does too unless text/*.
_MEDIA_BLOCKS = frozenset({"image", "audio"})


def _text_blobs_as_text(result: ToolResult) -> ToolResult:
    """``result`` with each embedded resource whose blob is text/* given as
    its decoded text, so both text budgets count and clip it; unchanged (same
    object) when there is none. A blob that is not valid base64 stays."""
    blocks: list[dict] = []
    changed = False
    for block in result.blocks:
        resource = block.get("resource") if block.get("type") == "resource" else None
        if (isinstance(resource, dict) and resource.get("blob") is not None
                and not isinstance(resource.get("text"), str)
                and str(resource.get("mimeType", "")).lower().startswith("text/")):
            try:
                data = base64.b64decode(str(resource["blob"]), validate=True)
            except (ValueError, TypeError):
                blocks.append(block)
                continue
            text = data.decode("utf-8", "replace")
            blocks.append({**block, "resource": {k: v for k, v in resource.items() if k != "blob"} | {"text": text}})
            changed = True
        else:
            blocks.append(block)
    return replace(result, blocks=blocks) if changed else result


def _media_payload(block: dict) -> str | None:
    kind = block.get("type")
    if kind in _MEDIA_BLOCKS:
        return str(block.get("data", ""))
    resource = block.get("resource") if kind == "resource" else None
    if isinstance(resource, dict) and not isinstance(resource.get("text"), str) and resource.get("blob") is not None:
        return str(resource["blob"])
    return None


def _tool_result_content_size(result: ToolResult) -> int:
    """Media block data is left out; its metadata line counts toward the budget."""
    return max(byte_size(tool_result_messages.provider_text(result)), byte_size(result.dehydrated()))


def _result_size(result: Any) -> int:
    if isinstance(result, ToolResult):
        return _tool_result_content_size(result)
    if _image_marker_stub(result) is not None:
        return byte_size(tool_result_messages.provider_text(result))
    return byte_size(result)


# An object, so a block that came as JSON cannot carry it.
_MEDIA_NOTICE = object()


_MEDIA_NOTICE_MAX = 240


def _is_media_notice(block: dict) -> bool:
    return block.get("media_notice") is _MEDIA_NOTICE


def _without_notice_marks(result: ToolResult) -> ToolResult:
    if not any("media_notice" in block for block in result.blocks):
        return result
    return replace(result, blocks=[{k: v for k, v in block.items() if k != "media_notice"}
                                   for block in result.blocks])


def _media_notice(kind: str, mime: str, reason: str) -> str:
    notice = f'[{elide(str(kind), 48)} {elide(str(mime), 48)} dropped: {reason}]'
    return cap_text(notice, _MEDIA_NOTICE_MAX, "]")


def _media_names(block: dict) -> tuple[str, str]:
    resource = block.get("resource") if block.get("type") == "resource" else None
    if isinstance(resource, dict):
        return ('embedded resource {resource_get_uri}'.format(resource_get_uri=resource.get('uri', '')),
                str(resource.get("mimeType", "application/octet-stream")))
    return str(block.get("type")), str(block.get("mimeType", "application/octet-stream"))


def _with_short_names(block: dict) -> dict:
    out = dict(block)
    if "mimeType" in out:
        out["mimeType"] = elide(str(out["mimeType"]), 48)
    resource = out.get("resource")
    if isinstance(resource, dict):
        out["resource"] = {**resource, **{key: elide(str(resource[key]), 48)
                                          for key in ("uri", "mimeType", "name") if key in resource}}
    return out


def _overflow(blocks: list[dict], budget: int, is_error: bool) -> int:
    return max(0, _tool_result_content_size(ToolResult(blocks, is_error=is_error)) - budget)


def _dehydrate_capped_result(result: ToolResult, budget: int, marker: str) -> ToolResult:
    """The budget covers text, separators and the ERROR prefix, not the media data."""
    is_error = result.is_error
    media = [_with_short_names(block) for block in result.blocks if _media_payload(block) is not None]
    notices = [str(block.get("text", "")) for block in result.blocks if _is_media_notice(block)]
    text = ToolResult([block for block in result.blocks
                       if _media_payload(block) is None and not _is_media_notice(block)],
                      is_error=is_error).dehydrated()
    kept: list[dict] = []
    if notices:
        joined = "\n".join(notices)
        cap = budget
        while cap > 0:
            notice = {"type": "text", "text": cap_text(joined, cap, "]"), "media_notice": _MEDIA_NOTICE}
            over = _overflow([notice], budget, is_error)
            if not over:
                kept.append(notice)
                break
            cap -= over
    dropped: list[dict] = []
    if not _overflow([*kept, *media], budget, is_error):
        kept.extend(media)
    else:
        bare = {"type": "text", "text": '[media dropped]', "media_notice": _MEDIA_NOTICE}
        for block in media:
            if not _overflow([*kept, block, bare], budget, is_error):
                kept.append(block)
            else:
                dropped.append(block)
    if dropped:
        joined = "\n".join(_media_notice(*_media_names(block), f'no room in a {budget}-byte result')
                           for block in dropped)
        cap = budget - _tool_result_content_size(ToolResult(kept, is_error=is_error)) - (1 if kept else 0)
        for wording in (joined, '[media dropped]'):
            notice = {"type": "text", "text": cap_text(wording, max(cap, 0), "]"), "media_notice": _MEDIA_NOTICE}
            if notice["text"] and not _overflow([*kept, notice], budget, is_error):
                kept.append(notice)
                break
    room = budget - _tool_result_content_size(ToolResult(kept, is_error=is_error)) - (1 if kept else 0)
    while room > 0:
        block = {"type": "text", "text": cap_text(text + marker, room, marker)}
        over = _overflow([block, *kept], budget, is_error) if block["text"] else room
        if not over:
            kept.insert(0, block)
            break
        room -= over
    if not kept:
        kept = [{"type": "text", "text": ""}]
    if _overflow(kept, budget, is_error):
        # An error result is persisted with an ERROR: prefix that a tiny budget cannot hold.
        return ToolResult.text(cap_text("ERROR", budget, ""))
    return ToolResult(kept, is_error=is_error)


def _limit(setting: int | None) -> int | None:
    """Settings read 0 as no cap; the cap helpers read 0 as zero bytes."""
    return None if setting is None or setting <= 0 else setting


def _fit_images(result: ToolResult) -> ToolResult:
    blocks: list[dict] = []
    for block in result.blocks:
        blocks.append(block)
        mime = str(block.get("mimeType", ""))
        if block.get("type") != "image" or not mime.startswith("image/"):
            continue
        try:
            data = base64.b64decode(str(block.get("data", "")), validate=True)
        except (ValueError, TypeError):
            continue
        fitted = imagefit.fit(data, mime)
        if fitted is None or not fitted.changed:
            continue
        blocks[-1] = {**block, "data": base64.b64encode(fitted.data).decode("ascii"), "mimeType": fitted.mime}
        blocks.append({"type": "text", "media_notice": _MEDIA_NOTICE, "text": fitted.note})
    return result if blocks == result.blocks else replace(result, blocks=blocks)


def _cap_media(result: ToolResult, media_max: int | None) -> ToolResult:
    if media_max is None:
        return result
    blocks: list[dict] = []
    for block in result.blocks:
        payload = _media_payload(block)
        size = byte_size(payload) if payload is not None else 0
        if size > media_max:
            kind, mime = _media_names(block)
            blocks.append({"type": "text", "media_notice": _MEDIA_NOTICE, "text": _media_notice(
                kind, mime, f'{size} bytes is over TOOL_MEDIA_MAX ({media_max}); capture a smaller region or a lower resolution')})
        else:
            blocks.append(block)
    return result if blocks == result.blocks else replace(result, blocks=blocks)


def _image_marker_stub(result: Any) -> str | None:
    if not is_image_marker(result):
        return None
    parts = result.split("\t", 3)
    return parts[3] if len(parts) == 4 else ""


def _cap_image_marker(result: str, cap_bytes: int | None, media_max: int | None) -> str:
    parts = result.split("\t", 3)
    if len(parts) != 4:
        result = well_formed(result)
        return cap_text(result, cap_bytes, "]") if cap_bytes is not None else result
    _prefix, path, mime, stub = parts
    # The path stays as the filesystem names it (the file is read by it); the
    # text the model and the session see is made strictly UTF-8.
    mime, stub = well_formed(mime), well_formed(stub)
    result = f"{IMAGE_RESULT_PREFIX}{path}\t{mime}\t{stub}"
    try:
        size = 4 * math.ceil(os.path.getsize(path) / 3)
    except OSError:
        size = 0
    notice = None
    if media_max is not None and size > media_max:
        notice = _media_notice("image", mime, f'{size} bytes is over TOOL_MEDIA_MAX ({media_max}); capture a smaller region or a lower resolution')
    elif cap_bytes is not None and byte_size(tool_result_messages.provider_text(result)) > cap_bytes:
        notice = _media_notice("image", mime, f'no room in a {cap_bytes}-byte result')
    if notice is None:
        return result
    return cap_text(notice, cap_bytes, "]") if cap_bytes is not None else notice


def _well_formed_key(key: Any, taken: set) -> Any:
    if not isinstance(key, str) or well_formed(key) is key:
        return key
    fixed = key.encode("utf-8", "backslashreplace").decode("utf-8")
    while fixed in taken:
        fixed += "~"
    return fixed


def _well_formed_value(value: Any) -> Any:
    if isinstance(value, str):
        return well_formed(value)
    if isinstance(value, dict):
        taken = {k for k in value if not isinstance(k, str) or well_formed(k) is k}
        out: dict = {}
        for k, v in value.items():
            nk = _well_formed_key(k, taken)
            taken.add(nk)
            out[nk] = _well_formed_value(v)
        return out
    if isinstance(value, (list, tuple)):
        return type(value)(_well_formed_value(v) for v in value)
    return value


def _well_formed_result(result: ToolResult) -> ToolResult:
    blocks = [_well_formed_value(block) for block in result.blocks]
    if blocks == result.blocks:
        return result
    return replace(result, blocks=blocks)


def cap_result(result: Any, cap_bytes: int, inline_cap: int | None = None,
                context: ToolContext | None = None) -> Any:
    """Spill-then-clip a tool result.

    inline_cap (TOOL_RESULT_INLINE_MAX) sends anything larger to a
    file first, so what the model loses is only its position in the text, not
    the text. cap_bytes bounds the preview after that; a recovery notice alone
    may exceed it so the full result remains reachable. A ToolResult (an MCP
    tool's) is not held to inline_cap: past cap_bytes its text is spilled the
    same way. A read's `Page` keeps to inline_cap itself and is never spilled:
    past cap_bytes it is a shorter page.

    Original contract below: clip to the byte cap, leaving a visible marker when
    the slice actually shortens it, so a truncated leaf result never looks like
    the tool simply stopped early. A cap of 0 or less means unlimited (matches
    the settings convention)."""
    limits = context if context is not None else T.STOCK_CONTEXT
    if isinstance(result, ToolResult):
        result = _without_notice_marks(_well_formed_result(_text_blobs_as_text(result)))
        result = _cap_media(_fit_images(result), _limit(int(getattr(limits, "max_tool_media_bytes", 0) or 0)))
        # Past the cap its text is spilled whole to a file, so the preview
        # the model gets loses nothing; the cut below is for a spill that
        # cannot be written.
        if 0 < cap_bytes < _tool_result_content_size(result):
            spilled = _spill_tool_result(result, cap_bytes, "TOOL_RESULT_MAX", context)
            if spilled is not result:
                # Its notice stays whole even past a cap too small to hold it.
                return spilled
            marker = f"\n{truncation_marker(cap_bytes, 'TOOL_RESULT_MAX')}"
            return _dehydrate_capped_result(result, cap_bytes, marker)
        return result
    if not isinstance(result, str):
        return result
    if isinstance(result, Page):
        return result.within(cap_bytes) if cap_bytes > 0 else result
    if _image_marker_stub(result) is not None:
        return _cap_image_marker(result, _limit(cap_bytes),
                                 _limit(int(getattr(limits, "max_tool_media_bytes", 0) or 0)))
    # A lone surrogate (surrogateescape read, json.loads) would crash whichever
    # strict encode meets it next; it reaches the model as `?`.
    is_content = isinstance(result, Output)
    result = well_formed(result)
    if is_content and not isinstance(result, Output):
        result = Output(result)
    if inline_cap is None:
        inline_cap = int(getattr(limits, "max_tool_result_inline_bytes", 0) or 0)
    if inline_cap > 0 and not fits(result, inline_cap):
        result = spill_oversized_result(result, inline_cap, spill_dir=getattr(context, "tool_results_dir", None))
    if cap_bytes > 0:
        result = cap_result_text(result, cap_bytes, f"\n{truncation_marker(cap_bytes, 'TOOL_RESULT_MAX')}")
    return Output(result) if is_content and not isinstance(result, Output) else result


def _spill_tool_result(result: ToolResult, budget: int, limit_name: str,
                       context: ToolContext | None) -> ToolResult:
    """``result``, whose text is over ``budget`` bytes, with it spilled to a
    tool-results file: a head of the text and the notice naming the file
    in place of its text blocks, its media and js's media notices after them.
    A head and notice that `cap_result` made already are only shortened.
    Unchanged (same object) when the file cannot be written."""
    kept = [block for block in result.blocks if _media_payload(block) is not None or _is_media_notice(block)]
    text = ToolResult([block for block in result.blocks if block not in kept], is_error=result.is_error).dehydrated()
    room = budget - (_tool_result_content_size(ToolResult(kept, is_error=result.is_error)) + 1 if kept else 0)
    if is_spilled(earlier := result.blocks[0].get("text")):
        return replace(result, blocks=[{"type": "text", "text": cap_result_text(earlier, max(1, room), "")}, *kept])
    spilled = spill_oversized_result(text, max(1, room), limit_name=limit_name,
                                     spill_dir=getattr(context, "tool_results_dir", None))
    if spilled is text:
        return result
    return replace(result, blocks=[{"type": "text", "text": spilled}, *kept])


def _fair_share_ceiling(sizes: list[int], budget: int) -> int:
    """Largest L with sum(min(size, L)) <= budget; expects sizes that together exceed budget."""
    remaining = budget
    for i, size in enumerate(sorted(sizes)):
        share = remaining // (len(sizes) - i)
        if size > share:
            return share
        remaining -= size
    return -1


def cap_batch_results(results: list[Any], cap_bytes: int, *, context: ToolContext | None = None,
                      limit_name: str = "PARALLEL_RESULTS_MAX") -> list[Any]:
    """Clip one turn's batch of tool results down to an aggregate budget.

    The per-result cap (max_tool_result_bytes) can't stop N parallel calls from
    each returning a legal 256 KB and burying the turn under 2 MB, so the batch
    gets its own ceiling. Biggest results lose bytes first — a turn of one fat
    result and six small ones only clips the fat one. A clipped text is
    spilled whole to a tool-results file of ``context`` first, so its preview
    names where the rest is; one already spilled keeps its notice, and a
    read's `Page` becomes a shorter one. 0 or less = unlimited.
    ``limit_name`` is what a notice says it was over.
    """
    if cap_bytes <= 0:
        return results
    # A character is at most four bytes.
    if (all(isinstance(r, str) and _image_marker_stub(r) is None for r in results)
            and 4 * sum(map(len, results)) <= cap_bytes):
        return results
    sizes = [_result_size(r) for r in results]
    if sum(sizes) <= cap_bytes:
        return results
    marker, share = f"\n{truncation_marker(cap_bytes, limit_name)}", f"its share of {limit_name}"
    allowance = _fair_share_ceiling(sizes, cap_bytes)
    capped: list[Any] = []
    for result, size in zip(results, sizes, strict=True):
        if size <= allowance:
            capped.append(result)
        elif isinstance(result, Page):
            capped.append(result.within(allowance))
        elif isinstance(result, ToolResult):
            spilled = _spill_tool_result(result, allowance, share, context)
            capped.append(spilled if spilled is not result else _dehydrate_capped_result(result, allowance, marker))
        elif _image_marker_stub(result) is not None:
            capped.append(_cap_image_marker(result, allowance, None))
        else:
            if not is_spilled(result):
                result = spill_oversized_result(result, allowance, limit_name=share,
                                                spill_dir=getattr(context, "tool_results_dir", None))
            text = cap_result_text(result, allowance, marker)
            capped.append(Output(text) if isinstance(result, Output) and not isinstance(text, Output) else text)
    return capped
