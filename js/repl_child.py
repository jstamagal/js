"""Run a shell command typed in the REPL (`js bench`, `js schedule`), or a
window's benchmark suite, in a js of its own.

It changes the cwd, the stock context and the environment of its process, so
it gets one that the REPL does not share. One that answers for the open chat
runs with what that has at the moment (`config.OpenChat`): its model,
endpoint, key, effort and live settings. That goes over the child's stdin,
never env or argv, where the child's tools and `ps` would show the key.

The stdin then stays open, and ends when the REPL does, however it ends: the
child stops itself and all it started.
"""
from __future__ import annotations

import contextlib
import os
import pickle
import signal
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from . import (
    child_process,
    cli_options,
    config,
    jail,
    login_defaults,
    messages as msgs,
    paths,
    routing,
    settings,
)
from .capped_process import descendants

# The settings whose variables say which endpoint and key a run uses.
_ENDPOINT_SETTINGS = ("API_KEY", "BASE_URL", "EXTRA_HEADERS")


@dataclass(frozen=True)
class Suite:
    """A window's benchmark suite: its agent, the agent's own directories and
    those its prompts are read from, where the REPL started, and whether it
    saves its chats."""

    agent: str
    directories: tuple[Path, ...]
    roots: tuple[Path, ...]
    project: Path
    options: cli_options.RunOptions
    save_session: bool


def _open_chat(turn: config.Config) -> config.OpenChat:
    """The chat whose next turn runs with ``turn``, in the js it is open in."""
    started, active = config.invocation(), jail.active()
    return config.OpenChat(
        asks=routing.asks_of(turn), settings=turn.settings, layer=login_defaults.chat_layer(turn),
        presets=started.presets, ignore_local_config=started.ignore_local_config,
        ignore_global_config=started.ignore_global_config, isolate=paths.isolate_override(),
        jail=None if active is None else (str(active.root), tuple(bind.spec() for bind in active.added)))


def command(argv: list[str]) -> list[str]:
    """The program that runs ``js`` with ``argv`` on the `handed` chat."""
    return [sys.executable, "-P", "-m", __name__, *argv]


# How long a command has to end by itself once its REPL is gone: longer than a
# --loop gives its run (`loop_controller._stop_child`).
_END_S = 6
_LENGTH_BYTES = 8

# What this process read from its stdin; None in a js not started from a REPL.
handed: bytes | None = None


async def run(what: list[str] | Suite, turn: config.Config | None, *, cwd: Path,
              write: Callable[[str], object]) -> int:
    """Run ``what``, the words after `js` or a suite, in ``cwd`` from the chat
    whose next turn runs with ``turn``, or from none; its exit status."""
    env = child_process.environment()
    names = [name for key in _ENDPOINT_SETTINGS for name in settings.env_names_for(settings.SPEC_BY_KEY[key])]
    endpoint = {name: env.pop(name) for name in names if name in env}
    argv, suite = ([], what) if isinstance(what, Suite) else (what, None)
    data = pickle.dumps((None if turn is None else _open_chat(turn), endpoint, suite))
    return await child_process.run(__name__, *argv, cwd=cwd, env=env, write=write,
                                   stdin=len(data).to_bytes(_LENGTH_BYTES) + data)


def _read(size: int) -> bytes:
    """``size`` bytes of stdin, which need not end after them."""
    data = b""
    while len(data) < size:
        if not (piece := os.read(0, size - len(data))):
            sys.exit(1)  # the REPL ended first
        data += piece
    return data


def _end_with_repl() -> None:
    """Have this process end when its stdin does, and read nothing from it."""
    lifeline = os.dup(0)
    with open(os.devnull, "rb") as nothing:
        os.dup2(nothing.fileno(), 0)

    def watch() -> None:
        os.read(lifeline, 1)
        children = {pid for pid, _ in descendants(os.getpid())}
        os.killpg(0, signal.SIGINT)
        time.sleep(_END_S)
        for pid in children | {pid for pid, _ in descendants(os.getpid())}:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
        os.killpg(0, signal.SIGKILL)

    threading.Thread(target=watch, daemon=True).start()


def _suite(suite: Suite, sources: config.InvocationSources) -> int:
    """Run a window's suite, in a jail of its own at the REPL's when that is in one."""
    from . import bench, runtime, session_catalog

    os.environ["JS_MODE"] = "bench"
    cwd = Path.cwd()
    command = ["js", "bench", suite.agent]
    with cli_options.invocation(suite.options):
        try:
            cfg = config.from_env(save_session=False, agent_id=suite.agent, sources=sources, cwd=suite.project,
                                  prompt_roots=suite.roots, prompts_dir=suite.directories)
            if sources.chat.jail is not None:
                root, binds = sources.chat.jail
                active = jail.enter(root, setting=cfg.jail_bind, hide=cfg.jail_hide, added=jail.parse_binds(binds))
                active.confine(cwd, setting=cfg.jail_bind, hide=cfg.jail_hide)
                command.extend(("-C", str(active.root)))
            runtime.T.STOCK_CONTEXT.cwd = cwd
        except (OSError, ValueError, jail.JailError) as exc:
            msgs.warn(msgs.FAILED, error=exc)
            return 2
        session_catalog.session_leases.start = {"mode": "bench", "command": command}
        return bench.run_bench(suite.agent, model=None, reasoning=None, maxout=None, sources=sources, quiet=False,
                               stats_json=None, stats_csv=None, save_session=suite.save_session, prepared=cfg)


def main(argv: list[str]) -> int:
    from . import cli, loop_controller

    global handed
    size = _read(_LENGTH_BYTES)
    data = _read(int.from_bytes(size))
    handed = size + data
    if not loop_controller.is_child():
        _end_with_repl()
    chat, endpoint, suite = pickle.loads(data)
    os.environ.update(endpoint)
    sources = config.InvocationSources(chat=chat)
    config.set_invocation(sources)
    if suite is None:
        return cli.main(argv)
    paths.configure_home()
    paths.configure_isolate(chat.isolate)
    return _suite(suite, sources)


if __name__ == "__main__":
    # The module `cli` finds the chat in, not this one, which is `__main__`.
    from js import repl_child

    sys.exit(repl_child.main(sys.argv[1:]))
