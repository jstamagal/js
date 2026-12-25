from __future__ import annotations

import asyncio
import base64
import json
import re
import shutil

import ai
import pytest
from tool_loading import after_loading
from turn_driver import config, one_turn, reply, run as run_turn

from js import (
    capped_process,
    history_record,
    model_client,
    result_caps,
    setcmd,
    settings,
    tool_args,
    tool_calls,
    tool_errors,
    tool_result_messages,
    toolkit as runtime_tools,
)
from js.toolkit import (
    Tool,
    ToolContext,
    file_search,
    fs,
    outcome,
    shell,
    subagents,
)
from js.toolkit.core import ToolResult
from js.toolkit.registry import ToolRegistry, build_default_registry


def test_remove_symlink_does_not_follow_target(tmp_path):
    context = ToolContext(cwd=tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    kept = outside / "keep.txt"
    kept.write_text("keep\n", encoding="utf-8")
    link = tmp_path / "link"
    link.symlink_to(outside, target_is_directory=True)

    remove_result = fs.remove("link", context=context)

    assert not remove_result.startswith("ERROR") and str(link) in remove_result
    assert kept.read_text(encoding="utf-8") == "keep\n"
    assert not link.is_symlink()

def test_fs_search_negative_offset_and_context_are_ignored(tmp_path):
    (tmp_path / "one.txt").write_text("needle\n", encoding="utf-8")
    (tmp_path / "two.txt").write_text("needle\n", encoding="utf-8")
    context = ToolContext(cwd=tmp_path)

    actual = file_search.fs_search("needle", path=".", offset=-1, context_lines=-1, context=context)

    assert str(tmp_path / "one.txt") in actual
    assert str(tmp_path / "two.txt") in actual


def test_fs_search_boolean_head_limit_is_ignored(tmp_path):
    (tmp_path / "one.txt").write_text("needle\n", encoding="utf-8")
    (tmp_path / "two.txt").write_text("needle\n", encoding="utf-8")
    context = ToolContext(cwd=tmp_path)

    actual = file_search.fs_search("needle", path=".", head_limit=True, context=context)

    assert str(tmp_path / "one.txt") in actual
    assert str(tmp_path / "two.txt") in actual

def test_fs_search_repeated_query_is_deduplicated(tmp_path, monkeypatch):
    (tmp_path / "one.txt").write_text("needle\n", encoding="utf-8")
    context = ToolContext(cwd=tmp_path)

    first = file_search.fs_search("needle", path="one.txt", output_mode="files_with_matches", context=context)
    # A search that ran again would find no ripgrep.
    monkeypatch.setattr(file_search, "resolve_binary", lambda _name: None)
    second = file_search.fs_search("needle", path="one.txt", output_mode="files_with_matches", context=context)

    assert str(tmp_path / "one.txt") in first
    assert first in second


def test_tool_resolution_is_canonical_and_case_insensitive():
    registry = build_default_registry()

    assert registry.resolve("read").name == "read"
    assert registry.resolve("Read").name == "read"
    assert registry.resolve("write").name == "write"
    assert registry.resolve("Write").name == "write"
    assert registry.resolve("task").name == "task"
    assert registry.resolve("Task").name == "task"


def test_runtime_repairs_common_jsonish_argument_shapes():
    assert tool_args.repair_jsonish('{"path":"a",}') == {"path": "a"}
    assert tool_args.repair_jsonish('"{\\"path\\":\\"a\\"}"') == {"path": "a"}
    assert tool_args.repair_jsonish('{"path":"a"') == {"path": "a"}
    assert tool_args.repair_jsonish("") == {}

    with pytest.raises(ValueError):
        tool_args.repair_jsonish('["not", "an", "object"]')


def test_canonical_tool_args_preserves_valid_and_repairs_blankable():
    # Valid JSON is returned byte-for-byte (model's exact bytes preserved).
    valid = '{"path": "/tmp/out.md", "content": "hi"}'
    assert tool_args.canonical_tool_args(valid) == valid

    # Trailing comma / unclosed brace: js repairs for execution, but the raw
    # string would be blanked to "{}" by the SDK's integrity pass on resend.
    # _canonical_tool_args must substitute the repaired, json-decodable form.
    for bad in ('{"path": "/tmp/out.md", "content": "hi",}',
                '{"path": "/tmp/out.md", "content": "hi"'):
        fixed = tool_args.canonical_tool_args(bad)
        import json as _json
        assert _json.loads(fixed) == {"path": "/tmp/out.md", "content": "hi"}


def test_canonical_tool_args_unwraps_double_encoded_object():
    # O2: a double-encoded payload — valid JSON, but a STRING wrapping the real
    # object — is what local OpenAI-shaped servers (vLLM/llama.cpp/qwen) tend to
    # emit. Execution unwraps it via _repair_jsonish; history must match, or the
    # model is shown its own prior call as a quoted blob and imitates it. The bug
    # was returning the raw string untouched because it happens to be valid JSON.
    import json as _json
    double = '"{\\"path\\": \\"/tmp/out.md\\", \\"content\\": \\"hi\\"}"'
    fixed = tool_args.canonical_tool_args(double)
    assert _json.loads(fixed) == {"path": "/tmp/out.md", "content": "hi"}
    assert isinstance(_json.loads(fixed), dict)


def test_canonical_tool_args_survives_sdk_integrity_pass():
    """The end-to-end guarantee: a malformed-but-repairable tool call, once
    canonicalized and round-tripped through the SDK's integrity pass, retains
    non-empty json-decodable args instead of being blanked to "{}"."""
    from ai.providers import history_utils

    bad = '{"path": "/tmp/out.md", "content": "hi",}'  # trailing comma
    fixed = tool_args.canonical_tool_args(bad)

    asst = ai.assistant_message(
        ai.types.messages.ToolCallPart(
            tool_call_id="c1", tool_name="write", tool_args=fixed
        )
    )
    tool_res = ai.tool_message(
        ai.types.messages.ToolResultPart(
            tool_call_id="c1", tool_name="write", result="ok"
        )
    )
    prepared = history_utils.repair([ai.user_message("hi"), asst, tool_res])

    seen = [
        part.tool_args
        for msg in prepared
        for part in msg.parts
        if isinstance(part, ai.types.messages.ToolCallPart)
    ]
    assert seen, "expected a tool call in the prepared history"
    import json as _json
    for args in seen:
        assert args != "{}", "args were blanked by the integrity pass"
        assert _json.loads(args) == {"path": "/tmp/out.md", "content": "hi"}


def test_an_error_streak_steers_at_its_limit_and_resets_after_success():
    tracker = tool_errors.ToolErrorTracker(limit=2)

    assert tracker.record("read", "ERROR: bad path") == "ERROR: bad path"
    assert tracker.steer_due() == []
    assert tracker.record("read", "ERROR: bad path") == "ERROR: bad path"
    assert tracker.steer_due() == [("read", 2)]

    assert tracker.record("read", "ok") == "ok"
    tracker.record("read", "ERROR: bad path")
    tracker.record("read", "ERROR: bad path")
    assert tracker.steer_due() == [("read", 2)]


def test_dispatch_uses_canonical_name_and_repairs_args(tmp_path, monkeypatch):
    context = ToolContext(cwd=tmp_path)

    turn = run_turn(tmp_path, monkeypatch, build_default_registry().select(["read:eager", "write:eager"]), [
        [("write", "write", '{"path":"created.txt","content":"ok",}')],
        [("missing", "missing_tool", "{}")],
        [("read", "read", '{"path":"does-not-exist.txt"}')],
    ], cfg=config(tmp_path, settings={"TOOL_ERRORS_MAX": 2}), context=context)

    results = turn.results()
    assert json.loads(turn.calls()[0][2]) == {"path": "created.txt", "content": "ok"}
    assert not results["write"].startswith("ERROR")
    assert (tmp_path / "created.txt").read_text(encoding="utf-8") == "ok"
    assert [event["tool"] for event in turn.events("tool_ok") if event["call_id"] == "write"] == ["write"]

    error = results["missing"]
    assert error.startswith("ERROR") and "missing_tool" in error
    assert "tool_discovery" not in error
    assert results["read"].startswith("ERROR")


_TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/p9sAAAAASUVORK5CYII="
)


