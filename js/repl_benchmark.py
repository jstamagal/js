"""Run a benchmark suite with its output in a REPL window.

The benchmark CLI changes cwd and stock context during a suite. A child
process gives a suite those globals without sharing them with the REPL.
"""
from __future__ import annotations

import asyncio
import codecs
import contextlib
import json
import os
import signal
import sys
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from . import (
    cli_options,
    config,
    fset,
    jail,
    messages as msgs,
    paths,
    persona,
    settings,
    turn_settings,
)
from .capped_process import descendants
from .screen_scrollback import Scrollback


@dataclass(frozen=True)
class Overrides:
    model: str | None = None
    reasoning: str | None = None
    maxout: int | None = None


def _payload(agent: str, cfg: config.Config, directories: tuple[Path, ...],
             sources: config.InvocationSources, options: cli_options.RunOptions,
             overrides: Overrides, live: dict, env: dict[str, str], save_session: bool) -> bytes:
    active = jail.active()
    keys = [name for key in ("API_KEY", "BASE_URL", "EXTRA_HEADERS")
            for name in settings.env_names_for(settings.SPEC_BY_KEY[key])]
    endpoint_env = {key: env.pop(key) for key in keys if key in env}
    workspace = None if active is None else {
        "root": str(active.root), "added": [bind.spec() for bind in active.added],
    }
    live_keys = ["BENCH_FRESH_DIR"]
    if workspace is not None:
        live_keys.extend(spec.key for spec in settings.REGISTRY if spec.key.startswith("JAIL_"))
    options = replace(options, agent=agent)
    return json.dumps({
        "agent": agent,
        "project": str(cfg.project_dir),
        "roots": [str(root) for root in persona.config_roots(cfg)],
        "directories": [str(directory) for directory in directories],
        "sources": asdict(sources),
        "options": asdict(options),
        "overrides": asdict(overrides),
        "save_session": save_session,
        "live": {key: settings.knob(live, key) for key in live_keys},
        "workspace": workspace,
        "endpoint_env": endpoint_env,
        "isolate": paths.isolate_override(),
    }).encode()


async def run(agent: str, cfg: config.Config, directories: tuple[Path, ...],
              sources: config.InvocationSources, options: cli_options.RunOptions,
              overrides: Overrides, live: dict, cwd: Path, scrollback: Scrollback, *, save_session: bool) -> int:
    """Run the suite in a child process, its output in `scrollback`; it saves
    its chats when `save_session`, as the REPL that starts it does."""
    env = dict(os.environ)
    env.pop("JS_SESSION", None)
    payload = _payload(agent, cfg, directories, sources, options, overrides, live, env, save_session)
    launch = asyncio.create_task(asyncio.create_subprocess_exec(
        sys.executable, "-I", "-u", "-m", "js.repl_benchmark", cwd=cwd, env=env, start_new_session=True,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
    ))
    try:
        process = await asyncio.shield(launch)
    except asyncio.CancelledError:
        process = await launch
        await _stop(process, asyncio.create_task(_output(process, scrollback)))
        raise

    output = asyncio.create_task(_output(process, scrollback))
    try:
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            process.stdin.write(payload)
            await process.stdin.drain()
        process.stdin.close()
        await asyncio.shield(output)
        return await process.wait()
    except asyncio.CancelledError:
        await _stop(process, output)
        raise


async def _output(process: asyncio.subprocess.Process, scrollback: Scrollback) -> None:
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    while chunk := await process.stdout.read(16384):
        scrollback.append(decoder.decode(chunk))
    scrollback.append(decoder.decode(b"", final=True))
    scrollback.flush()


async def _stop(process: asyncio.subprocess.Process, output: asyncio.Task) -> None:
    process.stdin.close()
    children = {pid for pid, _ in descendants(process.pid)}
    with contextlib.suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGINT)
    try:
        await asyncio.wait_for(asyncio.shield(output), timeout=1)
        await asyncio.wait_for(process.wait(), timeout=1)
    except TimeoutError:
        pass
    finally:
        children.update(pid for pid, _ in descendants(process.pid))
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        for pid in children:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
        await output
        if await process.wait() == -signal.SIGKILL:
            with contextlib.suppress(OSError):
                await asyncio.to_thread(jail.clear_stale_private_dirs, owner_pid=process.pid)


def _work(payload: dict) -> int:
    """Rebuild the selected run from the private launcher pipe."""
    from . import bench, runtime, session_catalog

    os.environ.update(payload["endpoint_env"])
    os.environ["JS_MODE"] = "bench"
    paths.configure_home()
    paths.configure_isolate(payload["isolate"])
    cwd = Path.cwd()
    sources = config.InvocationSources(**payload["sources"])
    config.set_invocation(sources)
    assembly = config.ConfigAssembly(
        prompt_roots=tuple(map(Path, payload["roots"])),
        prompts_dir=tuple(map(Path, payload["directories"])),
    )
    command = ["js", "--bench", payload["agent"]]
    with cli_options.invocation(cli_options.RunOptions(**payload["options"])):
        try:
            cfg = config.from_env(save_session=False, agent_id=payload["agent"], sources=sources,
                                  cwd=Path(payload["project"]), assembly=assembly)
            live = {**cfg.settings, **payload["live"]}
            cfg = replace(cfg, settings=live, **turn_settings.project(live, fallback=cfg))
            fset.bind_settings(live)
            workspace = payload["workspace"]
            if workspace is not None:
                bound = settings.knob(live, "JAIL_BIND")
                active = jail.enter(workspace["root"], setting=bound, hide=settings.knob(live, "JAIL_HIDE"),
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
