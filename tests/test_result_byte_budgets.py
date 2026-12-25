import base64
import io
import json
import os

import ai
import ai.types.messages
import pytest
from turn_driver import config, registry, run

from js import media, result_caps, runtime, settings, tool_result_messages
from js.mcp.host import mcp_tool_result
from js.text_bytes import byte_size, cap_text
from js.toolkit.core import Tool, ToolContext, ToolResult


@pytest.mark.parametrize("cap", [1, 10, 64, 129])
@pytest.mark.parametrize("text", ["é" * 200, "😀" * 200], ids=["two-byte", "four-byte"])
def test_hard_result_caps_include_marker_bytes(cap, text):
    result = result_caps.cap_result(text, cap, ToolContext(max_tool_result_inline_bytes=0))
    assert len(result.encode("utf-8")) <= cap
    assert "�" not in result
    # Not a bare head of the text: something in it says that it was cut.
    assert not text.startswith(result)
    assert result_caps.cap_result("é", 2, ToolContext(max_tool_result_inline_bytes=0)) == "é"


def test_spill_counts_utf8_and_budgets_notice_and_preview(tmp_path):
    text = "é😀" * 300
    result = result_caps.spill_oversized_result(text, 1000, spill_dir=tmp_path)
    [saved] = tmp_path.glob("result-*.txt")
    assert saved.read_bytes() == text.encode("utf-8")
    assert str(saved) in result and "1800" in result.replace(str(saved), "")
    assert len(result.encode("utf-8")) <= 1000
    assert "�" not in result


def test_spill_threshold_is_bytes_even_when_notice_cannot_fit(tmp_path):
    result = result_caps.spill_oversized_result("é" * 100, 150, spill_dir=tmp_path)
    [saved] = tmp_path.glob("result-*.txt")
    assert saved.read_bytes() == ("é" * 100).encode()
    # The notice alone, whole: its size and its file, and none of the text.
    assert str(saved) in result and "200" in result.replace(str(saved), "")
    assert "é" not in result


def test_dispatch_spills_by_the_active_context_inline_limit(tmp_path, monkeypatch):
    from js import paths

    monkeypatch.setattr(runtime.T.STOCK_CONTEXT, "max_tool_result_inline_bytes", 0)
    payload = "é" * 5000
    probe = Tool("probe", "test", lambda: payload, {})

    turn = run(tmp_path, monkeypatch, registry(probe), [[("p", "probe", "{}")]],
               cfg=config(tmp_path, max_tool_result_inline_bytes=1000, max_tool_result_bytes=0))

    delivered = turn.results()["p"]
    assert byte_size(delivered) < byte_size(payload)
    saved = next(paths.tool_results_dir(tmp_path / ".js" / "var" / "sessions" / "turn-test").glob("result-*.txt"))
    assert saved.read_bytes() == payload.encode("utf-8")
    assert str(saved) in delivered


def test_an_mcp_result_past_the_result_cap_is_spilled_whole(tmp_path, monkeypatch):
    """What an MCP tool returns past TOOL_RESULT_MAX reaches a file whole and
    the model gets its head and the file's path, as any other tool's result;
    its image goes along."""
    page = "".join(f"line {n}\n" for n in range(60_000))
    shot = base64.b64encode(_png(64, 1)).decode()

    def browse():
        return mcp_tool_result({"content": [
            {"type": "text", "text": page}, {"type": "image", "data": shot, "mimeType": "image/png"}]})

    cfg = config(tmp_path, settings={"VISION": True}, max_tool_result_bytes=settings.default_value("TOOL_RESULT_MAX"))
    turn = run(tmp_path, monkeypatch, registry(Tool("browse", "test", browse, {})), [[("b", "browse", "{}")]], cfg=cfg)

    [record] = [m for m in turn.messages if m.get("role") == "tool"]
    assert byte_size(record["content"]) <= settings.default_value("TOOL_RESULT_MAX")
    assert record["content"].startswith("line 0\nline 1\n")
    [saved] = tmp_path.rglob("result-*.txt")
    assert saved.read_text(encoding="utf-8") == page
    assert str(saved) in record["content"] and "TOOL_RESULT_MAX" in record["content"]
    assert record.get(media.MEDIA_KEY)


