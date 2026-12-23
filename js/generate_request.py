"""A media endpoint's native HTTP: the operation as its request (`prepare`), and
the request sent and its artifacts fetched (`execute`)."""
from __future__ import annotations

import base64
import json
import math
from dataclasses import dataclass, field
from urllib.parse import quote, urlsplit

from .generate_files import Asset, InlineImage, fill
from .generate_http import Charged, checked, cost_ticks, download, error_detail, refusal


@dataclass
class Request:
    url: str
    method: str = "POST"
    fields: dict = field(default_factory=dict)
    files: list = field(default_factory=list)
    query: dict = field(default_factory=dict)
    api_key_header: str = "Authorization"

    def preview(self):
        return {"method": self.method, "url": self.url, "fields": fill(self.fields, lambda asset: asset.source),
                "files": [[key, asset.source] for key, asset in self.files], "query": self.query}


def add(fields, **kwargs):
    fields.update((k, v) for k, v in kwargs.items() if v is not None)


def merge(fields, extra, reserved=()):
    duplicate = (fields.keys() | set(reserved)) & extra.keys()
    if duplicate:
        raise ValueError("duplicate request field: " + ", ".join(sorted(duplicate)))
    fields.update(extra)


def loras(specs):
    out = []
    for spec in specs or []:
        name, sep, weight = spec.partition("=")
        try:
            value = float(weight) if sep else 1.0
        except ValueError:
            value = math.nan
        if not name or not math.isfinite(value):
            raise ValueError("--lora expects NAME or NAME=WEIGHT")
        out.append({"name": name, "weight": value})
    return out or None


def diffusion(body, a):
    """The diffusion sampling options under diffusers' names, as radiance,
    vLLM-Omni and other OpenAI-style diffusion servers read them."""
    add(body, num_inference_steps=a.steps, guidance_scale=a.cfg, negative_prompt=a.negative_prompt,
        seed=a.seed, sampler=a.sampler, scheduler=a.scheduler, loras=loras(a.lora))


def images(req, a, grok):
    body = req.fields
    diffusion(body, a)
    add(body, width=a.width, height=a.height)
    add(body, n=a.count, size=a.size, quality=a.quality, background=a.background,
        resolution=a.resolution, aspect_ratio=a.aspect_ratio)
    if not grok and (a.format or a.output and a.output != "-" and a.fmt != "png"):
        body["output_format"] = "jpeg" if a.fmt == "jpg" else a.fmt
    if a.op == "t2i":
        return "/images/generations"
    sources = [Asset(i) for i in ([a.image] if a.image else []) + (a.ref or [])]
    if grok:
        refs = [{"url": s, "type": "image_url"} for s in sources]
        if len(refs) == 1:
            body["image"] = refs[0]
        else:
            body["images"] = refs
        if a.mask or a.markup:
            raise ValueError("Grok JSON edits accept reference images; mask and markup require the GPT Image edit route")
    elif a.markup:
        if a.mask:
            raise ValueError("--markup and --mask are mutually exclusive")
        body["images"] = [{"image_url": s} for s in sources]
        body["markup"] = {"image_url": Asset(a.markup)}
    else:
        req.files.extend(("image[]", s) for s in sources)
        if a.mask:
            req.files.append(("mask", Asset(a.mask)))
    return "/images/edits"


def keyframes(specs):
    frames = []
    for spec in specs or []:
        sec, sep, path = spec.partition("=")
        try:
            timestamp = float(sec)
        except ValueError:
            timestamp = math.nan
        if not sep or not path or not math.isfinite(timestamp) or timestamp < 0:
            raise ValueError("--keyframe expects a nonnegative SEC=FILE")
        frames.append((timestamp, path))
    return sorted(frames, key=lambda frame: frame[0])


def video(req, a):
    body = req.fields
    diffusion(body, a)
    if a.width is not None:
        body["size"] = f"{a.width}x{a.height}"
    add(body, duration=a.duration, resolution=a.resolution, aspect_ratio=a.aspect_ratio, generate_audio=a.audio)
    for key, source in [("image", a.first_frame), ("last_frame", a.last_frame), ("video", a.video)]:
        if source:
            body[key] = {"url": Asset(source)}
    if a.ref:
        body["reference_images"] = [{"url": Asset(s)} for s in a.ref]
    if a.keyframe:
        body["keyframes"] = [{"timestamp_s": timestamp, "image": {"url": Asset(path)}}
                             for timestamp, path in keyframes(a.keyframe)]
    return {"v2v": "/videos/edits", "extend-video": "/videos/extensions"}.get(a.op, "/videos/generations")


