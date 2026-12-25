"""Standalone command line for media generation."""
from __future__ import annotations

import argparse
import contextlib
import json
import math
import shutil
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

import httpx2

from . import (
    config,
    generate_files,
    generate_http,
    generate_request,
    generate_route,
    generate_space,
    media_preview,
    messages as msgs,
    model_roles,
    routing,
    settings,
)

KINDS = dict(t2i="image", i2i="image", t2v="video", i2v="video", r2v="video",
             v2v="video", tts="tts", stt="stt", music="music", sfx="sfx")
KINDS["extend-video"] = "video"
VIDEO = {op for op, kind in KINDS.items() if kind == "video"}
IMAGES = {"t2i", "i2i"}


def parser():
    p = msgs.ArgumentParser(prog="js generate", allow_abbrev=False,
                                description=msgs.GENERATE_DESCRIPTION.words())
    ops = p.add_mutually_exclusive_group()
    for op in KINDS:
        ops.add_argument("--" + op, dest="op", action="store_const", const=op, help=msgs.GENERATE_OPERATIONS[op].words())
    route = p.add_argument_group("model and endpoint")
    route.add_argument("-m", "--model", help=msgs.GENERATE_MODEL.words())
    route.add_argument("-u", "--url", help=msgs.GENERATE_URL.words())
    route.add_argument("--space", help=msgs.GENERATE_SPACE.words())
    route.add_argument("--api-name", help=msgs.GENERATE_API_NAME.words())
    route.add_argument("--param-json", action="append", default=[], metavar="KEY=JSON",
                       help=msgs.GENERATE_PARAM_JSON.words())
    prompt = p.add_mutually_exclusive_group()
    prompt.add_argument("-p", "--prompt", help=msgs.GENERATE_PROMPT.words())
    prompt.add_argument("--prompt-file", type=Path)
    p.add_argument("-o", "--output", metavar="PATH", help=msgs.GENERATE_OUTPUT.words())
    p.add_argument("--format", help=msgs.GENERATE_FORMAT.words())
    p.add_argument("--dry-run", action="store_true", help=msgs.GENERATE_DRY_RUN.words())
    writer = p.add_argument_group("optional prompt writer")
    writer.add_argument("--enhance", action="store_true")
    writer.add_argument("-a", "--agent", help=msgs.GENERATE_AGENT.words())
    writer.add_argument("--enhance-model", help=msgs.GENERATE_ENHANCE_MODEL.words())
    writer.add_argument("--enhance-url", help=msgs.GENERATE_ENHANCE_URL.words())
    allowed = {}
    def option(group, ops, *flags, **kwargs):
        item = group.add_argument(*flags, **kwargs)
        allowed[item.dest] = ops
    img = p.add_argument_group("images and frames")
    option(img, {"i2i"}, "--image", metavar="PATH", help=msgs.GENERATE_IMAGE.words())
    option(img, {"i2i", "r2v", "i2v"}, "--ref", action="append", metavar="PATH", help=msgs.GENERATE_REF.words())
    option(img, {"i2i"}, "--mask", metavar="PATH")
    option(img, {"i2i"}, "--markup", metavar="PATH")
    option(img, IMAGES, "-n", "--count", type=int)
    for flag in ["--size", "--quality", "--background"]:
        option(img, IMAGES, flag)
    for flag in ["--aspect-ratio", "--resolution"]:
        option(img, IMAGES | VIDEO, flag)
    vid = p.add_argument_group("video jobs")
    option(vid, {"v2v", "extend-video"}, "--video", metavar="PATH")
    for flag in ["--first-frame", "--last-frame"]:
        option(vid, {"i2v", "r2v"}, flag, metavar="PATH")
    option(vid, {"i2v", "r2v"}, "--keyframe", action="append", metavar="SEC=FILE")
    option(vid, VIDEO, "--audio", action=argparse.BooleanOptionalAction, default=None)
    option(vid, VIDEO | {"music", "sfx"}, "--duration", type=float, metavar="SEC")
    option(vid, VIDEO | IMAGES | {"music"}, "--submit-only", action="store_true", help=msgs.GENERATE_SUBMIT_ONLY.words())
    option(vid, VIDEO | IMAGES | {"music"}, "--resume", metavar="ID", help=msgs.GENERATE_RESUME.words())
    diffusion = p.add_argument_group("diffusion sampling")
    option(diffusion, IMAGES | VIDEO, "-W", "--width", type=int, help=msgs.GENERATE_WIDTH.words())
    option(diffusion, IMAGES | VIDEO, "-H", "--height", type=int, help=msgs.GENERATE_HEIGHT.words())
    option(diffusion, IMAGES | VIDEO, "--steps", type=int, metavar="N", help=msgs.GENERATE_STEPS.words())
    option(diffusion, IMAGES | VIDEO, "--cfg", "--guidance-scale", type=float, metavar="SCALE",
           help=msgs.GENERATE_CFG.words())
    option(diffusion, IMAGES | VIDEO, "--negative-prompt", metavar="TEXT", help=msgs.GENERATE_NEGATIVE_PROMPT.words())
    option(diffusion, IMAGES | VIDEO, "-s", "--seed", type=int, help=msgs.GENERATE_SEED.words())
    option(diffusion, IMAGES | VIDEO, "--sampler", help=msgs.GENERATE_SAMPLER.words())
    option(diffusion, IMAGES | VIDEO, "--scheduler", help=msgs.GENERATE_SCHEDULER.words())
    option(diffusion, IMAGES | VIDEO, "--lora", action="append", metavar="NAME[=WEIGHT]",
           help=msgs.GENERATE_LORA.words())
    snd = p.add_argument_group("speech, music and effects")
    for flag in ["--audio-file", "--timestamps", "--diarize"]:
        option(snd, {"stt"}, flag, **({"metavar": "PATH"} if flag == "--audio-file" else {"action": "store_true"}))
    option(snd, {"tts"}, "--list-voices", action="store_true")
    option(snd, {"tts"}, "--voice")
    option(snd, {"tts"}, "--instructions")
    option(snd, {"tts", "stt"}, "--language")
    option(snd, {"music"}, "--composition-plan", type=Path)
    option(snd, {"music"}, "--lyrics")
    option(snd, {"music"}, "--instrumental", action="store_true")
    option(snd, {"sfx"}, "--loop", action="store_true")
    return p, allowed


