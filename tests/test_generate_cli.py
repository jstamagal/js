import base64
import io
import json
import socket
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from PIL import Image

from js import entry, generate_writer, logins


def encoded(fmt="PNG", color="purple"):
    out = io.BytesIO()
    Image.new("RGB", (2, 3), color).save(out, fmt)
    return out.getvalue()


MEDIA_FIXTURES = Path(__file__).resolve().parent / "fixtures" / "generate"


def video_bytes():
    return (MEDIA_FIXTURES / "video.mp4").read_bytes()


def mock_http(monkeypatch, handler):
    client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(handler), **kw))


def mock_dns(monkeypatch, hosts):
    def resolve(host, port, *, type):
        return [(socket.AF_INET, type, socket.IPPROTO_TCP, "", (hosts[host], port))]

    monkeypatch.setattr(socket, "getaddrinfo", resolve)


def run(*args):
    return entry.main(["generate", *args])


def test_env_saved_login_and_explicit_writer_routes(monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)
    logins.save_login(logins.Login("paint", sdk_provider_id="openai", provider_base_url="http://paint.test",
                                   provider_api_key="private-media-key"))
    monkeypatch.setenv("JS_IMAGE_MODEL", "paint/team/model")
    assert run("--t2i", "-p", "test", "--enhance-url", "http://refiner@write.test/v1", "--dry-run") == 0
    raw = capsys.readouterr().out
    assert "private-media-key" not in raw
    data = json.loads(raw)
    assert data["fields"] == {"model": "team/model", "prompt": "test"}
    assert data["url"] == "http://paint.test/v1/images/generations"
    assert data["writer"]["url"] == "http://write.test/v1"
    assert data["writer"]["model"] == "refiner"
    assert data["outputs"] == ["out.png"]
    assert not Path("out.png").exists()


def test_diffusion_sampling_flags_use_diffusers_field_names(monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)
    flags = ("--steps", "30", "--cfg", "4.5", "--negative-prompt", "blurry", "-s", "42",
             "--sampler", "dpmpp_2m", "--scheduler", "karras", "--lora", "ink=0.8", "--lora", "film")
    assert run("--t2i", "-u", "http://noct@paint.test/v1", "-p", "owl", "--dry-run", *flags) == 0
    fields = json.loads(capsys.readouterr().out)["fields"]
    assert fields == {"model": "noct", "prompt": "owl", "num_inference_steps": 30, "guidance_scale": 4.5,
                      "negative_prompt": "blurry", "seed": 42, "sampler": "dpmpp_2m", "scheduler": "karras",
                      "loras": [{"name": "ink", "weight": 0.8}, {"name": "film", "weight": 1.0}]}
    assert run("--t2v", "-u", "http://ltx@paint.test/v1", "-p", "owl", "--dry-run", "--guidance-scale", "3",
               "-W", "768", "-H", "512") == 0
    fields = json.loads(capsys.readouterr().out)["fields"]
    assert (fields["guidance_scale"], fields["size"]) == (3.0, "768x512")
    assert run("--t2i", "-u", "http://noct@paint.test/v1", "-p", "owl", "--dry-run", "-W", "1024", "-H", "768") == 0
    fields = json.loads(capsys.readouterr().out)["fields"]
    assert (fields["width"], fields["height"]) == (1024, 768)
    for bad in [("--tts", "-p", "hi", "--steps", "4"), ("--t2i", "-p", "owl", "--steps", "0"),
                ("--t2i", "-p", "owl", "-W", "512"), ("--t2i", "-p", "owl", "-W", "512", "-H", "512", "--size", "1x1")]:
        with pytest.raises(SystemExit):
            run("-u", "http://m@paint.test/v1", *bad)