def eleven(req, a, model):
    req.api_key_header = "xi-api-key"
    req.fields = {"model_id": model}
    body = req.fields
    if a.list_voices:
        req.fields.clear()
        req.method = "GET"
        return "/voices"
    formats = {"mp3": "mp3_44100_128", "wav": "wav_44100", "pcm": "pcm_44100"}
    req.query["output_format"] = formats.get(a.fmt, a.fmt)
    if a.op == "tts":
        if a.enhance:
            raise ValueError("ElevenLabs speech takes delivery cues in the script; omit --enhance")
        if not a.voice or a.instructions:
            raise ValueError("ElevenLabs speech needs --voice ID and takes delivery cues in the script")
        add(body, text=a.prompt, language_code=a.language)
        return "/text-to-speech/" + quote(a.voice, safe="")
    if a.op == "sfx":
        add(body, text=a.prompt, duration_seconds=a.duration, loop=a.loop or None)
        return "/sound-generation"
    if a.composition_plan:
        if a.prompt or a.lyrics or a.instrumental or a.duration or a.enhance:
            raise ValueError("--composition-plan supplies the complete song, including lyrics, style and timing")
        body["composition_plan"] = json.loads(a.composition_plan.read_text())
    elif a.lyrics:
        if a.instrumental:
            raise ValueError("--instrumental and --lyrics are mutually exclusive")
        body["composition_plan"] = {
            "positive_global_styles": [a.prompt] if a.prompt else [], "negative_global_styles": [],
            "sections": [{"section_name": "Song", "positive_local_styles": [], "negative_local_styles": [],
                          "duration_ms": round((a.duration or 30) * 1000), "lines": a.lyrics.splitlines()}]}
    else:
        add(body, prompt=a.prompt, force_instrumental=a.instrumental or None,
            music_length_ms=round(a.duration * 1000) if a.duration else None)
    return "/music"


def google_route(a, base):
    if a.kind != "image":
        return False
    if urlsplit(base).hostname == "generativelanguage.googleapis.com" or base.rstrip("/").endswith("/v1beta"):
        return True
    name = a.route.model.rsplit("/", 1)[-1]
    return a.route.provider_id in {"cpa", "cliproxyapi"} and name.startswith("gemini-") and "image" in name


def google_image(a, base):
    if (a.resume or a.mask or a.markup or a.size or a.quality or a.background or a.width or a.steps or a.cfg is not None
            or a.negative_prompt is not None or a.seed is not None or a.sampler or a.scheduler or a.lora):
        raise ValueError("native Google image requests take --aspect-ratio and --resolution; "
                         "use --param-json for additional native fields")
    base = base.rstrip("/")
    if base.endswith("/v1"):
        base = base[:-3]
    if not base.endswith("/v1beta"):
        base += "/v1beta"
    model = a.route.model
    url = base + "/models/" + quote(model, safe="/")
    if model.rsplit("/", 1)[-1].startswith("imagen-"):
        if a.op != "t2i":
            raise ValueError("Imagen predict takes --t2i")
        params = {}
        add(params, sampleCount=a.count, aspectRatio=a.aspect_ratio, sampleImageSize=a.resolution)
        if a.format:
            params["outputOptions"] = {"mimeType": "image/" + ("jpeg" if a.fmt == "jpg" else a.fmt)}
        req = Request(url + ":predict", fields={"instances": [{"prompt": a.prompt}], "parameters": params})
    else:
        parts = [InlineImage(s) for s in ([a.image] if a.image else []) + (a.ref or [])]
        parts.append({"text": a.prompt})
        generation = {"responseModalities": ["IMAGE"]}
        image_config = {}
        add(image_config, imageSize=a.resolution, aspectRatio=a.aspect_ratio)
        add(generation, candidateCount=a.count, imageConfig=image_config or None)
        req = Request(url + ":generateContent", fields={"contents": [{"role": "user", "parts": parts}],
                                                       "generationConfig": generation})
    if urlsplit(base).hostname == "generativelanguage.googleapis.com":
        req.api_key_header = "x-goog-api-key"
    merge(req.fields, a.params)
    return req


