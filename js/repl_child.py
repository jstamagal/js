"""Start a run from the REPL in a js of its own: a command that starts one
(`js bench`, `js commit`, `js expand`), or a window's benchmark suite.

A run changes the cwd, the stock context and the environment of its process,
so it gets one that the REPL does not share. It runs with what the open chat
has at that moment (`config.OpenChat`): its model, endpoint, key, effort and
live settings. That goes over the child's stdin, never env or argv, where the
child's tools and `ps` would show the key.
"""
from __future__ import annotations

import os
import pickle
import sys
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


# What this process read from its stdin; None in a js not started from a REPL.
handed: bytes | None = None


async def run(what: list[str] | Suite, turn: config.Config, *, cwd: Path, write: Callable[[str], object]) -> int:
    """Run ``what``, the words after `js` or a suite, in ``cwd`` from the chat
    whose next turn runs with ``turn``; its exit status."""
    env = child_process.environment()
    names = [name for key in _ENDPOINT_SETTINGS for name in settings.env_names_for(settings.SPEC_BY_KEY[key])]
    endpoint = {name: env.pop(name) for name in names if name in env}
    argv, suite = ([], what) if isinstance(what, Suite) else (what, None)
    return await child_process.run(__name__, *argv, cwd=cwd, env=env, write=write,
                                   stdin=pickle.dumps((_open_chat(turn), endpoint, suite)))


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
    global handed
    handed = sys.stdin.buffer.read()
    chat, endpoint, suite = pickle.loads(handed)
    os.environ.update(endpoint)
    sources = config.InvocationSources(chat=chat)
    config.set_invocation(sources)
    if suite is None:
        from . import cli

        return cli.main(argv)
    paths.configure_home()
    paths.configure_isolate(chat.isolate)
    return _suite(suite, sources)


if __name__ == "__main__":
    # The module `cli` finds the chat in, not this one, which is `__main__`.
    from js import repl_child

    sys.exit(repl_child.main(sys.argv[1:]))
