"""`js web`: js in the browser (`js.web`), on this machine alone or, with
--lan, for the home network."""

from __future__ import annotations

import argparse
import contextlib
import errno
import signal
import sys
from pathlib import Path

from . import messages as msgs


def parser() -> argparse.ArgumentParser:
    p = msgs.ArgumentParser(prog="js web", description=msgs.WEB_DESCRIPTION.words())
    p.add_argument("--lan", action="store_true", help=msgs.WEB_OPT_LAN.words())
    return p


def main(argv: list[str]) -> int:
    args = parser().parse_args(argv)
    from . import settings, web

    port = settings.live_value("WEB_PORT")
    for number in (signal.SIGTERM, signal.SIGHUP):
        if signal.getsignal(number) is signal.SIG_DFL:  # `nohup` has SIGHUP ignored
            signal.signal(number, lambda number, _frame: sys.exit(128 + number))
    with contextlib.ExitStack() as ending:
        # The port first: a js web that cannot have it starts no js.
        try:
            server = web.Server(port, lan=args.lan)
        except (OSError, OverflowError) as exc:
            taken = getattr(exc, "errno", None) == errno.EADDRINUSE
            msgs.warn(msgs.WEB_PORT_TAKEN if taken else msgs.WEB_NO_PORT, port=port, error=exc)
            return 1
        ending.callback(server.server_close)
        relay = server.relay = web.Relay(Path.cwd())
        ending.callback(relay.stop)
        port = server.server_port
        if args.lan:
            number = web.address()
            for host in (web.names()[0], *([number] if number else [])):
                msgs.say(msgs.WEB_ADDRESS, url=f"http://{host}:{port}/")
            msgs.say(msgs.WEB_LAN_OPEN, flush=True)
        else:
            msgs.say(msgs.WEB_ADDRESS, url=f"http://localhost:{port}/", flush=True)
        with contextlib.suppress(KeyboardInterrupt):
            server.serve_forever()
    return 0