def _stderr(line):
    print(line, file=sys.stderr, flush=True)


def read_args(argv, p=None):
    """``argv`` parsed and checked as `js generate` takes it, with what a run
    fills in: ``base`` (relative outputs are made in it), ``writable`` (the
    path to write an output at, raising when it may not be written: the
    generate tool's jail check), ``say`` (where a job's id is reported while
    it runs), ``job``, ``cost_ticks``, ``source`` (who names its models, as
    `routing.Ask.source`), ``made`` (the endpoint made or is making what was
    asked, so asking again would pay twice) and ``network``
    (`generate_http.Network`, whose `abort` stops the run). ``p`` is
    `parser()`'s pair, for the generate tool, which sets its parser's on_error."""
    source = "generate tool" if p else routing.MODEL_FLAG
    p, allowed = p or parser()
    a = p.parse_args(argv)
    a.source = source
    a.base, a.say, a.job, a.cost_ticks, a.made = Path(), _stderr, None, None, False
    a.writable = lambda path: path
    a.network = generate_http.Network()
    if not a.op:
        if a.list_voices:
            a.op = "tts"
        elif a.resume:
            a.op = "t2v"
        else:
            p.error("choose an operation such as --t2i or --t2v")
    a.kind = KINDS[a.op]
    for dest, ops in allowed.items():
        value = getattr(a, dest)
        if value is not None and value is not False and a.op not in ops:
            p.error(f"--{dest.replace('_', '-')} does not apply to --{a.op}")
    if a.audio is False and a.op not in VIDEO:
        p.error("--no-audio requires a video operation")
    if a.count is not None and a.count < 1:
        p.error("--count must be positive")
    if a.duration is not None and (not math.isfinite(a.duration) or a.duration <= 0):
        p.error("--duration must be a positive number")
    if (a.width is None) != (a.height is None) or (a.width is not None and min(a.width, a.height) < 1):
        p.error("-W and -H go together, each a positive number of pixels")
    if a.width is not None and a.size:
        p.error("-W/-H and --size both set the size; pass one")
    if a.steps is not None and a.steps < 1:
        p.error("--steps must be positive")
    if a.cfg is not None and not math.isfinite(a.cfg):
        p.error("--cfg must be a number")
    a.enhance = bool(a.enhance or a.enhance_url or a.enhance_model or a.agent)
    a.params = {}
    for raw in a.param_json:
        key, sep, value = raw.partition("=")
        if not key or not sep or key in a.params:
            p.error(f"expected a unique KEY=JSON for --param-json: {key!r}")
        a.params[key] = json.loads(value)
    if "n" in a.params and a.kind == "image":
        n = a.params.pop("n")
        if a.count is not None or type(n) is not int or n < 1:
            p.error("image count needs one positive integer from --count or --param-json n=...")
        a.count = n
    passive = a.resume or a.list_voices
    passive_options = {"resume", "list_voices"}
    if a.resume and not a.list_voices and a.kind == "image":
        passive_options.add("count")
    if passive and (a.enhance or a.prompt is not None or a.prompt_file or a.params or
                    any(getattr(a, k) is not None and getattr(a, k) is not False
                        for k in allowed if k not in passive_options)):
        p.error("resume and voice listings take routing and output options, with --count for Space image resumes")
    if a.prompt_file:
        a.prompt = a.prompt_file.read_bytes().decode()
    elif a.prompt == "-":
        a.prompt = sys.stdin.read()
    if a.op == "stt" and (a.prompt is not None or a.enhance):
        p.error("--stt uses --audio-file")
    if not passive:
        if not (a.prompt or "").strip() and a.op != "stt" and not (a.lyrics or a.composition_plan):
            p.error("supply -p TEXT, -p - or --prompt-file")
        required = {"i2i": (a.image or a.ref, "--image or --ref"), "i2v": (a.first_frame, "--first-frame"),
                    "r2v": (a.ref, "--ref"), "stt": (a.audio_file, "--audio-file"),
                    "v2v": (a.video, "--video"), "extend-video": (a.video, "--video")}
        if a.op in required and not required[a.op][0]:
            p.error(f"--{a.op} needs {required[a.op][1]}")
    return a