def test_batch_caps_multibyte_and_structured_text(tmp_path):
    results = ["😀" * 1000, ToolResult.text("é" * 1000), "ok"]
    capped = result_caps.cap_batch_results(results, 2000, context=ToolContext(cwd=tmp_path))
    assert sum(byte_size(r.dehydrated() if isinstance(r, ToolResult) else r) for r in capped) <= 2000
    assert capped[-1] == "ok"
    # What the cap took is in the file each clipped result names, also when it is cut again.
    capped = result_caps.cap_batch_results(capped, 1000, context=ToolContext(cwd=tmp_path))
    for whole, clipped in zip(("😀" * 1000, "é" * 1000), capped, strict=False):
        text = clipped.dehydrated() if isinstance(clipped, ToolResult) else clipped
        [path] = [p for p in tmp_path.rglob("result-*.txt") if str(p) in text]
        assert path.read_text(encoding="utf-8") == whole


def test_cap_text_zero_means_no_share_not_unlimited():
    assert cap_text("overflow", 0, "[truncated]") == ""


def test_media_over_tool_media_max_is_replaced_by_a_line_naming_the_cap(monkeypatch):
    monkeypatch.setattr(runtime.T.STOCK_CONTEXT, "max_tool_media_bytes", 1000)
    result = ToolResult([{"type": "image", "data": "x" * 5000, "mimeType": "image/png"}])
    capped = result_caps.cap_result(result, 100000)
    assert [block["type"] for block in capped.blocks] == ["text"]
    assert "TOOL_MEDIA_MAX" in capped.blocks[0]["text"]


def _png(side: int, shade: int = 0) -> bytes:
    image = pytest.importorskip("PIL.Image")
    out = io.BytesIO()
    # Uncompressed grayscale makes the PNG just over side * side bytes.
    image.new("L", (side, side), color=shade).save(out, format="PNG", compress_level=0)
    return out.getvalue()


@pytest.mark.parametrize("side, count", [(400, 1), (800, 1), (400, 3)])
def test_screenshots_reach_the_provider_under_the_stock_caps(side, count, tmp_path, monkeypatch):
    image_module = pytest.importorskip("PIL.Image")

    def screenshot(index):
        return mcp_tool_result({"content": [
            {"type": "text", "text": f"Screen {index}"},
            {"type": "image", "data": base64.b64encode(_png(side, index)).decode(), "mimeType": "image/png"},
        ]})

    tool = Tool("screenshot", "test", screenshot, {"index": {"type": "integer"}})
    calls = [(f"shot-{i}", "screenshot", json.dumps({"index": i})) for i in range(count)]
    cfg = config(tmp_path, settings={"VISION": True},
                 max_tool_result_bytes=settings.default_value("TOOL_RESULT_MAX"),
                 max_tool_results_per_turn_bytes=settings.default_value("PARALLEL_RESULTS_MAX"),
                 max_tool_media_bytes=settings.default_value("TOOL_MEDIA_MAX"))
    turn = run(tmp_path, monkeypatch, registry(tool), [calls], cfg=cfg)

    images = [part for message in turn.received[1] for part in message.parts
              if isinstance(part, ai.types.messages.FilePart)]
    assert len(images) == count
    for i, part in enumerate(images):
        assert f"Screen {i}" in turn.received_results()[0][f"shot-{i}"]
        with image_module.open(io.BytesIO(part.data)) as image:
            assert image.size == (side, side)
            assert image.getextrema() == (i, i)


