"""The generate tool: images, video, speech, transcripts, music and sound
effects through `js generate`'s own pipeline (`js.generate_cli`). Each
parameter is one `js generate` option; a call is that command line, parsed
and run as the command runs it, prompt writers (the agents under
`media/`) included."""

from __future__ import annotations

import functools
import json
from pathlib import Path
from typing import Any

from .. import messages as msgs
from .core import Tool, ToolContext
from .descriptions import load_description, load_parameter_description
from .presentation import Presentation

# Each parameter: the `js generate` option it is, its JSON type, and how its
# value goes on the command line: `text` as given, `texts` the option once
# per item, `switch` the bare option
# when true, `flag` the option or its --no- form, `file`/`files` a local
# path resolved against the call's directory (a URL as given), `output` the
# same for a written path, `keyframes` SEC=FILE with FILE resolved, `json`
# one KEY=JSON per key, `writer` a name under media/.
PARAMETERS: dict[str, tuple[str, str, str]] = {
    "prompt": ("--prompt", "string", "text"),
    "model": ("--model", "string", "text"),
    "url": ("--url", "string", "text"),
    "space": ("--space", "string", "text"),
    "api_name": ("--api-name", "string", "text"),
    "params": ("--param-json", "object", "json"),
    "output": ("--output", "string", "output"),
    "format": ("--format", "string", "text"),
    "count": ("--count", "integer", "text"),
    "dry_run": ("--dry-run", "boolean", "switch"),
    "enhance": ("--enhance", "boolean", "switch"),
    "writer": ("--agent", "string", "writer"),
    "enhance_model": ("--enhance-model", "string", "text"),
    "enhance_url": ("--enhance-url", "string", "text"),
    "image": ("--image", "string", "file"),
    "ref": ("--ref", "array", "files"),
    "mask": ("--mask", "string", "file"),
    "markup": ("--markup", "string", "file"),
    "size": ("--size", "string", "text"),
    "quality": ("--quality", "string", "text"),
    "background": ("--background", "string", "text"),
    "aspect_ratio": ("--aspect-ratio", "string", "text"),
    "resolution": ("--resolution", "string", "text"),
    "width": ("--width", "integer", "text"),
    "height": ("--height", "integer", "text"),
    "steps": ("--steps", "integer", "text"),
    "cfg": ("--cfg", "number", "text"),
    "negative_prompt": ("--negative-prompt", "string", "text"),
    "seed": ("--seed", "integer", "text"),
    "sampler": ("--sampler", "string", "text"),
    "scheduler": ("--scheduler", "string", "text"),
    "lora": ("--lora", "array", "texts"),
    "video": ("--video", "string", "file"),
    "first_frame": ("--first-frame", "string", "file"),
    "last_frame": ("--last-frame", "string", "file"),
    "keyframe": ("--keyframe", "array", "keyframes"),
    "audio": ("--audio", "boolean", "flag"),
    "duration": ("--duration", "number", "text"),
    "submit_only": ("--submit-only", "boolean", "switch"),
    "resume": ("--resume", "string", "text"),
    "audio_file": ("--audio-file", "string", "file"),
    "timestamps": ("--timestamps", "boolean", "switch"),
    "diarize": ("--diarize", "boolean", "switch"),
    "list_voices": ("--list-voices", "boolean", "switch"),
    "voice": ("--voice", "string", "text"),
    "instructions": ("--instructions", "string", "text"),
    "language": ("--language", "string", "text"),
    "composition_plan": ("--composition-plan", "string", "file"),
    "lyrics": ("--lyrics", "string", "text"),
    "instrumental": ("--instrumental", "boolean", "switch"),
    "loop": ("--loop", "boolean", "switch"),
}


def _local(value: str, context: ToolContext, *, write: bool = False) -> str:
    if value.startswith(("http://", "https://")):
        return value
    return str(context.resolve_path(value, write=write))


def argv(args: dict[str, Any], context: ToolContext) -> list[str]:
    """The `js generate` command line a call's ``args`` are: `--OPERATION`,
    then each option given, each value attached (`--prompt=TEXT`) so none
    reads as an option."""
    line = [f"--{args['operation']}"] if args.get("operation") else []
    for name, (flag, _type, how) in PARAMETERS.items():
        value = args.get(name)
        if value is None:
            continue
        if how == "switch":
            line += [flag] if value else []
        elif how == "flag":
            line.append(flag if value else "--no-" + flag.removeprefix("--"))
        elif how == "file":
            line.append(f"{flag}={_local(value, context)}")
        elif how == "output":
            line.append(f"{flag}={value if value == '-' else _local(value, context, write=True)}")
        elif how == "files":
            line += [f"{flag}={_local(item, context)}" for item in value]
        elif how == "texts":
            line += [f"{flag}={item}" for item in value]
        elif how == "keyframes":
            for item in value:
                second, _, file = str(item).partition("=")
                line.append(f"{flag}={second}={_local(file, context)}")
        elif how == "json":
            line += [f"{flag}={key}={json.dumps(item)}" for key, item in value.items()]
        elif how == "writer":
            from .. import generate_writer

            line.append(f"{flag}={generate_writer.media_writer(value)}")
        else:
            line.append(f"{flag}={value}")
    return line