def media_route(a, values):
    key = a.kind.upper() + "_MODEL"
    return generate_route.resolve(url=a.url, explicit_model=a.model, default_model=values.get(key),
                                  values=values, missing=f"set JS_{key} or pass -m MODEL", media=True, source=a.source)


def _asked(client, endpoint, req, a, values):
    """What ``endpoint`` makes of ``req``. A request that fails is judged like
    a chat's (`provider_errors.judge`): sent again, or, when the media model
    is a role's, sent to the role's next model."""
    retries = 0
    while True:
        try:
            if model_roles.limited and a.route is not None:  # by the chat, when a tool call runs this
                from . import provider_errors

                provider_errors.refuse_limited(a.route.provider_id, a.route.base_url, a.route.model)
            req, began = req or endpoint.prepare(a), time.perf_counter()
            try:
                return endpoint.execute(client, req, a)
            finally:
                a.seconds = time.perf_counter() - began
        except Exception as exc:
            # An OSError is a picture or a file here, whichever model is asked.
            if (a.made or a.resume or a.network.aborted.is_set()
                    or isinstance(exc, (generate_http.Charged, OSError))):
                raise
            # The chat side of js, which a run that goes well never loads.
            from . import provider_errors, retry

            route = a.route or routing.ModelRoute("hf.space/" + a.space, None, None, None)
            provider_errors.judge(exc, provider_id=route.provider_id, base_url=route.base_url, model_id=route.model)
            budget = retry.Budget.from_settings(values)
            if (delay := retry.next_delay(exc, retries, budget)) is not None:
                retries += 1
                retry.announce(retries, budget, delay, exc)
                a.network.aborted.wait(delay)
                continue
            if routing.after_failure(route.asks, route.pick, exc) is None:
                raise
            a.route, req, retries = media_route(a, values), None, 0
            model_roles.say_moved(route.pick, a.route)


def error_line(exc):
    """A failed run's error as it is reported: a judged request's model, the
    server's words and what js did about it, else what the error says."""
    if getattr(exc, "verdict", None) is None:
        return str(exc)
    from . import network_display

    return msgs.words_of(network_display.error_text(exc))


@dataclass
class Generated:
    """What a run made: the files it wrote, the artifact for stdout (`-o -`),
    the job id of a --submit-only run, the --dry-run preview, and the cost
    the provider reported, in ticks (None when it reported none)."""
    outputs: list[Path] = field(default_factory=list)
    data: bytes | None = None
    job: str | None = None
    preview: dict | None = None
    cost_ticks: int | None = None


