"""A single tool-free writer call routed independently of the media model."""
from __future__ import annotations

import json
import mimetypes
import re
from pathlib import Path

import ai

from . import (
    config,
    generate_route,
    imagefit,
    jail,
    messages as msgs,
    model_client,
    paths,
    persona,
    retry,
    routing,
    turn_settings,
    usage,
)
from .cli_options import RunOptions, invocation
from .generate_request import keyframes

# The agents that write media prompts: those under `media/`, which
# only `js generate` and the generate tool run.
NAMESPACE = "media"
# The stock writer for each media kind and model family, by its name under
# NAMESPACE: the first row whose kind matches and whose pattern is found in
# the target's last path segment. Music and sound effects go out in
# ElevenLabs's request shape whatever the target, so those kinds have one
# writer each.
WRITERS = [
    ("image", r"h3-image", "h3-image"),
    ("image", r"gpt-image", "gpt-image"),
    ("image", r"^grok-", "grok-image"),
    ("image", r"^gemini-.*image|nano-banana", "gemini-image"),
    ("image", r"^imagen-", "imagen-image"),
    ("video", r"^grok-", "grok-video"),
    ("video", r"hailuo|minimax-h3", "h3-video"),
    ("tts", r"^gpt-.*tts", "gpt-speech"),
    ("music", r"", "elevenlabs-music"),
    ("sfx", r"", "elevenlabs-sfx"),
]


def stock_writer(kind, target):
    name = target.lower().rsplit("/", 1)[-1]
    agent = next((agent for k, pattern, agent in WRITERS if k == kind and re.search(pattern, name)),
                 "media-writer")
    return f"{NAMESPACE}{paths.AGENT_SEP}{agent}"


def media_writer(name):
    """The full id of the writer ``name`` names under NAMESPACE, given by
    its name there (`h3-image`) or whole (`media/h3-image`); a
    ValueError for a name no agent under NAMESPACE has."""
    if full := paths.agent_within(NAMESPACE, name):
        return full
    raise ValueError(f"the writer must be one of the agents under {NAMESPACE}/, and {name!r} is not")


def pictures(a):
    """The input pictures in the order the media model receives them: an edit's base
    image then its references; a video's first and last frame, its references, then
    its keyframes by time."""
    sources = []
    if a.kind == "image":
        sources = ([a.image] if a.image else []) + list(a.ref or [])
    elif a.kind == "video":
        keyed = keyframes(a.keyframe)
        sources = [s for s in (a.first_frame, a.last_frame) if s] + list(a.ref or []) + [path for _, path in keyed]
    return sources


def attachments(a, vision):
    """What the writer is told about each input picture, and the pictures themselves:
    a local image file is attached when the writer's model takes images. A picture
    is known by its place in the order, which each writer names in its own model's
    notation; a mask or markup file by its role."""
    listed, parts = [], []
    entries = [({"picture": n}, f"Picture {n}", source) for n, source in enumerate(pictures(a), 1)]
    entries += [({"role": name}, name, source) for name in ("mask", "markup") if (source := getattr(a, name, None))]
    for key, label, source in entries:
        path = Path(source).expanduser()
        mime = mimetypes.guess_type(path.name)[0] or ""
        attached = vision and mime.startswith("image/") and path.is_file()
        if attached:
            data = jail.named(path).read_bytes()
            fitted = imagefit.fit(data, mime)
            if fitted is not None:
                data, mime = fitted.data, fitted.mime
            parts += [f"{label}: {path.name}", ai.types.messages.FilePart(data=data, media_type=mime)]
        listed.append({**key, "file": str(source), "attached": bool(attached)})
    return listed, parts


def setup(a, values, target):
    name = a.agent or stock_writer(a.kind, target)
    spec = persona.load_agent_prompt_spec(name, paths.agent_roots(), env=False)
    route = generate_route.resolve(url=a.enhance_url, explicit_model=a.enhance_model,
                                   default_model=spec.model or values.get("MODEL"), values=values,
                                   missing="supply --enhance-model or a model in --enhance-url", source=a.source)
    return name, spec, route


def describe(a, values, target):
    name, _, route = setup(a, values, target)
    return {"agent": name, "model": route.model, "provider": route.provider_id, "url": route.base_url}


def enhance(a, target, values):
    ready = setup(a, values, target)
    while True:
        route = ready[2]
        try:
            return _enhance(a, target, values, *ready)
        except Exception as exc:
            if routing.after_failure(route.asks, route.pick, exc) is None:
                raise
            ready = setup(a, values, target)
            now = ready[2]
            msgs.warn(msgs.ROLE_MOVED, role=now.pick.role, passed=now.pick.passed_over(), model=now.model)


def _enhance(a, target, values, name, spec, route):
    options = RunOptions(agent=name, no_env=True, no_agents_md=True, no_tools=True)
    with invocation(options):
        cfg = config.Config(model=route.model, agent_id=name, provider_id=route.provider_id,
                            provider_base_url=route.base_url, settings=values, prompt_roots=paths.agent_roots(),
                            **turn_settings.project(values))
        spec = persona.for_model(spec, cfg)
        system = persona.expand_agent_text(spec.system, cfg, parts=spec.parts)
    brief = {"operation": a.op, "target": target, "prompt": a.prompt}
    for field in ["image", "ref", "mask", "markup", "duration", "aspect_ratio", "size", "resolution",
                  "first_frame", "last_frame", "video", "language", "instructions", "lyrics", "negative_prompt"]:
        value = getattr(a, field)
        if value is not None:
            brief[field] = value
    if a.keyframe:
        brief["keyframe"] = [f"{timestamp}={path}" for timestamp, path in keyframes(a.keyframe)]
    if a.audio is not None:
        brief["audio"] = a.audio
    for field in ["instrumental", "loop"]:
        if getattr(a, field):
            brief[field] = True
    listed, parts = attachments(a, config.vision_enabled_for_model(
        route.model, values, provider_id=route.provider_id, base_url=route.base_url))
    if listed:
        brief["pictures"] = listed
    contract = ("Return only the final media prompt. Preserve quoted text exactly. For speech, return only "
                "delivery instructions; the script is sent separately, verbatim. Lyrics are supplied separately.")
    result = model_client.stream_model(
        model_id=route.model, provider_id=route.provider_id, provider_base_url=route.base_url,
        provider_api_key=route.api_key, provider_headers=model_client.turn_headers(route.headers, cfg),
        messages=[ai.system_message(system + "\n\n" + contract),
                  ai.user_message(json.dumps(brief, ensure_ascii=False), *parts)],
        tools=None, max_output_tokens=spec.max_output_tokens or values.get("OUTPUT_TOKENS_MAX"),
        reasoning_effort=spec.reasoning_effort or route.pick and route.pick.effort or values.get("EFFORT"), on_text=lambda _: None,
        retry_budget=retry.Budget.from_settings(values), stream_limits=retry.StreamLimits.from_settings(values),
        settings=values)
    usage.record(result.usage, model=route.model, provider_id=route.provider_id, seconds=result.elapsed_s)
    if result.finish_reason != "stop" or not result.text.strip():
        raise ValueError(f"prompt writer returned no complete prompt ({result.finish_reason})")
    if a.op == "tts":
        a.instructions = result.text.strip()
    else:
        a.prompt = result.text.strip()
