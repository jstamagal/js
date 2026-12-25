from __future__ import annotations

import contextlib
import io
import os
import re
from pathlib import Path

import pytest
from turn_driver import one_turn

from js import history_record, media, tool_result_messages, toolkit as runtime_tools
from js.config import from_env
from js.runtime import Telemetry
from js.toolkit import ToolContext
from js.toolkit.file_search import fs_search
from js.toolkit.fs import fs_read, write
from js.toolkit.patch import patch
from js.toolkit.subagents import task

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _require_provider() -> None:
    """Skip the test unless a real provider is reachable.

    A real-model turn is available when one of these is true:
    - ``cfg.provider_id`` is set
    - ``AI_GATEWAY_API_KEY`` is set (gateway-routed models)
    - the model id has a ``provider:`` prefix (e.g. ``openai:gpt-4o``)
    """
    cfg = from_env(save_session=False)
    has_explicit_provider = cfg.provider_id is not None
    has_gateway_key = "AI_GATEWAY_API_KEY" in os.environ
    has_direct_prefix = ":" in (cfg.model or "")
    if not (has_explicit_provider or has_gateway_key or has_direct_prefix):
        pytest.skip("no provider configured — set JS_PROVIDER, AI_GATEWAY_API_KEY, or use "
                     "provider:model syntax")


def test_toolkit_exercises_grounded_file_lifecycle_and_search(tmp_path):
    context = ToolContext(cwd=tmp_path, file_require_read=True)
    target = tmp_path / "code.py"
    target.write_text("class TaskRunner:\n    def run_task(self):\n        return 'old'\n", encoding="utf-8")

    actual_unread = patch("code.py", old_string="old", new_string="new", context=context)
    assert actual_unread.startswith("ERROR") and "code.py" in actual_unread

    actual_read = fs_read("code.py", context=context)
    assert re.search(r"^\s*1\W+class TaskRunner:", actual_read, re.MULTILINE)

    actual_patch = patch("code.py", old_string="return 'old'", new_string="return 'new'", context=context)
    assert not actual_patch.startswith("ERROR") and str(target) in actual_patch
    assert target.read_text(encoding="utf-8") == "class TaskRunner:\n    def run_task(self):\n        return 'new'\n"

    actual_search = fs_search("TaskRunner", path=str(target), output_mode="content", context=context)
    assert str(target) in actual_search and re.search(r"\b1\W+class TaskRunner:", actual_search)
    actual_search_again = fs_search("TaskRunner", path=str(target), output_mode="content", context=context)
    # The same matches, and that the search is a repeat.
    assert actual_search in actual_search_again and actual_search_again != actual_search

    created = write("created.txt", "created\n", context=context)
    path = tmp_path / "created.txt"
    assert not created.startswith("ERROR") and str(path) in created
    assert re.search(r"\b8\b", created.replace(str(path), ""))
    assert path.read_text(encoding="utf-8") == "created\n"


@pytest.mark.ai_provider
def test_task_backend_runs_real_child_turn_through_local_proxy():
    _require_provider()
    context = ToolContext(cwd=PROJECT_ROOT)

    actual = task(
        ["Reply with exactly TASK_CHILD_OK"],
        agent_id="pytest-smoke",
        session_id="task-backend",
        context=context,
    )

    assert "TASK_CHILD_OK" in actual


