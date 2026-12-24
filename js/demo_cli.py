"""`js demo [GROUP ...] [--output FILE] [--width N] [--theme NAME]`: the
demo (`js.demo`) printed, under the settings and /fset entries a run
started here loads. On a terminal it keeps its colours; anywhere else it is
plain text, unless `--output` names where it goes, which always keeps them."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from . import config, fset, messages as msgs, settings

# The demo's groups, in order (`js.demo.GROUPS`), and the word for all of
# them: here, since `js.demo` loads the whole screen.
GROUPS = ("conversation", "tools", "notices", "chrome", "colors")
ALL = "all"


def parser() -> argparse.ArgumentParser:
    p = msgs.ArgumentParser(prog="js demo", allow_abbrev=False, description=msgs.COMMAND_DEMO.words())
    groups = ", ".join(GROUPS)
    p.add_argument("groups", nargs="*", metavar="GROUP", help=msgs.DEMO_OPT_GROUPS.words(groups=groups))
    p.add_argument("-o", "--output", metavar="FILE", help=msgs.DEMO_OPT_OUTPUT.words())
    p.add_argument("--width", type=int, metavar="N", help=msgs.DEMO_OPT_WIDTH.words())
    p.add_argument("--theme", metavar="NAME", help=msgs.DEMO_OPT_THEME.words())
    p.add_argument("--extra", dest="extras", action="append", default=[], metavar="KEY=VALUE",
                   help=msgs.OPT_EXTRA.words())
    return p


def main(argv: list[str]) -> int:
    p = parser()
    args = p.parse_args(argv)
    from . import demo

    groups, refused = demo.parse_groups(args.groups)
    if refused is not None:
        p.error(refused)
    if args.width is not None:
        # The terminal width every drawing reads (`text_layout.terminal_width`).
        os.environ["COLUMNS"] = str(max(20, args.width))
    config.set_invocation(config.InvocationSources(extras=tuple(args.extras)))
    try:
        live = config.run_settings()
    except (ValueError, OSError) as exc:
        msgs.warn(msgs.FAILED, error=exc)
        return 2
    fset.bind_settings(live)
    msgs.set_banner(str(settings.knob(live, "BANNER")))
    if args.theme is not None:
        error = fset.set_entry(fset.THEME, args.theme)
        if error is not None:
            msgs.warn(msgs.FAILED, error=error)
            return 2
    text, _stage = demo.render(groups, live)
    if args.output is None:
        sys.stdout.write(msgs.for_stream(text))
    elif args.output == "-":
        sys.stdout.write(text)
    else:
        try:
            path = Path(args.output).expanduser()
            path.write_text(text, encoding="utf-8")
        except (OSError, RuntimeError, ValueError) as exc:
            msgs.warn(msgs.FAILED, error=f"{args.output}: {exc}")
            return 2
        msgs.say(msgs.DEMO_WROTE, file=sys.stderr, path=path, lines=text.count("\n"))
    sys.stdout.flush()
    return 0
