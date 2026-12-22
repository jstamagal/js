"""Start a js child process on its parent's run: the bootstrap a parent
writes to a child's stdin (`payload`) and the child takes back up
(`rebuild`). A benchmark window's suite (`js.repl_benchmark`) is one such
child.

The payload carries what a child's config is read from and what the parent
holds only in memory: js's home and --isolate, the command line's
InvocationSources and RunOptions, the live settings (`/set`, `/fset`), the
endpoint variables and the jail's workspace. It goes over stdin, never env or
argv, where the child's tools and `ps` would show the endpoint's key."""
from __future__ import annotations

import os
from collections.abc import Iterable
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from . import cli_options, config, config_wire, fset, jail, paths, settings, turn_settings

# The settings whose variables say which endpoint and key a run uses.
ENDPOINT_SETTINGS = ("API_KEY", "BASE_URL", "EXTRA_HEADERS")


def payload(sources: config.InvocationSources, options: cli_options.RunOptions, live: dict,
            env: dict[str, str], *, keys: Iterable[str] | None = None, share_tmp: bool = False) -> dict:
    """The JSON-able bootstrap `rebuild` takes up in a child whose environment
    is ``env``. The endpoint variables are popped from ``env``, so they reach
    the child only in the payload. ``live`` goes whole, or with ``keys`` only
    those settings and, under a jail, every JAIL_ one. Under a jail the
    child enters one of its own at the same DIR with the same `/jail add` binds;
    ``share_tmp`` has it adopt this process's instead (`jail.adopt`), the same
    /tmp included."""
    names = [name for key in ENDPOINT_SETTINGS for name in settings.env_names_for(settings.SPEC_BY_KEY[key])]
    endpoint_env = {name: env.pop(name) for name in names if name in env}
    active = jail.active()
    workspace = None if active is None else jail.child_workspace(active, share_tmp=share_tmp)
    if keys is not None:
        keys = list(keys)
        if workspace is not None:
            keys.extend(spec.key for spec in settings.REGISTRY if spec.key.startswith("JAIL_"))
        live = {key: settings.knob(live, key) for key in keys}
    return {
        "home": str(paths.home()),
        "isolate": paths.isolate_override(),
        "sources": config_wire.encode_value(asdict(sources), "sources"),
        "options": config_wire.encode_value(asdict(options), "options"),
        "live": config_wire.encode_value(live, "live"),
        "endpoint_env": endpoint_env,
        "workspace": workspace,
    }


@dataclass(frozen=True)
class Child:
    """A child's bootstrap, taken back up by `rebuild`."""

    sources: config.InvocationSources
    options: cli_options.RunOptions
    live: dict
    workspace: dict | None

    def layered(self, cfg: config.Config) -> config.Config:
        """``cfg``, read by the child itself (`config.from_env`), with the
        parent's live settings over its own, and the display formats
        (`fset`) bound to them."""
        live = {**cfg.settings, **self.live}
        cfg = replace(cfg, settings=live, **turn_settings.project(live, fallback=cfg))
        fset.bind_settings(live)
        return cfg

    def enter_jail(self, cwd: Path, cfg: config.Config) -> jail.Jail | None:
        """Put this process's tools in the parent's jail, under ``cfg``'s
        JAIL_ settings, working in ``cwd``: None when the parent has no jail.
        Raises JailError when it cannot, or when the jail does not show
        ``cwd``."""
        if self.workspace is None:
            return None
        bound = settings.knob(cfg.settings, "JAIL_BIND")
        if "private" in self.workspace:
            active = jail.adopt(self.workspace)
        else:
            active = jail.enter(self.workspace["root"], setting=bound, hide=settings.knob(cfg.settings, "JAIL_HIDE"),
                                added=jail.parse_binds(self.workspace["added"]))
        active.confine(cwd, setting=bound, hide=cfg.jail_hide)
        return active


def rebuild(data: dict, *, mode: str) -> Child:
    """Take up a `payload` in the child: the endpoint variables, js's home,
    --isolate and the invocation's sources become this process's, its
    ``JS_MODE`` is ``mode``. The options are for `cli_options.invocation`;
    the jail is entered by `Child.enter_jail`, once the child has its config.
    Raises ValueError when the home cannot be used."""
    os.environ.update(data["endpoint_env"])
    os.environ["JS_MODE"] = mode
    os.environ["JS_HOME"] = data["home"]
    paths.configure_home()
    paths.configure_isolate(data["isolate"])
    sources = config.InvocationSources(**config_wire.decode_value(data["sources"]))
    config.set_invocation(sources)
    return Child(
        sources=sources,
        options=cli_options.RunOptions(**config_wire.decode_value(data["options"])),
        live=config_wire.decode_value(data["live"]),
        workspace=data["workspace"],
    )