def _simple_pdf_bytes(text: str) -> bytes:
    stream = f"BT /F1 24 Tf 72 72 Td ({text}) Tj ET".encode("ascii")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 144] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length " + str(len(stream)).encode("ascii") + b" >>\nstream\n" + stream + b"\nendstream",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for idx, obj in enumerate(objects, 1):
        offsets.append(len(out))
        out.extend(f"{idx} 0 obj\n".encode("ascii"))
        out.extend(obj)
        out.extend(b"\nendobj\n")
    xref = len(out)
    out.extend(f"xref\n0 {len(objects)+1}\n".encode("ascii"))
    out.extend(b"0000000000 65535 f \n")
    for offset in offsets[1:]:
        out.extend(f"{offset:010d} 00000 n \n".encode("ascii"))
    out.extend(f"trailer\n<< /Size {len(objects)+1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode("ascii"))
    return bytes(out)


def test_read_image_returns_marker_without_inline_base64(tmp_path):
    image = tmp_path / "pixel.png"
    image.write_bytes(_TINY_PNG)
    context = ToolContext(cwd=tmp_path, vision_enabled=True)

    result = fs.read("pixel.png", context=context)

    assert result.startswith("IMAGE_RESULT\t")
    _, path, mime, stub = result.split("\t", 3)
    assert path == str(image)
    assert mime == "image/png"
    assert "pixel.png" in stub
    assert base64.b64encode(_TINY_PNG).decode("ascii") not in result


def test_read_image_oversize_and_vision_off_fallback(tmp_path):
    from PIL import Image

    image = tmp_path / "pixel.png"
    image.write_bytes(_TINY_PNG)

    # An image over 2000 px is not refused, whatever FILE_BYTES_MAX says: the
    # marker names a copy that fits 2000 x 2000, and the text says so.
    tall = tmp_path / "tall.png"
    Image.new("RGB", (600, 5000), (10, 120, 40)).save(tall)
    original = tall.read_bytes()
    small_cap = ToolContext(cwd=tmp_path, max_file_bytes=4, vision_enabled=True)
    _prefix, sent_path, mime, stub = fs.read("tall.png", context=small_cap).split("\t", 3)
    with Image.open(sent_path) as sent:
        assert sent.size == (240, 2000)
    assert mime == "image/png"
    assert {"600", "5000", "240", "2000"} <= set(re.findall(r"\d+", stub))
    assert tall.read_bytes() == original

    # Vision off (the default): a plain text descriptor, never an image marker.
    vision_off = ToolContext(cwd=tmp_path)
    result = fs.read("pixel.png", context=vision_off)
    assert "pixel.png" in result and "image/png" in result
    assert not result.startswith("IMAGE_RESULT")


def test_build_tool_result_messages_expands_image_marker_with_user_file_part(tmp_path):
    image = tmp_path / "pixel.png"
    image.write_bytes(_TINY_PNG)
    marker = f"IMAGE_RESULT\t{image}\timage/png\tvisual stub"
    messages = tool_result_messages.build_tool_result_messages("call_1", "read", marker)

    assert [msg.role for msg in messages] == ["tool", "user"]
    trp = messages[0].parts[0]
    assert isinstance(trp, ai.types.messages.ToolResultPart)
    assert trp.tool_call_id == "call_1"
    assert trp.tool_name == "read"
    assert not trp.is_error
    assert trp.result == "visual stub"
    assert isinstance(messages[1].parts[0], ai.types.messages.TextPart)
    # The stub goes once, in the tool message; the media message has the label.
    assert messages[1].parts[0].text == history_record.media_label("call_1", "visual stub")
    assert isinstance(messages[1].parts[1], ai.types.messages.FilePart)
    assert messages[1].parts[1].data == _TINY_PNG
    assert messages[1].parts[1].media_type == "image/png"


@pytest.mark.skipif(shutil.which("pdftotext") is None, reason="pdftotext is not installed")
def test_read_pdf_uses_pdftotext(tmp_path):
    pdf = tmp_path / "sample.pdf"
    pdf.write_bytes(_simple_pdf_bytes("Hello PDF Text"))
    context = ToolContext(cwd=tmp_path)

    assert "Hello PDF Text" in str(fs.read("sample.pdf", context=context))


def test_a_long_pdf_is_read_on_by_the_lines_of_its_text(tmp_path, monkeypatch):
    (tmp_path / "sample.pdf").write_bytes(_simple_pdf_bytes("Hello PDF Text"))
    text = "".join(f"line {n}\n" for n in range(1, 5001))
    monkeypatch.setattr(fs, "run_capped", lambda argv, _context, **kwargs: shell.CappedProcessResult(0, text.encode(), b""))
    context = ToolContext(cwd=tmp_path)

    first = str(fs.read("sample.pdf", context=context))
    offset = int(re.search(r"offset=(\d+)", first)[1])

    assert f"line {offset - 1}\n" in first and f"line {offset}\n" not in first
    assert str(fs.read("sample.pdf", offset, context=context)).startswith(f"line {offset}\n")


def test_shell_sanitizes_bool_command_and_invalid_timeouts(tmp_path, monkeypatch):
    """A bool command is empty and refused; an invalid wait falls back to the
    configured window."""
    waits: list[float | None] = []

    class FakeProcess:
        pid = 1
        def running(self): return False
        def elapsed(self): return 0.0
        def send_kill(self): pass
        def stop_waiting(self): pass
        def snapshot(self): return b"", b""
        def stream(self, name): return capped_process._StreamCapture(0)
        def wait(self, timeout):
            waits.append(timeout)
            return shell.CappedProcessResult(returncode=0, stdout=b"", stderr=b"")

    monkeypatch.setattr(shell, "start_capped", lambda argv, _context, **kw: FakeProcess())
    context = ToolContext(cwd=tmp_path, shell_wait_seconds=42, shell_program="/bin/sh")

    assert shell.shell(True, timeout=True, context=context).startswith("ERROR")
    shell.shell("echo ok", timeout=-1, context=context)
    shell.shell("echo ok", timeout="bad", context=context)

    assert waits == [42, 42]

def test_shell_runs_shell_program_with_dash_c(tmp_path, monkeypatch):
    fake_shell = tmp_path / "fake-shell"
    fake_shell.write_text(
        "#!/bin/sh\n"
        "printf 'argv0=%s\\n' \"$0\"\n"
        "printf 'arg1=%s\\n' \"$1\"\n"
        "printf 'arg2=%s\\n' \"$2\"\n",
        encoding="utf-8",
    )
    fake_shell.chmod(0o700)
    context = ToolContext(cwd=tmp_path, shell_program=str(fake_shell))

    actual = shell.shell("printf should-not-need-real-shell", context=context)

    assert outcome.shell_exit(actual) == (0, f"argv0={fake_shell}\n"
                                              "arg1=-c\n"
                                              "arg2=printf should-not-need-real-shell\n")


def test_tool_result_record_keeps_image_as_media_ref(tmp_path):
    from js import media

    image = tmp_path / "pixel.png"
    image.write_bytes(_TINY_PNG)
    marker = f"IMAGE_RESULT\t{image}\timage/png\tVISUAL_FILE stub"
    b64 = base64.b64encode(_TINY_PNG).decode("ascii")

    record = tool_result_messages.tool_result_record("c1", "read", marker)

    assert record["content"] == "VISUAL_FILE stub"
    [part] = record["media"]
    assert media.load(part) == _TINY_PNG
    assert b64 not in json.dumps(record)
    # The image outlives its file: replay reads the store, not the path.
    image.unlink()
    wire = history_record.history_to_ai_messages("", [record], vision=True)
    assert [m.role for m in wire] == ["tool", "user"]
    assert wire[1].parts[-1].data == _TINY_PNG
    assert tool_result_messages.tool_result_record("c1", "read", "plain done") == {
        "role": "tool", "tool_call_id": "c1", "name": "read", "content": "plain done"}


def test_alias_profile_rewrites_outgoing_spec_names_and_descriptions():
    registry = build_default_registry().select(["read:lazy", "write:lazy", "task:lazy", "shell:lazy", "fs_search:lazy"])
    specs = registry.openai_specs()
    names = [spec["function"]["name"] for spec in specs]
    specs[names.index("write")]["function"]["description"] = "Call `read` first."
    alias_map = {"read": "Read", "write": "Write", "task": "Task"}

    aliased = tool_calls.aliased_tool_specs(specs, alias_map)
    actual_names = [spec["function"]["name"] for spec in aliased]

    assert set(names) == {"read", "write", "fs_search", "shell", "task"}
    assert actual_names == [alias_map.get(name, name) for name in names]
    # Originals are untouched (deep-copied).
    assert [spec["function"]["name"] for spec in specs] == names
    # Backtick-wrapped cross-references inside descriptions follow the rename.
    write_desc = next(s["function"]["description"] for s in aliased if s["function"]["name"] == "Write")
    assert write_desc == "Call `Read` first."
    # Empty alias map is a no-op returning the same object.
    assert tool_calls.aliased_tool_specs(specs, {}) is specs


def test_alias_profile_skips_existing_tool_name_collisions_from_config():
    live_settings = settings.seed_defaults()
    result = setcmd.set_command(
        live_settings,
        'TOOL_ALIASES [{"match":["openai"],"aliases":{"read":"Write"}}]',
    )
    registry = build_default_registry().select(["read:lazy", "write:lazy"])

    assert result.error is None
    alias_map = tool_calls.resolve_alias_profile(live_settings, "openai-test", None)
    specs = tool_calls.aliased_tool_specs(registry.openai_specs(), alias_map)
    aliased_registry = registry.with_public_aliases(alias_map)

    assert sorted(spec["function"]["name"] for spec in specs) == ["read", "write"]
    assert aliased_registry.resolve("WRITE").name == "write"


def test_resolve_alias_profile_matches_model_or_provider_substring():
    settings = {"TOOL_ALIASES": [
        {"match": ["claude"], "aliases": {"read": "Read", "write": "Write", "task": "Task"}},
    ]}
    assert tool_calls.resolve_alias_profile(settings, "openai/proxy-claude-sonnet-4", None) == {
        "read": "Read", "write": "Write", "task": "Task"}
    # Non-matching model id falls through to the default (empty) map.
    assert tool_calls.resolve_alias_profile(settings, "openai/proxy-gpt-5", None) == {}
    # The provider id is also matched against the substrings.
    prov = {"TOOL_ALIASES": [{"match": ["anthropic"], "aliases": {"read": "Read"}}]}
    assert tool_calls.resolve_alias_profile(prov, "some-model", "anthropic") == {"read": "Read"}
    # No profiles configured → empty map → default tool names.
    assert tool_calls.resolve_alias_profile({}, "openai/proxy-claude-sonnet-4", None) == {}


def test_registry_aliased_resolves_noncase_variant_alias_to_canonical():
    base = build_default_registry().select(["read:lazy", "write:lazy"])
    aliased = base.with_public_aliases({"read": "view_file"})
    # A non-case-variant alias dispatches back to the canonical handler.
    assert aliased.resolve("view_file").name == "read"
    # Case-insensitive resolution still works.
    assert aliased.resolve("Read").name == "read"
    # Empty/None profile returns the same registry object.
    assert base.with_public_aliases({}) is base
    assert base.with_public_aliases(None) is base


def test_task_tool_calls_from_one_assistant_batch_run_in_parallel_and_restore_order(tmp_path, monkeypatch):
    import time

    events: list[str] = []
    spans: dict[str, tuple[float, float]] = {}

    async def sleeper(tool, args: dict, context: ToolContext) -> str:
        label = args["label"]
        started = time.perf_counter()
        await asyncio.sleep(0.15 if label == "slow" else 0.01)
        events.append(label)
        spans[label] = (started, time.perf_counter())
        return label.upper()

    monkeypatch.setattr(subagents, "dispatch_fan_out_async", sleeper)
    registry = ToolRegistry(
        tools=(Tool("task", "test task", subagents.task, {"label": {"type": "string"}}, required=("label",)),),
        aliases={"task": "task"},
    )

    turn = run_turn(tmp_path, monkeypatch, registry, [
        [("slow", "task", '{"label":"slow"}'), ("fast", "Task", '{"label":"fast"}')],
    ])

    assert [(message["tool_call_id"], message["content"]) for message in turn.messages
            if message.get("role") == "tool"] == [("slow", "SLOW"), ("fast", "FAST")]
    assert events == ["fast", "slow"]
    # The fast call ran inside the slow one, and the batch took about as long
    # as the slow call alone. Timed from the calls themselves: the turn around
    # them first pays the process's one-time catalog and registry loads.
    assert spans["slow"][0] < spans["fast"][1] < spans["slow"][1]
    assert max(end for _, end in spans.values()) - min(start for start, _ in spans.values()) < 0.25


def test_vision_enabled_for_model_detects_families(monkeypatch):
    from js import config

    monkeypatch.delenv("JS_VISION", raising=False)
    assert config.vision_enabled_for_model("ollama_chat/gemma4:e4b") is True
    assert config.vision_enabled_for_model("openai/qwen3-vl:235b-instruct") is True
    assert config.vision_enabled_for_model("openai/claude-opus-5-5") is True
    assert config.vision_enabled_for_model("anthropic/claude-sonnet-5-5") is True
    # Ids no catalog lists yet fall to the family names.
    for future in ("cpa/claude-opus-6-high", "cpa/claude-7", "openai/gpt-7-xhigh", "xai/grok-5.0", "meta/muse-wonder-3"):
        assert config.vision_enabled_for_model(future) is True, future
    assert config.vision_enabled_for_model("openai/auto/glm-5.1") is False
    assert config.vision_enabled_for_model("gemma4-coder-q8-256k:latest") is False
    monkeypatch.setenv("JS_VISION", "1")
    assert config.vision_enabled_for_model("openai/auto/glm-5.1") is True
    monkeypatch.setenv("JS_VISION", "0")
    assert config.vision_enabled_for_model("ollama_chat/gemma4:e4b") is False


def test_run_turn_sends_image_once_and_persists_dehydrated_stub(tmp_path, monkeypatch):
    import json

    monkeypatch.delenv("JS_VISION", raising=False)
    monkeypatch.delenv("JS_IMAGE_RESULT_SHAPE", raising=False)
    image = tmp_path / "pixel.png"
    image.write_bytes(_TINY_PNG)
    b64 = base64.b64encode(_TINY_PNG).decode("ascii")

    context = ToolContext(cwd=tmp_path)
    monkeypatch.setattr(runtime_tools, "STOCK_CONTEXT", context)

    call_messages: list[list[ai.messages.Message]] = []

    def stream_model_stub(**kw):
        msgs = kw["messages"]
        call_messages.append(list(msgs))
        if len(call_messages) == 1:
            return reply(("c1", "read", '{"path":"pixel.png"}'))
        return reply(text="I can see the image.")

    monkeypatch.setattr(model_client, "stream_model_async", after_loading(stream_model_stub, "read"))

    cfg = config(tmp_path, model="vision-test-gemma4", max_output_tokens=64, max_tool_result_bytes=256 * 1024)

    class _Tel:
        def event(self, *args, **kwargs):
            pass

    messages: list[dict] = [{"role": "user", "content": "what's in pixel.png?"}]
    one_turn(cfg, "system", messages, _Tel())

    # After discovery, image bytes appear only in the follow-up to the read.
    assert len(call_messages) == 2
    # Before the read: discovery history contains no image files.
    assert not any(msg.files for msg in call_messages[0])
    # Second call: has a direct user FilePart after the dehydrated tool-result stub.
    assert any(
        msg.role == "user" and msg.files
        for msg in call_messages[1]
    )
    # Persisted history carries the dehydrated stub, never the base64 — no re-bill on replay.
    persisted = json.dumps(messages, default=str)
    assert b64 not in persisted
    assert any(m.get("role") == "tool" and "pixel.png" in str(m.get("content", "")) for m in messages)
    # Vision auto-enabled for the gemma model via the name heuristic.
    assert context.vision_enabled is True


def test_parallel_image_reads_keep_tool_results_contiguous(tmp_path, monkeypatch):
    monkeypatch.delenv("JS_VISION", raising=False)
    monkeypatch.delenv("JS_IMAGE_RESULT_SHAPE", raising=False)
    for name in ("one.png", "two.png"):
        (tmp_path / name).write_bytes(_TINY_PNG)

    context = ToolContext(cwd=tmp_path)
    monkeypatch.setattr(runtime_tools, "STOCK_CONTEXT", context)

    call_messages: list[list[ai.messages.Message]] = []

    def stream_model_stub(**kw):
        call_messages.append(list(kw["messages"]))
        if len(call_messages) == 1:
            images = [("c1", "one.png"), ("c2", "two.png")]
            return reply(*((cid, "read", json.dumps({"path": name})) for cid, name in images))
        return reply(text="two images.")

    monkeypatch.setattr(model_client, "stream_model_async", after_loading(stream_model_stub, "read"))

    cfg = config(tmp_path, model="vision-test-gemma4", max_output_tokens=64, max_tool_result_bytes=256 * 1024)

    class _Tel:
        def event(self, *args, **kwargs):
            pass

    messages: list[dict] = [{"role": "user", "content": "what is in these images?"}]
    # after_loading runs the SDK's history check before the follow-up request:
    # a user FilePart between two tool results orphans the later ones.
    one_turn(cfg, "system", messages, _Tel())

    assert len(call_messages) == 2
    followup = call_messages[1]
    assistant_idx = max(i for i, m in enumerate(followup) if m.role == "assistant")
    assert [m.role for m in followup[assistant_idx + 1:]] == ["tool", "tool", "user", "user"]


def test_shell_returns_output_when_grandchild_holds_pipe(tmp_path, monkeypatch):
    # A backgrounded grandchild inherits the pipe and never closes it; the
    # child's own output must still come back instead of being lost to a
    # reader parked waiting for EOF.
    monkeypatch.setattr(capped_process, "READER_GRACE_S", 0.1)
    context = ToolContext(cwd=tmp_path)
    out = shell.shell("sleep 30 & printf done", context=context, timeout=20)
    assert outcome.shell_exit(out) == (0, "done\n")


_RESOURCE = {"type": "resource", "resource": {"uri": "file:///x", "text": "x" * 16}}
_RESOURCE_HEADER = ToolResult([{"type": "resource", "resource": {"uri": "file:///x", "text": ""}}]).dehydrated()


@pytest.mark.parametrize(
    ("block", "payload"),
    [
        ({"type": "text", "text": "x" * 16}, "x" * 16),
        ({"type": "structured", "value": {"data": "x" * 5}}, '{"data":"xxxxx"}'),
        # A resource costs its whole final text, the header line included.
        (_RESOURCE, _RESOURCE_HEADER + "x" * 16),
    ],
)
def test_tool_result_cap_preserves_boundary_and_spills_oversized_content(block, payload, tmp_path, monkeypatch):
    cap = len(payload)
    result = ToolResult([block])
    context = ToolContext(cwd=tmp_path)

    assert result_caps.cap_result(result, cap, context=context) is result
    capped = result_caps.cap_result(result, cap - 1, context=context)

    assert isinstance(capped, ToolResult)
    assert [item["type"] for item in capped.blocks] == ["text"]
    [spilled] = tmp_path.rglob("result-*.txt")
    assert str(spilled) in capped.dehydrated() and "TOOL_RESULT_MAX" in capped.dehydrated()
    assert spilled.read_text(encoding="utf-8") == payload
    # A spill that cannot be written leaves the cut, inside the cap.
    monkeypatch.setattr(result_caps, "spill_oversized_result", lambda text, *args, **kwargs: text)
    cut = result_caps.cap_result(result, cap - 1, context=context)
    assert [item["type"] for item in cut.blocks] == ["text"]
    # The cut is marked, not a bare start of the text.
    assert not payload.startswith(cut.dehydrated())
    assert len(cut.dehydrated().encode("utf-8")) <= cap - 1


@pytest.mark.parametrize(
    ("block", "payload"),
    [
        ({"type": "text", "text": "x" * 16}, "x" * 16),
        ({"type": "structured", "value": {"data": "x" * 5}}, '{"data":"xxxxx"}'),
        # A resource costs its whole final text, the header line included.
        (_RESOURCE, _RESOURCE_HEADER + "x" * 16),
    ],
)
def test_batch_cap_preserves_tool_result_at_boundary_and_spills_when_over(block, payload, tmp_path, monkeypatch):
    result = ToolResult([block])
    size = len(payload)
    context = ToolContext(cwd=tmp_path)

    assert result_caps.cap_batch_results([result], size, context=context) == [result]
    capped = result_caps.cap_batch_results([result], size - 1, context=context)

    assert isinstance(capped[0], ToolResult)
    assert capped[0].blocks[0]["type"] == "text"
    [spilled] = tmp_path.rglob("result-*.txt")
    assert str(spilled) in capped[0].dehydrated()
    assert spilled.read_text(encoding="utf-8") == payload
    monkeypatch.setattr(result_caps, "spill_oversized_result", lambda text, *args, **kwargs: text)
    cut = result_caps.cap_batch_results([result], size - 1, context=context)
    # The cut is marked, not a bare start of the text.
    assert not payload.startswith(cut[0].dehydrated())
    assert len(cut[0].dehydrated().encode("utf-8")) <= size - 1


def test_batch_result_cap_clips_the_fat_result_and_spares_the_small_ones(tmp_path):
    # One runaway result in a turn of seven must not cost the other six their
    # content — the aggregate cap takes bytes off the biggest first, and what
    # it takes goes to a file the preview names.
    results = ["x" * 400_000] + ["small"] * 6
    capped = result_caps.cap_batch_results(results, 200_000, context=ToolContext(cwd=tmp_path))

    assert capped[1:] == ["small"] * 6
    assert "x" * 1000 in capped[0]
    assert "PARALLEL_RESULTS_MAX" in capped[0]
    [spilled] = tmp_path.rglob("result-*.txt")
    assert str(spilled) in capped[0]
    assert spilled.read_text() == results[0]
    assert sum(len(r) for r in capped) <= 200_000


def test_batch_result_cap_is_a_noop_under_budget_and_when_disabled():
    results = ["small", "also small"]
    assert result_caps.cap_batch_results(results, 200_000) == results
    assert result_caps.cap_batch_results(["x" * 500_000], 0) == ["x" * 500_000]


def test_tool_error_tracker_uses_registered_limit():
    tracker = tool_errors.ToolErrorTracker.from_settings({"TOOL_ERRORS_MAX": 1})
    tracker.record("read", "ERROR: missing")
    assert tracker.steer_due() == [("read", 1)]