def _refuse(_parser: Any, message: str) -> None:
    raise ValueError(message)


@functools.cache
def _parser() -> tuple[Any, dict[str, set[str]]]:
    """`js generate`'s parser, refusing with an error in place of its usage
    and an exit. Its help, whose wording /fset can change, is never shown."""
    from .. import generate_cli

    parser, allowed = generate_cli.parser()
    parser.on_error = _refuse
    return parser, allowed


def _report(done: Any) -> str:
    """The call's result as `js generate` reports it: the preview of a dry
    run, the job id of a submit, the text of a transcript or voice list, or
    each file written; then the cost the provider reported."""
    from .. import generate_cli

    if done.preview is not None:
        return json.dumps(done.preview, indent=2, ensure_ascii=False)
    lines = [f"job {done.job}"] if done.job is not None else []
    if done.data is not None:
        lines.append(done.data.decode("utf-8", "replace"))
    lines += [str(path) for path in done.outputs]
    lines += [cost] if (cost := generate_cli.cost_line(done.cost_ticks)) else []
    return "\n".join(lines)


def _charge(a: Any, ticks: int | None) -> None:
    """Charge a run to the chat, at the cost the provider reported; one it
    reported none for has no price. A Space takes no dollars."""
    from .. import usage

    if a.space or not getattr(a, "route", None):
        return
    usage.record(None, model=a.route.model, provider_id=a.route.provider_id, seconds=a.seconds,
                 cost=None if ticks is None else ticks / 10**10)


def generate(context: ToolContext | None = None, **args: Any) -> str:
    assert context is not None
    from .. import config, generate_cli, generate_http, routing

    try:
        a = generate_cli.read_args(argv(args, context), _parser())
    except Exception as exc:  # noqa: BLE001 - a command line js generate refuses is the call's error
        return f"ERROR: {exc}"
    try:
        # Each output is checked as it is named (`a.writable`), not the
        # directory: under -C a directory holding a read-only `.js/` may not
        # be changed as a whole, and a file beside it may be written.
        a.base, a.say = context.resolve_path("."), lambda _line: None
        a.writable = lambda path: context.resolve_path(path, write=True)
        cfg = context.config
        ran = ((cfg.settings, routing.asks_of(cfg)) if getattr(cfg, "settings", None)
               else config.layered(config.config_files(Path(context.cwd))))
        with context.stoppable(a.network.abort):
            done = generate_cli.run(a, *ran)
        if (done.outputs or done.data is not None) and not a.list_voices:
            _charge(a, done.cost_ticks)
        return _report(done)
    except Exception as exc:  # noqa: BLE001 - any failure of the run is the call's error, as js generate reports it
        error = "cancelled" if a.network.aborted.is_set() else generate_cli.error_line(exc)
        charged = isinstance(exc, generate_http.Charged)
        ticks = exc.ticks if charged else a.cost_ticks
        if ticks is not None:
            _charge(a, ticks)
        # A Charged error names the charge itself.
        cost = "" if charged else generate_cli.cost_line(ticks)
        known = [f"job {a.job} (resume={a.job} fetches it)"] if a.job and not a.submit_only else []
        return "\n".join([f"ERROR: {error}", *known, *([cost] if cost else [])])


def _schema(name: str, kind: str) -> dict[str, Any]:
    schema: dict[str, Any] = {"type": kind, "description": load_parameter_description("generate", name)}
    if kind == "array":
        schema["items"] = {"type": "string"}
    return schema


def tools() -> tuple[Tool, ...]:
    params = {"operation": {"type": "string", "enum": list(msgs.GENERATE_OPERATIONS),
                            "description": load_parameter_description("generate", "operation")}}
    params.update({name: _schema(name, kind) for name, (_flag, kind, _how) in PARAMETERS.items()})
    return (Tool("generate", load_description("generate"), generate, params,
                 presentation=Presentation(key=("operation", "output"), pictures=True, counts="media")),)