def test_dispatch_caps_media_by_the_context_running_the_call(tmp_path, monkeypatch):
    def snap(context=None):
        return ToolResult([{"type": "image", "data": "x" * 5000, "mimeType": "image/png"}])

    turn = run(tmp_path, monkeypatch, registry(Tool("snap", "test", snap, {})), [[("s", "snap", "{}")]],
               cfg=config(tmp_path, max_tool_media_bytes=1000, max_tool_result_bytes=100000))

    (record,) = [message for message in turn.messages if message.get("role") == "tool"]
    assert "TOOL_MEDIA_MAX" in record["content"]
    assert media.MEDIA_KEY not in record
    sent = [part for message in turn.received[1] for part in message.parts]
    assert not any(isinstance(part, ai.types.messages.FilePart) for part in sent)


def test_an_embedded_resource_image_reaches_the_provider_under_the_stock_caps():
    resource = {"uri": "screen://1", "mimeType": "image/png", "blob": base64.b64encode(_png(400)).decode()}
    result = ToolResult([{"type": "text", "text": "page captured"}, {"type": "resource", "resource": resource}])
    result = result_caps.cap_result(result, settings.default_value("TOOL_RESULT_MAX"))
    result = result_caps.cap_batch_results([result], settings.default_value("PARALLEL_RESULTS_MAX"))[0]
    messages = tool_result_messages.build_tool_result_messages("call-1", "screenshot", result)
    parts = [part for message in messages for part in message.parts]
    assert any(isinstance(part, ai.types.messages.FilePart) for part in parts)


def test_the_media_notice_survives_text_clipping(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime.T.STOCK_CONTEXT, "max_tool_media_bytes", 1000)
    result = ToolResult([{"type": "text", "text": "x" * 4000},
                         {"type": "image", "data": "y" * 5000, "mimeType": "image/png"}])
    capped = result_caps.cap_result(result, 1000)
    assert "TOOL_MEDIA_MAX" in capped.dehydrated()
    [saved] = tmp_path.rglob("result-*.txt")
    assert str(saved) in capped.dehydrated()


def _sent(result) -> tuple[list[str], bool]:
    """The texts a result becomes on the wire and in the session, and whether
    any media part reaches the provider. The first is every text the provider
    gets for it, joined: what one request carries."""
    messages = tool_result_messages.build_tool_result_messages("c1", "t", result)
    texts: list[str] = []
    media = False
    for message in messages:
        for part in message.parts:
            if isinstance(part, ai.types.messages.FilePart) and str(part.media_type).startswith("text/"):
                # The SDK sends a text file part as text.
                texts.append(bytes(part.data).decode("utf-8", "replace"))
            elif isinstance(part, ai.types.messages.FilePart):
                media = True
            elif hasattr(part, "result"):
                texts.append(str(part.result))
            elif hasattr(part, "text"):
                texts.append(part.text)
    texts = ["\n".join(texts)]
    if isinstance(result, ToolResult):
        texts.append(result.dehydrated())
    return texts, media


@pytest.mark.parametrize("name", [b"\xff\xfe-shot.png", "ünï-çødé.png".encode()], ids=["invalid-utf8", "non-ascii"])
@pytest.mark.parametrize("cap", [20, 100000])
def test_an_image_with_an_awkward_file_name_reaches_the_model_and_the_session(tmp_path, name, cap):

    from js.toolkit import fs
    from js.toolkit.core import ToolContext

    raw = os.path.join(os.fsencode(tmp_path), name)
    with open(raw, "wb") as handle:
        handle.write(b"\x89PNG\r\n\x1a\n" + b"x" * 50)
    context = ToolContext(cwd=tmp_path)
    context.vision_enabled = True
    marker = fs.read(os.fsdecode(raw), context=context)

    capped = result_caps.cap_result(marker, cap)
    texts, _media = _sent(capped)
    record = tool_result_messages.tool_result_record("c1", "read", capped)

    for text in [*texts, json.dumps(record, ensure_ascii=False)]:
        text.encode("utf-8")