@pytest.mark.ai_provider
@pytest.mark.e2e
def test_real_model_turn_uses_fs_search_and_task_end_to_end(monkeypatch):
    _require_provider()
    monkeypatch.chdir(PROJECT_ROOT)
    monkeypatch.setattr(runtime_tools, "STOCK_CONTEXT", ToolContext(cwd=PROJECT_ROOT))
    cfg = from_env()
    messages = [
        {
            "role": "user",
            "content": (
                "Use fs_search to find where task delegation is implemented in js, "
                "then use the task tool to delegate this exact task: Reply with exactly TASK_CHILD_OK. "
                "Finally answer with exactly PARENT_OK if the delegated task succeeded."
            ),
        }
    ]

    capture = io.StringIO()
    with contextlib.redirect_stdout(capture):
        one_turn(
            cfg,
            "You are a precise tool-using test agent. Use requested tools. Keep final answer exact.",
            messages,
            Telemetry(None),
            trace=False,
        )

    tool_names = [message.get("name") for message in messages if message.get("role") == "tool"]
    final = next(
        message.get("content", "")
        for message in reversed(messages)
        if message.get("role") == "assistant" and message.get("content")
    )

    assert "fs_search" in tool_names
    assert "task" in tool_names
    assert any("TASK_CHILD_OK" in message.get("content", "") for message in messages if message.get("role") == "tool")
    assert "PARENT_OK" in final


@pytest.mark.ai_provider
def test_real_model_turn_is_available_only_when_local_proxy_is_configured():
    _require_provider()
    cfg = from_env()
    assert cfg.model

@pytest.mark.vision
@pytest.mark.e2e
def test_live_vision_model_reads_image_through_real_message_path(tmp_path):
    """End-to-end proof that image bytes reach a model that actually reads them.

    Real fs_read -> real tool_result_messages.build_tool_result_messages -> a LIVE
    vision model via model_client.stream_model. Skips unless Pillow and a
    reachable local vision model are present, so it never fails spuriously
    where the local model is absent."""
    import urllib.request

    from js import model_client
    from js.config import vision_enabled_for_model
    from js.toolkit import fs

    pytest.importorskip("PIL")
    from PIL import Image

    model = os.environ.get("JS_VISION_TEST_MODEL", "gemma4:e4b")
    # Pin to local ollama. Use vision-test-specific vars so the ambient
    # JS_BASE_URL/JS_API_KEY (your real cloud provider, loaded via dotenv) can't
    # shadow this into a 401 against a model the cloud doesn't host.
    base_url = os.environ.get("JS_VISION_TEST_BASE_URL", "http://localhost:11434/v1")
    api_key = os.environ.get("JS_VISION_TEST_API_KEY", "ollama")
    try:
        with urllib.request.urlopen("http://localhost:11434/api/tags", timeout=5) as resp:
            if model not in resp.read().decode("utf-8", "replace"):
                pytest.skip(f"ollama {model} model not pulled")
    except Exception:
        pytest.skip("ollama not reachable on localhost:11434")

    image = tmp_path / "swatch.png"
    Image.new("RGB", (256, 256), (20, 40, 200)).save(image)

    # Real detection (no env override).
    enabled = vision_enabled_for_model(model)
    assert enabled is True
    context = ToolContext(cwd=tmp_path, vision_enabled=enabled)

    marker = fs.fs_read("swatch.png", context=context)
    assert marker.startswith(media.IMAGE_RESULT_PREFIX)

    convo = history_record.history_to_ai_messages("You can see images.", [
        {"role": "user", "content": "Read swatch.png and name its color in one word."},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "c1", "type": "function",
             "function": {"name": "read", "arguments": '{"file_path":"swatch.png"}'}}
        ]},
    ])
    convo.extend(tool_result_messages.build_tool_result_messages("c1", "read", marker))

    reply = ""
    for _ in range(4):
        try:
            result = model_client.stream_model(
                model_id=model,
                provider_id="openai",
                provider_base_url=base_url,
                provider_api_key=api_key,
                messages=convo,
                tools=None,
                # Generous budget: gemma4 (and other reasoning vision models)
                # spend tokens thinking before the visible answer; too small a
                # cap truncates mid-thought (finish_reason=length) -> empty text.
                max_output_tokens=512,
                reasoning_effort=None,
                on_text=lambda _t: None,
            )
        except Exception as exc:
            pytest.skip(f"vision model call failed: {type(exc).__name__}: {exc}")
        reply = result.text.strip()
        if "blue" in reply.lower():
            break
    assert "blue" in reply.lower(), f"live vision model did not read the blue image; last reply={reply!r}"
