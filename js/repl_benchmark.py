"""Run a benchmark suite with its output in a REPL window.

The benchmark CLI changes cwd and stock context during a suite. A child
process gives a suite those globals without sharing them with the REPL.

The child takes up its parent's run from a payload on its stdin (`_payload`):
what its config is read from, and what the parent holds only in memory. That
is js's home and --isolate, the command line's InvocationSources and
RunOptions, the live settings, the endpoint variables and the jail's
workspace. It goes over stdin, never env or argv, where the child's tools and
`ps` would show the endpoint's key.
"""
from __future__ import annotations

import json
import os
import sys
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from . import (
    child_process,
    cli_options,
    config,
    config_wire,
    fset,
    jail,
    messages as msgs,
    paths,
    persona,
    settings,
    turn_settings,
)
from .screen_scrollback import Scrollback

# The settings whose variables say which endpoint and key a run uses.
_ENDPOINT_SETTINGS = ("API_KEY", "BASE_URL", "EXTRA_HEADERS")


@dataclass(frozen=True)
class Overrides:
    model: str | None = None
    reasoning: str | None = None
    maxout: int | None = None


def _payload(agent: str, cfg: config.Config, directories: tuple[Path, ...],
             sources: config.InvocationSources, options: cli_options.RunOptions,
             overrides: Overrides, live: dict, env: dict[str, str], save_session: bool) -> bytes:
    """The run as JSON for a child whose environment is ``env``. The endpoint
    variables are popped from ``env``, so they reach the child only here. Of
    the live settings go BENCH_FRESH_DIR and, under a jail, every JAIL_ one:
    the child enters a jail of its own at the same DIR with the same
    `/jail add` binds."""
    names = [name for key in _ENDPOINT_SETTINGS for name in settings.env_names_for(settings.SPEC_BY_KEY[key])]
    active = jail.active()
    keys = ["BENCH_FRESH_DIR"]
    if active is not None:
        keys.extend(spec.key for spec in settings.REGISTRY if spec.key.startswith("JAIL_"))
    return json.dumps({
        "home": str(paths.home()),
        "isolate": paths.isolate_override(),
        "sources": config_wire.encode_value(asdict(sources), "sources"),
        "options": config_wire.encode_value(asdict(replace(options, agent=agent)), "options"),
        "live": config_wire.encode_value({key: settings.knob(live, key) for key in keys}, "live"),
        "endpoint_env": {name: env.pop(name) for name in names if name in env},
        "workspace": None if active is None else jail.child_workspace(active),
        "agent": agent,
        "project": str(cfg.project_dir),
        "roots": [str(root) for root in persona.config_roots(cfg)],
        "directories": [str(directory) for directory in directories],
        "overrides": asdict(overrides),
        "save_session": save_session,
    }).encode()


async def run(agent: str, cfg: config.Config, directories: tuple[Path, ...],
              sources: config.InvocationSources, options: cli_options.RunOptions,
              overrides: Overrides, live: dict, cwd: Path, scrollback: Scrollback, *, save_session: bool) -> int:
    """Run the suite in a child process, its output in `scrollback`; it saves
    its chats when `save_session`, as the REPL that starts it does."""
    env = dict(os.environ)
    env.pop("JS_SESSION", None)
    payload = _payload(agent, cfg, directories, sources, options, overrides, live, env, save_session)
    code = await child_process.run("js.repl_benchmark", cwd=cwd, env=env, write=scrollback.append, stdin=payload)
    scrollback.flush()
    return code


def _work(payload: dict) -> int:
    """Take up a `_payload` in the child and run the suite: the endpoint
    variables, js's home, --isolate and the invocation's sources become this
    process's, the live settings lie over the config it reads itself."""
    from . import bench, runtime, session_catalog

    os.environ.update(payload["endpoint_env"])
    os.environ["JS_MODE"] = "bench"
    os.environ["JS_HOME"] = payload["home"]
    paths.configure_home()
    paths.configure_isolate(payload["isolate"])
    sources = config.InvocationSources(**config_wire.decode_value(payload["sources"]))
    config.set_invocation(sources)
    cwd = Path.cwd()
    command = ["js", "--bench", payload["agent"]]
    with cli_options.invocation(cli_options.RunOptions(**config_wire.decode_value(payload["options"]))):
        try:
            cfg = config.from_env(save_session=False, agent_id=payload["agent"], sources=sources,
                                  cwd=Path(payload["project"]),
                                  prompt_roots=tuple(map(Path, payload["roots"])),
                                  prompts_dir=tuple(map(Path, payload["directories"])))
            live = {**cfg.settings, **config_wire.decode_value(payload["live"])}
            cfg = replace(cfg, settings=live, **turn_settings.project(live, fallback=cfg))
            fset.bind_settings(live)
            if (workspace := payload["workspace"]) is not None:
                bound, hidden = settings.knob(live, "JAIL_BIND"), settings.knob(live, "JAIL_HIDE")
                active = jail.enter(workspace["root"], setting=bound, hide=hidden,
                                    added=jail.parse_binds(workspace["added"]))
                active.confine(cwd, setting=bound, hide=cfg.jail_hide)
                command.extend(("-C", str(active.root)))
            runtime.T.STOCK_CONTEXT.cwd = cwd
        except (OSError, ValueError, jail.JailError) as exc:
            msgs.warn(msgs.FAILED, error=exc)
            return 2
        session_catalog.session_leases.start = {"mode": "bench", "command": command}
        return bench.run_bench(payload["agent"], sources=sources, quiet=False, stats_json=None, stats_csv=None,
                               save_session=payload["save_session"], prepared=cfg, **payload["overrides"])


if __name__ == "__main__":
    sys.exit(_work(json.load(sys.stdin)))
