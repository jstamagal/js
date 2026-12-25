"""PARANOID_MODE: whether js hides secrets on the operator's own screen and
keeps them out of the processes its tools start.

- off: keys echo as typed and print in full where js shows them to you, and
  every process a tool starts (shell, terminal, kernel) gets all of js's
  environment.
- on: login and install prompts do not echo, `/set` shows a secret setting
  as <set>, and `js --login` views show a key's ends only. A tool's process
  keeps only the names `SHELL_ENV_KEEP` lists (and, for the shell tool, the
  names its `env` parameter gives).

What leaves the screen is masked whatever the mode: compaction logs drop key
fields, search-tool and MCP output to the model carry [REDACTED] for the key,
and every model request carries ``X-JS-Scrub: on`` so a CLIProxyAPI
secret-scrub plugin swaps keys for placeholders at the wire.

The ``secret`` flag on a setting names what is hidden.
"""

from __future__ import annotations

import os
from collections.abc import Iterable
from typing import Any

from . import settings as _settings

MODES: tuple[str, ...] = ("off", "on")
SCRUB_HEADER = "X-JS-Scrub"


def read(raw: Any) -> str:
    """A stored PARANOID_MODE value as one of `MODES`; anything else is off."""
    value = str(raw or "").strip().lower()
    return value if value in MODES else "off"


def mode(settings: dict | None = None) -> str:
    """PARANOID_MODE from ``settings``. With no store, from every jsrc layer
    and the environment, as a run started here loads them."""
    if settings is None:
        from .config import run_settings

        settings = run_settings()
    return read(_settings.knob(settings, "PARANOID_MODE"))


def masks(level: str) -> bool:
    """True when ``level`` hides keys from view."""
    return level != "off"


def filters_environment(source: object) -> bool:
    """True when the PARANOID_MODE ``source`` holds (a ToolContext, or the
    record of a process started from one) keeps a tool's process to the
    names `SHELL_ENV_KEEP` lists."""
    return masks(read(getattr(source, "paranoid_mode", None)))


# The PATH js was started with, where its own leaves out DIR's (`jail.distrust`).
FULL_PATH = "JS_JAIL_PATH"

# What the `.env` in the directory of a `js -C DIR` run sets (`give_jailed`).
_JAILED: dict[str, str] = {}


def give_jailed(values: dict[str, str]) -> None:
    """Keep ``values``, the `.env` of a `js -C DIR` run's DIR, for the
    processes its tools start. The jail lets those tools write that file, so
    it never fills js's own environment: no setting, and nothing a program js
    starts on the host reads, comes from it."""
    _JAILED.update(values)


def tool_environment(source: object, names: Iterable[str]) -> dict[str, str]:
    """The environment a process a tool starts begins from: all of js's with
    PARANOID_MODE off in ``source``, else only the ``names`` that are set.
    Under `js -C DIR` the names DIR's `.env` sets and js's own environment
    does not are there too (`give_jailed`), and PATH has DIR's directories."""
    given = {**_JAILED, **os.environ}
    if (path := given.pop(FULL_PATH, None)) is not None:
        given["PATH"] = path
    if not filters_environment(source):
        return given
    return {key: given[key] for key in names if key in given}


def operator_environment() -> dict[str, str]:
    """js's environment for a program the operator names: a hook's, their
    editor. Under `js -C DIR` its PATH ends with the directories in DIR, so
    that a `git` a jailed command put in one is not the `git` that runs."""
    env = dict(os.environ)
    if full := env.pop(FULL_PATH, ""):
        env["PATH"] = os.pathsep.join(dict.fromkeys(filter(None, f"{env['PATH']}{os.pathsep}{full}".split(os.pathsep))))
    return env


def wire_headers() -> dict[str, str]:
    """The headers js adds to every model request."""
    return {SCRUB_HEADER: "on"}