def test_diffusion_edit_sends_sampling_as_multipart_fields(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    Path("a.png").write_bytes(encoded())
    image = base64.b64encode(encoded()).decode()
    def handler(req):
        body = req.content
        assert b'name="num_inference_steps"\r\n\r\n12\r\n' in body
        assert b'name="loras"\r\n\r\n[{"name": "ink", "weight": 1.0}]\r\n' in body
        return httpx.Response(200, json={"data": [{"b64_json": image}]})
    mock_http(monkeypatch, handler)
    assert run("--i2i", "-u", "http://noct@paint.test/v1", "--image", "a.png", "-p", "go",
               "--steps", "12", "--lora", "ink") == 0


def test_image_count_refs_and_conversion(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    Path("a.png").write_bytes(encoded())
    Path("b.png").write_bytes(encoded())
    image = base64.b64encode(encoded("JPEG")).decode()
    def handler(req):
        assert req.url.path == "/v1/images/edits"
        assert req.content.index(b'filename="a.png"') < req.content.index(b'filename="b.png"')
        assert req.content.count(b'name="image[]"') == 2
        return httpx.Response(200, json={"data": [{"b64_json": image}] * 2})
    mock_http(monkeypatch, handler)
    args = ("--i2i", "-u", "http://m@paint.test/v1", "--image", "a.png", "--ref", "b.png", "-n", "2", "-p", "go")
    assert run(*args) == 0
    for path in ["out-001.png", "out-002.png"]:
        with Image.open(path) as pic:
            assert (pic.format, pic.size) == ("PNG", (2, 3))
    Path("out-001.png").write_bytes(b"stale")
    assert run(*args) == 0
    with Image.open("out-001.png") as pic:
        assert pic.format == "PNG"


@pytest.mark.parametrize("fmt", ["PNG", "JPEG", "GIF", "WEBP"])
@pytest.mark.parametrize("malformed", [False, True])
def test_native_image_download_validated_before_replacing_output(monkeypatch, tmp_path, capsys, fmt, malformed):
    monkeypatch.chdir(tmp_path)
    mock_dns(monkeypatch, {"paint.test": "192.0.0.9"})
    output = Path("out." + fmt.lower())
    original = encoded(fmt)
    output.write_bytes(original)
    generated = encoded(fmt, "orange")
    payload = generated[: len(generated) // 2] if malformed else generated
    if malformed:
        with pytest.raises(OSError), Image.open(io.BytesIO(payload)) as image:
            image.load()

    def handler(req):
        if req.method == "POST":
            return httpx.Response(200, json={"data": [{"url": "/artifact"}]})
        assert req.url.path == "/artifact"
        return httpx.Response(200, content=payload)

    mock_http(monkeypatch, handler)
    status = run("--t2i", "-u", "https://m@paint.test/v1", "-p", "go", "-o", str(output))
    out = capsys.readouterr()
    assert (status, output.read_bytes(), out.out.strip()) == (
        (1, original, "") if malformed else (0, generated, str(output)))


@pytest.mark.parametrize(("fmt", "trim", "tail"), [("PNG", 4, b""), ("GIF", 1, b""), ("GIF", 1, b"!\xfe\x01;")])
def test_decodable_image_with_missing_trailer_preserves_output(monkeypatch, tmp_path, fmt, trim, tail):
    original = encoded(fmt)
    output = tmp_path / ("out." + fmt.lower())
    output.write_bytes(original)
    payload = encoded(fmt, "orange")[:-trim] + tail
    mock_http(monkeypatch, lambda req: httpx.Response(200, json={
        "data": [{"b64_json": base64.b64encode(payload).decode()}]}))
    assert run("--t2i", "-u", "https://m@paint.test/v1", "-p", "go", "-o", str(output)) == 1
    assert output.read_bytes() == original


@pytest.mark.parametrize(("label", "size", "extra", "valid"), [
    (0xF9, 3, b"", False), (0xF9, 4, b"", True), (0xF9, 4, b"\x01x", False),
    (0xFF, 10, b"", False), (0xFF, 11, b"\x01x", True),
    (0x01, 11, b"", False), (0x01, 12, b"\x01x", True),
])
def test_gif_extension_headers_checked_before_replacing_output(monkeypatch, tmp_path, label, size, extra, valid):
    output = tmp_path / "out.gif"
    original = encoded("GIF")
    output.write_bytes(original)
    frame = encoded("GIF", "orange")
    table_size = 3 * (2 << (frame[10] & 7)) if frame[10] & 0x80 else 0
    start = 13 + table_size
    headers = {0xF9: bytes(4), 0xFF: b"TESTAPP1001", 0x01: bytes.fromhex("0000 0000 0100 0100 01 01 00 01")}
    extension = bytes([0x21, label, size]) + headers[label][:size] + extra + b"\x00"
    payload = b"GIF89a" + frame[6:start] + extension + frame[start:]
    mock_http(monkeypatch, lambda req: httpx.Response(200, json={
        "data": [{"b64_json": base64.b64encode(payload).decode()}]}))
    status = run("--t2i", "-u", "https://m@paint.test/v1", "-p", "go", "-o", str(output))
    assert (status, output.read_bytes()) == ((0, payload) if valid else (1, original))


def test_nested_agent_precedence_and_verbatim_tts(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    from js import paths
    directory = paths.global_agents_dir() / "media" / "narrator"
    directory.mkdir(parents=True)
    (directory / "agent.yaml").write_text("model: fallback-writer\n")
    (directory / "01-prompt.md").write_text("Whisper the directions.")
    monkeypatch.setenv("JS_EXTRA_HEADERS", "x-js-scrub: off; X-Pool: writer")
    script = "  Hello!\n"
    def writer(**kw):
        assert kw["model_id"] == "per-run"
        assert kw["provider_base_url"] == "http://writer.test/v1"
        assert kw["provider_headers"] == {"X-JS-Scrub": "on", "X-Pool": "writer"}
        assert kw["tools"] is None
        assert "Whisper the directions." in str(kw["messages"][0])
        return SimpleNamespace(text="Speak quietly.", finish_reason="stop")
    monkeypatch.setattr(generate_writer.model_client, "stream_model", writer)
    def handler(req):
        assert json.loads(req.content) == {"model": "tts", "response_format": "mp3", "input": script,
                                          "instructions": "Speak quietly.", "voice": "coral"}
        return httpx.Response(200, content=b"speech")
    mock_http(monkeypatch, handler)
    assert run("--tts", "-u", "http://tts@media.test/v1", "-a", "media/narrator", "--voice", "coral",
               "--enhance-url", "http://per-run@writer.test/v1", "-p", script) == 0
    assert Path("out.mp3").read_bytes() == b"speech"


def test_video_submit_resume_and_cross_origin_download(monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("JS_API_KEY", "private")
    mock_dns(monkeypatch, {"cdn": "192.0.0.9", "render.local.test": "127.0.0.1"})
    seen = []
    def handler(req):
        seen.append((req.method, req.url.path))
        if req.method == "POST":
            assert json.loads(req.content)["generate_audio"] is False
            return httpx.Response(200, json={"request_id": "job1"})
        if req.url.host == "render.local.test":
            stream = SimpleNamespace(get_extra_info=lambda key: ("127.0.0.1", 80))
            return httpx.Response(200, json={"status": "done", "video": {
                "url": "http://192.168.0.5/clip.mp4"}}, extensions={"network_stream": stream})
        if req.url.host == "192.168.0.5":
            assert "authorization" not in req.headers
            return httpx.Response(200, content=video_bytes())
        if req.url.host == "render":
            assert req.headers["authorization"] == "Bearer private"
            return httpx.Response(200, json={"status": "done", "video": {"url": "https://cdn/clip.mp4"}})
        assert "authorization" not in req.headers
        assert req.headers["host"] == "cdn"
        assert req.url.host == "192.0.0.9"
        assert req.extensions["sni_hostname"] == "cdn"
        return httpx.Response(200, content=video_bytes())
    mock_http(monkeypatch, handler)
    route = ("-u", "http://video@render/v1")
    assert run(*route, "--t2v", "-p", "hello", "--no-audio", "--submit-only") == 0
    assert capsys.readouterr().out.strip() == "job1"
    assert run(*route, "--resume", "job1") == 0
    assert seen == [("POST", "/v1/videos/generations"), ("GET", "/v1/videos/job1"), ("GET", "/clip.mp4")]
    assert Path("out.mp4").read_bytes() == video_bytes()
    assert run("-u", "http://video@render.local.test/v1", "--resume", "job1", "-o", "local.mp4") == 0
    assert Path("local.mp4").read_bytes() == video_bytes()
    assert seen[-2:] == [("GET", "/v1/videos/job1"), ("GET", "/clip.mp4")]


def test_music3_uses_the_wav_not_its_duplicate_player_preview(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    mock_dns(monkeypatch, {"cdn": "192.0.0.9"})
    posts = []

    def handler(req):
        if req.url.host == "huggingface.co":
            return httpx.Response(200, json={"host": "https://demo.hf.space"})
        if req.headers["host"] == "cdn":
            assert req.url.path == "/track.wav"
            return httpx.Response(200, content=b"RIFFmusic")
        if req.method == "POST":
            assert req.url.path.endswith("/call/v2/studio_generate")
            posts.append(json.loads(req.content))
            return httpx.Response(200, json={"event_id": "abc"})
        return httpx.Response(200, text='event: complete\ndata: [{"url":"https://cdn/player"},"done",{"url":"https://cdn/track.wav"},7]\n\n')

    mock_http(monkeypatch, handler)
    args = ["--space", "MiniMaxAI/MiniMax-Music3", "--music"]
    assert run(*args, "--instrumental", "--duration", "32", "-p", "sax") == 0
    assert posts[0]["state"]["lyrics"] == "[instrumental]" and posts[0]["duration"] == 32
    assert Path("out.wav").read_bytes() == b"RIFFmusic"
    assert run(*args, "--resume", "abc", "-o", "again.wav") == 0
    assert len(posts) == 1 and Path("again.wav").read_bytes() == b"RIFFmusic"


def test_space_submission_upload_resume_and_token(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HF_TOKEN", "hf_test")
    mock_dns(monkeypatch, {"cdn": "192.0.0.9"})
    source = tmp_path / "first.png"
    source.write_bytes(encoded())
    methods = []
    def handler(req):
        methods.append(req.method)
        if req.headers["host"] == "cdn":
            assert "authorization" not in req.headers
            return httpx.Response(200, content=video_bytes())
        assert req.headers["authorization"] == "Bearer hf_test"
        if req.url.host == "huggingface.co":
            return httpx.Response(200, json={"host": "https://owner-demo.hf.space"})
        if req.url.path.endswith("/upload"):
            return httpx.Response(200, json=["/tmp/gradio/upload"])
        if req.method == "POST":
            assert req.url.path == "/gradio_api/call/v2/generate"
            assert json.loads(req.content) == {"prompt": "snow", "steps": 12, "image_path": {
                "path": "/tmp/gradio/upload", "meta": {"_type": "gradio.FileData"}}}
            return httpx.Response(200, json={"event_id": "abc"})
        assert req.url.path.endswith("/generate/abc")
        return httpx.Response(200, text='event: complete\ndata: [{"video":{"url":"https://cdn/v"}},42,"info"]\n\n')
    mock_http(monkeypatch, handler)
    assert run("--i2v", "--space", "owner/demo", "--first-frame", str(source), "-p", "snow", "--param-json",
               "steps=12", "--submit-only") == 0
    methods.clear()
    assert run("--resume", "abc", "-m", "hf.space/owner/demo") == 0
    assert methods == ["GET"] * 3
    assert Path("out.mp4").read_bytes() == video_bytes()


def test_music_lyrics_and_segment_transcript(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ELEVENLABS_API_KEY", "eleven-key")
    def handler(req):
        if req.url.host == "api.elevenlabs.io":
            assert req.headers["xi-api-key"] == "eleven-key" and "authorization" not in req.headers
            body = json.loads(req.content)
            section, = body["composition_plan"]["sections"]
            assert section["lines"] == ["One!", "Two."]
            assert section["duration_ms"] == 12000
            assert "prompt" not in body
            return httpx.Response(200, content=b"audio")
        assert req.url.path == "/v1/audio/transcriptions"
        assert b'name="diarize"' in req.content and b'segment' in req.content
        return httpx.Response(200, json={"text": "One!", "segments": [{"speaker_id": "one"}]})
    mock_http(monkeypatch, handler)
    assert run("--music", "-m", "elevenlabs/music_v1", "-p", "folk", "--lyrics", "One!\nTwo.", "--duration", "12") == 0
    assert run("--stt", "-u", "http://voxtral@stt/v1", "--audio-file", "out.mp3", "--diarize", "-o", "out.json") == 0
    assert json.loads(Path("out.json").read_text())["segments"][0]["speaker_id"] == "one"



def test_native_gemini_edit_roundtrip(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    Path("ref.png").write_bytes(encoded())
    def handler(req):
        assert req.url.path == "/v1beta/models/gemini-3.1-flash-image:generateContent"
        body = json.loads(req.content)
        image, prompt = body["contents"][0]["parts"]
        assert image["inlineData"]["mimeType"] == "image/png"
        assert prompt == {"text": "Make it snow"}
        assert body["generationConfig"]["imageConfig"] == {"aspectRatio": "16:9", "imageSize": "2K"}
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [image]}}]})
    mock_http(monkeypatch, handler)
    assert run("--i2i", "--ref", "ref.png", "--aspect-ratio", "16:9", "--resolution", "2K",
               "-p", "Make it snow", "-u", "http://gemini-3.1-flash-image@proxy/v1beta") == 0
    assert Path("out.png").read_bytes() == encoded()


def test_failed_resume_preserves_output_and_never_posts(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    Path("out.mp4").write_bytes(b"original")
    def handler(req):
        assert req.method == "GET"
        return httpx.Response(200, json={"status": "expired"})
    mock_http(monkeypatch, handler)
    assert run("--resume", "old", "-u", "http://m@localhost/v1") == 1
    assert Path("out.mp4").read_bytes() == b"original"


def test_default_h3_writer_is_overridable(monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)
    args = ("--t2i", "-u", "http://minimax-h3-image@localhost/v1", "-p", "owl", "--dry-run",
            "--enhance-url", "http://qwen@localhost/v1")
    assert run(*args) == 0
    assert json.loads(capsys.readouterr().out)["writer"]["agent"] == "media-agents/h3-image"
    assert run(*args, "-a", "media-agents/media-writer") == 0
    assert json.loads(capsys.readouterr().out)["writer"]["agent"] == "media-agents/media-writer"


@pytest.mark.parametrize("kind, target, agent", [
    ("image", "gpt-image-1.5", "gpt-image"),
    ("image", "gpt-image-2.6-sunburst", "gpt-image"),
    ("image", "grok-imagine-image-2.0", "grok-image"),
    ("image", "gemini-3.1-flash-image", "gemini-image"),
    ("image", "vx/imagen-4.0-ultra-generate-001", "imagen-image"),
    ("image", "hf.space/MiniMaxAI/minimax-h3-image", "h3-image"),
    ("image", "sd-cpp-local", "media-writer"),
    ("video", "grok-imagine-video-1.5", "grok-video"),
    ("video", "hf.space/MiniMaxAI/MiniMax-H3-Turbo-Lora", "h3-video"),
    ("video", "MiniMax-Hailuo-2.3", "h3-video"),
    ("video", "gpt-image-1.5", "media-writer"),
    ("tts", "gpt-4o-mini-tts", "gpt-speech"),
    ("tts", "piper", "media-writer"),
    ("music", "music_v1", "elevenlabs-music"),
    ("sfx", "eleven_text_to_sound_v2", "elevenlabs-sfx"),
])
def test_stock_writer_follows_kind_and_model_family(kind, target, agent):
    assert generate_writer.stock_writer(kind, target) == f"media-agents/{agent}"


def test_every_stock_writer_resolves_under_media_agents():
    from js import paths, persona
    for agent in {row[2] for row in generate_writer.WRITERS} | {"media-writer"}:
        name = f"media-agents/{agent}"
        assert paths.agent_dirs(name) == (paths.defaults_dir() / "agents" / "media-agents" / agent,)
        assert persona.load_agent_prompt_spec(name, paths.agent_roots(), env=False).system.strip()


def test_writer_brief_carries_switches_and_family_writer(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    briefs = []
    def writer(**kw):
        briefs.append((kw["messages"][0].text, json.loads(kw["messages"][1].text)))
        return SimpleNamespace(text="Steady rain.", finish_reason="stop")
    monkeypatch.setattr(generate_writer.model_client, "stream_model", writer)
    mock_http(monkeypatch, lambda req: httpx.Response(200, content=b"sound"))
    assert run("--sfx", "-m", "elevenlabs/eleven_text_to_sound_v2", "--loop", "--duration", "5",
               "--enhance-url", "http://w@writer.test/v1", "-p", "rain") == 0
    system, brief = briefs[0]
    assert brief["loop"] is True and brief["duration"] == 5
    assert "instrumental" not in brief
    assert generate_writer.persona.load_agent_prompt_spec(
        "media-agents/elevenlabs-sfx", generate_writer.paths.agent_roots(), env=False).system.strip()[:40] in system


def test_official_h3_turbo_workflow_inputs(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert run("--t2v", "--space", "MiniMaxAI/MiniMax-H3-Turbo-Lora", "-p", "snow", "--duration", "3",
               "--param-json", "steps=4", "--dry-run") == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["api_path"].endswith("/call/v2/output_video")
    fields = plan["fields"]
    assert (fields["in_0"], fields["in_1"], fields["in_4"], fields["in_5"]) == ("snow", None, 3, 4)


@pytest.mark.parametrize(("redirect", "address"), [
    (False, "127.0.0.1"), (True, "192.168.0.5"), (True, "fe80::1"), (False, "100.64.0.1"),
])
def test_artifact_download_blocks_nonpublic_address(monkeypatch, tmp_path, capsys, redirect, address):
    monkeypatch.chdir(tmp_path)
    artifact = "https://artifact.test/clip.mp4"
    forbidden = "http://internal.test/clip.mp4"
    mock_dns(monkeypatch, {"render.test": "192.0.0.9", "artifact.test": "192.0.0.10",
                           "internal.test": address})

    def handler(req):
        if req.headers["host"] == "render.test":
            return httpx.Response(200, json={"status": "done", "video": {
                "url": artifact if redirect else forbidden}})
        if req.headers["host"] == "artifact.test":
            return httpx.Response(302, headers={"location": forbidden})
        pytest.fail("nonpublic destination reached the mock transport")

    mock_http(monkeypatch, handler)
    assert run("--resume", "job", "-u", "https://m@render.test/v1") == 1
    assert forbidden in capsys.readouterr().err
    assert not Path("out.mp4").exists()


@pytest.mark.parametrize("payload", [b"<html>Log in</html>", (MEDIA_FIXTURES / "audio-only.mp4").read_bytes()],
                         ids=["html", "audio-only"])
def test_video_download_rejects_nonvideo_and_preserves_output(monkeypatch, tmp_path, payload):
    monkeypatch.chdir(tmp_path)
    mock_dns(monkeypatch, {"render.test": "192.0.0.9"})
    original = Path("out.mp4")
    original.write_bytes(video_bytes())

    def handler(req):
        if req.url.path.endswith("/job"):
            return httpx.Response(200, json={"status": "done", "video": {"url": "/clip.mp4"}})
        return httpx.Response(200, headers={"content-type": "video/mp4"}, content=payload)

    mock_http(monkeypatch, handler)
    assert run("--resume", "job", "-u", "https://m@render.test/v1") == 1
    assert original.read_bytes() == video_bytes()


def test_space_resume_saves_explicit_image_count(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    mock_dns(monkeypatch, {"owner-demo.hf.space": "192.0.0.9"})
    images = [encoded(), encoded("JPEG")]
    downloaded = []

    def handler(req):
        assert req.method == "GET"
        if req.url.host == "huggingface.co":
            return httpx.Response(200, json={"host": "https://owner-demo.hf.space"})
        if req.url.path.endswith("/job"):
            data = json.dumps([[{"image": {"url": f"/image/{i}"}} for i in range(len(images))]])
            return httpx.Response(200, text=f"event: complete\ndata: {data}\n\n")
        index = int(req.url.path.rsplit("/", 1)[1])
        downloaded.append(index)
        return httpx.Response(200, content=images[index])

    mock_http(monkeypatch, handler)
    assert run("--t2i", "--space", "owner/demo", "--resume", "job", "--count", "2") == 0
    assert downloaded == [0, 1]
    for path in ["out-001.png", "out-002.png"]:
        with Image.open(path) as pic:
            assert (pic.format, pic.size) == ("PNG", (2, 3))


@pytest.mark.parametrize("endpoint", ["https://m@api.x.ai/v1", "https://m@api.elevenlabs.io/v1"])
def test_native_tts_rejects_enhancement_before_writer(monkeypatch, tmp_path, endpoint):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(generate_writer, "enhance", lambda *args: pytest.fail("writer called"))
    mock_http(monkeypatch, lambda req: pytest.fail("media endpoint called"))
    assert run("--tts", "-u", endpoint, "--voice", "voice", "--enhance", "-p", "Read me") == 1


def test_h3_writers_hold_the_notation_the_models_read():
    """The stock H3 writers carry MiniMax's notation in the prompt file itself: nothing is loaded at run time."""
    from js import paths, persona
    for name, tokens in (("h3-image", ("<Picture 1>", "<Subject 1>")),
                         ("h3-video", ("integrated_multimodal_description:", "overall_soundscape:",
                                       "non_diegetic_music:", "<d>[English]", "subject_definitions"))):
        system = persona.load_agent_prompt_spec(f"media-agents/{name}", paths.agent_roots(), env=False).system
        assert all(token in system for token in tokens)
        assert "!{" not in system


@pytest.mark.parametrize("vision", ["on", "off"])
def test_writer_is_sent_the_input_pictures_when_its_model_takes_images(monkeypatch, tmp_path, vision):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("JS_VISION", vision)
    Path("a.png").write_bytes(encoded())
    Path("b.png").write_bytes(encoded())
    remote = "https://references.test/c.png"

    def writer(**kw):
        user = kw["messages"][1]
        brief = json.loads(user.parts[0].text)
        assert [(p["picture"], p["file"], p["attached"]) for p in brief["pictures"]] == [
            (1, "a.png", vision == "on"), (2, "b.png", vision == "on"), (3, remote, False)]
        files = [part for part in user.parts if getattr(part, "kind", "") == "file"]
        assert len(files) == (2 if vision == "on" else 0)
        return SimpleNamespace(text="A finished prompt.", finish_reason="stop")

    monkeypatch.setattr(generate_writer.model_client, "stream_model", writer)
    image = base64.b64encode(encoded()).decode()
    def handler(req):
        assert req.method == "POST"
        assert json.loads(req.content)["images"][2]["url"] == remote
        return httpx.Response(200, json={"data": [{"b64_json": image}]})

    mock_http(monkeypatch, handler)
    assert run("--i2i", "-u", "http://grok-image@paint.test/v1", "--image", "a.png", "--ref", "b.png",
               "--ref", remote, "-p", "go",
               "--enhance-url", "http://per-run@writer.test/v1") == 0


def test_writer_picture_numbers_match_submitted_keyframes(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("JS_VISION", "on")
    frames = {name: encoded(color=color) for name, color in [
        ("start.png", "black"), ("z.png", "red"), ("a.png", "green"), ("late.png", "blue"),
    ]}
    for source, blob in frames.items():
        Path(source).write_bytes(blob)
    numbered = []

    def writer(**kw):
        brief = json.loads(kw["messages"][1].parts[0].text)
        assert [spec.split("=", 1)[1] for spec in brief["keyframe"]] == ["z.png", "a.png", "late.png"]
        numbered.extend((p["picture"], frames[p["file"]]) for p in brief["pictures"])
        return SimpleNamespace(text="Move from Picture 2 to Picture 4.", finish_reason="stop")

    def handler(req):
        body = json.loads(req.content)
        assert body["prompt"] == "Move from Picture 2 to Picture 4."
        submitted = [(item["timestamp_s"], base64.b64decode(item["image"]["url"].split(",")[1]))
                     for item in body["keyframes"]]
        assert submitted == [(1, frames["z.png"]), (1, frames["a.png"]), (2, frames["late.png"])]
        assert numbered == [(1, frames["start.png"])] + [
            (n, blob) for n, (_, blob) in enumerate(submitted, 2)]
        return httpx.Response(200, json={"request_id": "job"})

    monkeypatch.setattr(generate_writer.model_client, "stream_model", writer)
    mock_http(monkeypatch, handler)
    assert run("--i2v", "-u", "http://m@render.test/v1", "--first-frame", "start.png",
               "--keyframe", "2=late.png", "--keyframe", "1=z.png", "--keyframe", "1=a.png",
               "--enhance-url", "http://m@writer.test/v1", "-p", "go", "--submit-only") == 0


MODERATED = {"code": "imagine:content-moderated", "error": "Generated video rejected by content moderation.",
             "usage": {"cost_in_usd_ticks": 6400000000}}


def grok_video(monkeypatch, poll):
    mock_dns(monkeypatch, {"api.x.ai": "192.0.0.9"})

    def handler(req):
        if req.method == "POST":
            return httpx.Response(200, json={"request_id": "job"})
        if req.url.path == "/v1/videos/job":
            return poll()
        return httpx.Response(200, content=video_bytes())

    mock_http(monkeypatch, handler)


@pytest.mark.parametrize("usage", [{"cost_in_usd_ticks": 6400000000}, None])
def test_video_cost_reported_on_final_poll_is_printed(monkeypatch, tmp_path, capsysbinary, usage):
    monkeypatch.chdir(tmp_path)
    done = {"status": "done", "video": {"url": "https://api.x.ai/clip.mp4"}}
    if usage:
        done["usage"] = usage
    grok_video(monkeypatch, lambda: httpx.Response(200, json=done))
    assert run("--t2v", "-u", "https://grok-imagine-video@api.x.ai/v1", "-p", "snow", "-o", "-") == 0
    out = capsysbinary.readouterr()
    assert out.out == video_bytes()
    assert (b"$0.64" in out.err) == bool(usage)
    assert b"$" not in out.err.replace(b"$0.64", b"")


def test_image_cost_is_printed_in_dollars(monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)
    image = base64.b64encode(encoded()).decode()
    mock_http(monkeypatch, lambda req: httpx.Response(200, json={
        "data": [{"b64_json": image}], "usage": {"cost_in_usd_ticks": 37756000}}))
    assert run("--t2i", "-u", "http://grok-imagine-image@paint.test/v1", "-p", "owl") == 0
    out = capsys.readouterr()
    assert out.out.strip() == "out.png"
    assert "$0.0037756" in out.err


def test_cost_reported_before_a_failed_download_is_still_printed(monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)
    grok_video(monkeypatch, lambda: httpx.Response(200, json={
        "status": "done", "video": {"url": "https://api.x.ai/clip.mp4"}, "usage": {"cost_in_usd_ticks": 10**10}}))
    monkeypatch.setattr("js.generate_files.check_video", lambda data: (_ for _ in ()).throw(ValueError("bad")))
    assert run("--resume", "job", "-u", "https://m@api.x.ai/v1") == 1
    assert "$1.00" in capsys.readouterr().err


@pytest.mark.parametrize("stage", ["submit", "poll"])
def test_moderated_refusal_reports_charge_and_fails(monkeypatch, tmp_path, capsys, stage):
    monkeypatch.chdir(tmp_path)
    mock_dns(monkeypatch, {"api.x.ai": "192.0.0.9"})

    def handler(req):
        if req.method == "POST" and stage == "poll":
            return httpx.Response(200, json={"request_id": "job"})
        return httpx.Response(400, json=MODERATED)

    mock_http(monkeypatch, handler)
    assert run("--t2v", "-u", "https://grok-imagine-video@api.x.ai/v1", "-p", "snow") == 1
    out = capsys.readouterr()
    assert out.out == ""
    assert "$0.64" in out.err and "imagine:content-moderated" in out.err
    assert out.err.count("$0.64") == 1
    assert not Path("out.mp4").exists()


def test_failed_video_job_with_cost_reports_charge(monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)
    grok_video(monkeypatch, lambda: httpx.Response(200, json={
        "status": "failed", "error": {"code": "invalid_argument", "message": "content blocked by moderation"},
        "usage": {"cost_in_usd_ticks": 6400000000}}))
    assert run("--resume", "job", "-u", "https://m@api.x.ai/v1") == 1
    err = capsys.readouterr().err
    assert "$0.64" in err and "invalid_argument" in err


def test_refusal_without_usage_mentions_no_charge(monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)
    body = {key: value for key, value in MODERATED.items() if key != "usage"}
    mock_http(monkeypatch, lambda req: httpx.Response(400, json=body))
    assert run("--t2v", "-u", "http://grok-imagine-video@render.test/v1", "-p", "snow") == 1
    err = capsys.readouterr().err
    assert "$" not in err
    assert "imagine:content-moderated" in err and "HTTP 400" in err


@pytest.mark.parametrize("usage", [{"cost_in_usd_ticks": 6400000000}, None])
def test_done_poll_withheld_by_moderation_fails_and_reports_any_charge(monkeypatch, tmp_path, capsys, usage):
    monkeypatch.chdir(tmp_path)
    done = {"status": "done", "video": {"respect_moderation": False}}
    if usage:
        done["usage"] = usage
    grok_video(monkeypatch, lambda: httpx.Response(200, json=done))
    assert run("--resume", "job", "-u", "https://m@api.x.ai/v1") == 1
    err = capsys.readouterr().err
    assert "respect_moderation" in err
    assert ("$0.64" in err) == bool(usage)
    assert err.count("$") == (1 if usage else 0)
    assert not Path("out.mp4").exists()


@pytest.mark.parametrize("usage", [{"cost_in_usd_ticks": 6400000000}, None])
def test_done_poll_withheld_by_moderation_preserves_provider_error(monkeypatch, tmp_path, capsys, usage):
    monkeypatch.chdir(tmp_path)
    grok_video(monkeypatch, lambda: httpx.Response(200, json={
        "status": "done", "video": {"respect_moderation": False},
        "error": {"code": "policy_violation", "message": "The generated scene was withheld."},
        "usage": usage,
    }))
    assert run("--resume", "job", "-u", "https://m@api.x.ai/v1") == 1
    out = capsys.readouterr()
    assert out.out == ""
    assert "policy_violation" in out.err and "The generated scene was withheld." in out.err
    assert out.err.count("$0.64") == bool(usage)
    assert not Path("out.mp4").exists()


def test_charged_error_of_unfamiliar_shape_keeps_the_body(monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)
    mock_http(monkeypatch, lambda req: httpx.Response(500, json={
        "detail": "upstream-exploded", "usage": {"cost_in_usd_ticks": 6400000000}}))
    assert run("--t2i", "-u", "http://grok-imagine-image@paint.test/v1", "-p", "owl") == 1
    err = capsys.readouterr().err
    assert "upstream-exploded" in err and "$0.64" in err