def run(a, values=None):
    """Run ``a`` (`read_args`) on settings ``values`` (default the
    invocation's). ``a.fmt`` becomes the output's format and ``a.route`` the
    media model's route (none for a Space). A run that fails leaves the cost
    the provider reported in ``a.cost_ticks``."""
    if values is None:
        values = config.run_settings(sources=config.InvocationSources())
    model = a.model or values.get(a.kind.upper() + "_MODEL") or ""
    if not a.space and not a.url and model.startswith("hf.space/"):
        a.space = model.removeprefix("hf.space/")
    if a.api_name and not a.space:
        raise ValueError("--api-name requires a Space")
    if a.space and (a.url or (a.model and a.model != "hf.space/" + a.space)):
        raise ValueError("--space selects the media model and endpoint")
    if a.submit_only and not (a.space or a.kind == "video"):
        raise ValueError("--submit-only requires a Space or video endpoint")
    if a.submit_only and (a.output or a.format):
        raise ValueError("select output options when retrieving the job with --resume")
    if a.resume and a.kind == "music" and not a.space:
        raise ValueError("music job retrieval requires --space")
    if (a.space or "").lower() == generate_space.MUSIC3_SPACE and a.kind == "music" and not a.format and (not a.output or str(a.output) == "-"):
        a.format = "wav"
    a.fmt, outputs = generate_files.destinations(a)
    if a.space:
        a.route = None
        endpoint, target = generate_space, "hf.space/" + a.space
    else:
        a.route = media_route(a, values)
        endpoint, target = generate_request, a.route.model
    req = endpoint.prepare(a)
    if a.enhance:
        # The writer brings the chat side of js with it; a run without one never loads that.
        from . import generate_writer
    if a.dry_run:
        preview = {"model": target, **req.preview(), "outputs": [str(p) for p in outputs]}
        if a.enhance:
            preview["writer"] = generate_writer.describe(a, values, target)
        return Generated(preview=preview)
    if a.enhance:
        generate_writer.enhance(a, target, values)
        req = endpoint.prepare(a)
    with contextlib.closing(a.network), a.network.client(timeout=httpx2.Timeout(600, connect=15)) as client:
        results = _asked(client, endpoint, req, a, values)
    if a.submit_only:
        return Generated(job=a.job, cost_ticks=a.cost_ticks)
    data = generate_files.save(outputs, results, a)
    return Generated(outputs=[] if data is not None else outputs, data=data, cost_ticks=a.cost_ticks)


def cost_line(ticks):
    """How a run reports the cost the provider reported, "" for none."""
    return "" if ticks is None else f"cost {generate_http.dollars(ticks)}"


def report_cost(a):
    """Print the cost the provider reported for this run, if it reported one."""
    if a is not None and (line := cost_line(a.cost_ticks)):
        _stderr(line)


def show_picture(path, values):
    """Draw the image or video at ``path`` on the terminal stdout is, the
    way GENERATE_PREVIEW picks (`media_preview`), as wide as the terminal and
    at most GENERATE_PREVIEW_ROWS_MAX rows tall."""
    drawn = media_preview.way(settings.knob(values, "GENERATE_PREVIEW"))
    if drawn is None or not sys.stdout.isatty():
        return
    rows = settings.knob(values, "GENERATE_PREVIEW_ROWS_MAX")
    rows = rows if isinstance(rows, int) and rows > 0 else settings.default_value("GENERATE_PREVIEW_ROWS_MAX")

    def write(text):
        sys.stdout.write(text)
        sys.stdout.flush()

    media_preview.show(str(path), shutil.get_terminal_size().columns - 1, rows, drawn, write)


def main(argv):
    a = None
    try:
        a = read_args(argv)
        values = config.run_settings(sources=config.InvocationSources())
        done = run(a, values)
    except KeyboardInterrupt:
        report_cost(a)
        return 130
    except generate_http.Charged as exc:
        for line in str(exc).splitlines():
            print(f"js generate: {line}", file=sys.stderr)
        return 1
    except Exception as exc:
        report_cost(a)
        print(f"js generate: {error_line(exc)}", file=sys.stderr)
        return 1
    if done.preview is not None:
        print(json.dumps(done.preview, indent=2, ensure_ascii=False))
        return 0
    if done.job is not None:
        print(done.job, flush=True)
    if done.data is not None:
        sys.stdout.buffer.write(done.data)
    for path in done.outputs:
        print(path, flush=True)
        show_picture(path, values)
    report_cost(a)
    return 0
