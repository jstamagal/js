"""The generate tool: its arguments are `js generate`'s command line, run
through the same pipeline. Every HTTP call here is stubbed."""

import base64
import io
import json

import httpx
import pytest
from PIL import Image

from js import generate_cli
from js.toolkit import generate as generate_tool
from js.toolkit.core import ToolContext, call_tool
from js.toolkit.registry import build_default_registry


def png():
    out = io.BytesIO()
    Image.new("RGB", (2, 3), "purple").save(out, "PNG")
    return out.getvalue()


def stub_http(monkeypatch, handler):
    client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(handler), **kw))


@pytest.fixture
def tool():
    return build_default_registry().resolve("generate")


def test_the_schema_offers_every_option_and_operation(tool):
    spec = tool.openai_spec()["function"]
    properties = spec["parameters"]["properties"]
    assert set(properties) == {"operation", *generate_tool.PARAMETERS}
    assert properties["operation"]["enum"] == list(generate_cli.KINDS)
    assert all(schema.get("description") for schema in properties.values())
    assert spec["description"]


def test_arguments_map_to_the_command_line_with_paths_from_the_call_directory(tmp_path):
    context = ToolContext(cwd=tmp_path)
    for name in ("first.png", "ref.png", "key.png"):
        (tmp_path / name).write_bytes(png())
    line = generate_tool.argv({
        "operation": "i2v", "prompt": "-a dash is text", "model": "xai/grok-imagine-video",
        "first_frame": "first.png", "ref": ["ref.png", "https://cdn.test/r.png"], "keyframe": ["2.5=key.png"],
        "audio": False, "duration": 4, "params": {"seed": 7, "style": {"a": 1}}, "output": "clip.mp4",
        "writer": "grok-video", "submit_only": False,
    }, context)
    assert line == [
        "--i2v", "--prompt=-a dash is text", "--model=xai/grok-imagine-video", "--param-json=seed=7",
        '--param-json=style={"a": 1}', f"--output={tmp_path / 'clip.mp4'}",
        "--agent=media-agents/grok-video", f"--ref={tmp_path / 'ref.png'}", "--ref=https://cdn.test/r.png",
        f"--first-frame={tmp_path / 'first.png'}", f"--keyframe=2.5={tmp_path / 'key.png'}", "--no-audio",
        "--duration=4",
    ]
    a = generate_cli.read_args(line)
    assert (a.op, a.kind, a.prompt, a.audio, a.duration) == ("i2v", "video", "-a dash is text", False, 4.0)
    assert a.agent == "media-agents/grok-video" and a.enhance
    assert a.params == {"seed": 7, "style": {"a": 1}}
    assert a.first_frame == str(tmp_path / "first.png")


@pytest.mark.parametrize("writer", ["defaultagent", "subagents/coder", "util/cleanup", "media-agents/nope"])
def test_a_writer_outside_media_agents_is_refused(tool, tmp_path, writer):
    text = call_tool(tool, {"operation": "t2i", "prompt": "owl", "writer": writer, "dry_run": True},
                     ToolContext(cwd=tmp_path))
    assert text.startswith("ERROR:") and "media-agents/" in text


def test_a_dry_run_names_the_stock_writer_for_the_target(tool, tmp_path):
    text = call_tool(tool, {"operation": "t2i", "prompt": "owl", "url": "http://minimax-h3-image@localhost/v1",
                            "enhance_url": "http://qwen@localhost/v1", "dry_run": True}, ToolContext(cwd=tmp_path))
    preview = json.loads(text)
    assert preview["writer"]["agent"] == "media-agents/h3-image"
    assert preview["outputs"] == [str(tmp_path / "out.png")]


def test_a_call_writes_the_file_in_its_directory_and_reports_path_and_cost(tool, tmp_path, monkeypatch):
    sent = []

    def endpoint(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(png()).decode()}],
                                         "usage": {"cost_in_usd_ticks": 37756000}})

    stub_http(monkeypatch, endpoint)
    text = call_tool(tool, {"operation": "t2i", "prompt": "owl", "url": "http://grok-imagine-image@paint.test/v1",
                            "output": "owl.png"}, ToolContext(cwd=tmp_path))
    assert text.splitlines() == [str(tmp_path / "owl.png"), "cost $0.0037756"]
    assert [body["prompt"] for body in sent] == ["owl"]
    assert Image.open(tmp_path / "owl.png").format == "PNG"


def test_a_refused_command_line_is_an_error_not_an_exit(tool, tmp_path):
    text = call_tool(tool, {"operation": "i2v", "prompt": "owl"}, ToolContext(cwd=tmp_path))
    assert text.startswith("ERROR:") and "--first-frame" in text