def prepare(a):
    """The request ``a`` is on the endpoint of ``a.route``."""
    route = a.route
    base = route.base_url
    if not base:
        base = {"openai": "https://api.openai.com/v1", "mistral": "https://api.mistral.ai/v1",
                "elevenlabs": "https://api.elevenlabs.io/v1"}.get(route.provider_id)
    if not base:
        raise ValueError("no media endpoint resolved; use a saved provider/model or -u URL")
    if google_route(a, base):
        return google_image(a, base)
    model = route.model
    host = urlsplit(base).hostname
    if urlsplit(base).path in {"", "/"}:
        base = base.rstrip("/") + "/v1"
    req = Request(base.rstrip("/"), fields={"model": model})
    add(req.fields, prompt=a.prompt)
    grok = route.provider_id == "xai" or host == "api.x.ai" or model.rsplit("/", 1)[-1].startswith("grok-")
    is_eleven = route.provider_id == "elevenlabs" or host == "api.elevenlabs.io"
    if a.resume:
        if a.kind != "video":
            raise ValueError("--resume on this endpoint takes a video operation")
        req.method = "GET"
        req.fields.clear()
        path = "/videos/" + quote(a.resume, safe="")
    elif a.kind == "image":
        path = images(req, a, grok)
    elif a.kind == "video":
        path = video(req, a)
    elif a.kind in {"music", "sfx"} or (is_eleven and a.op == "tts"):
        path = eleven(req, a, model)
    elif a.op == "stt":
        path = "/audio/transcriptions"
        req.files = [("file", Asset(a.audio_file))]
        add(req.fields, language=a.language, diarize=a.diarize or None,
            timestamp_granularities="segment" if a.diarize or a.timestamps else None)
    elif a.list_voices:
        path = "/tts/voices" if grok else "/audio/voices"
        req.method = "GET"
        req.fields.clear()
    elif host == "api.x.ai" or route.provider_id == "xai":
        if a.instructions or a.enhance:
            raise ValueError("native Grok TTS takes delivery cues in the spoken script; omit --instructions and --enhance")
        path = "/tts"
        req.fields = {"text": a.prompt, "output_format": {"codec": a.fmt}}
        add(req.fields, voice_id=a.voice, language=a.language)
    else:
        path = "/audio/speech"
        req.fields = {"model": model, "input": a.prompt, "response_format": a.fmt}
        add(req.fields, voice=a.voice, instructions=a.instructions, language=a.language)
    req.url += path
    merge(req.fields, a.params, [k for k, _ in req.files] + list(req.query))
    return req


def _pretty(value):
    return (json.dumps(value, indent=2, ensure_ascii=False) + "\n").encode()


def execute(client, req, a):
    """Send ``req`` and return its artifacts: none for a --submit-only job."""
    headers = {}
    if a.route.api_key:
        headers[req.api_key_header] = ("Bearer " if req.api_key_header == "Authorization" else "") + a.route.api_key
    headers.update(a.route.headers)
    if a.resume:
        return [wait_video(client, req.url, headers, a)]
    if req.method == "GET":
        response = client.get(req.url, headers=headers)
    elif req.files:
        files = [(k, src.upload(client)) for k, src in req.files]
        fields = {k: v if isinstance(v, str) else json.dumps(v) for k, v in req.fields.items()}
        response = client.post(req.url, headers=headers, params=req.query, data=fields, files=files)
    else:
        response = client.post(req.url, headers=headers, params=req.query,
                               json=fill(req.fields, lambda asset: asset.wire(client)))
    checked(response)
    if a.list_voices:
        return [_pretty(response.json())]
    if a.op == "stt":
        data = response.json()
        if a.fmt == "json":
            return [_pretty(data)]
        return [(data["text"].rstrip("\n") + "\n").encode()]
    if a.kind == "image":
        results = []
        data = response.json()
        a.cost_ticks = cost_ticks(data)
        if req.url.endswith(":generateContent"):
            for candidate in data.get("candidates", []):
                for part in candidate.get("content", {}).get("parts", []):
                    if "inlineData" in part and not part.get("thought"):
                        results.append(base64.b64decode(part["inlineData"]["data"], validate=True))
            if not results:
                raise ValueError(f"Gemini returned no image: {data.get('promptFeedback') or 'no image part'}")
            return results
        if req.url.endswith(":predict"):
            return [base64.b64decode(item["bytesBase64Encoded"], validate=True) for item in data["predictions"]]
        for item in data["data"]:
            if item.get("b64_json"):
                results.append(base64.b64decode(item["b64_json"], validate=True))
            else:
                results.append(download(client, item["url"], response, headers, a.network))
        return results
    if a.kind == "video":
        job = response.json().get("request_id")
        if not isinstance(job, str) or not job:
            raise ValueError("video endpoint did not return a request_id")
        a.job = job
        if a.submit_only:
            return []
        a.say(f"request_id={job}")
        return [wait_video(client, req.url.rsplit("/", 1)[0] + "/" + quote(job, safe=""), headers, a)]
    if response.headers.get("content-type", "").split(";")[0] in {"application/json", "text/html"}:
        raise ValueError(f"expected audio bytes, received {response.text[:500]}")
    return [response.content]


def wait_video(client, url, headers, a):
    while True:
        response = checked(client.get(url, headers=headers))
        data = response.json()
        status = data.get("status")
        if status == "done":
            # xAI reports the job's cost on the finished poll, not on the submission.
            a.cost_ticks = cost_ticks(data)
            video = data.get("video") if isinstance(data.get("video"), dict) else {}
            if video.get("url"):
                return download(client, video["url"], response, headers, a.network)
            moderation = ("video withheld by content moderation (respect_moderation false)"
                          if video.get("respect_moderation") is False else None)
            detail = error_detail(data, moderation)
            if a.cost_ticks is not None:
                raise Charged(a.cost_ticks, "video job done", detail)
            raise ValueError(f"video job done without a video URL: {detail}")
        if status not in {"pending", "queued", "in_progress", "processing", "running"}:
            raise (refusal(data, f"video job {status}")
                   or ValueError(f"video job {status}: {data.get('error') or data.get('message') or status}"))
        a.network.aborted.wait(5)
