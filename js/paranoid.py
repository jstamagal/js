"""PARANOID_MODE: whether js hides secrets on the operator's own screen and
keeps them out of the processes its tools start.

- off: keys echo as typed and print in full where js shows them to you, and
  every process a tool starts (shell, terminal, kernel, language server)
  gets all of js's environment.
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


def tool_environment(source: object, names: Iterable[str]) -> dict[str, str]:
    """The environment a process a tool starts begins from: all of js's with
    PARANOID_MODE off in ``source``, else only the ``names`` that are set."""
    if not filters_environment(source):
        return dict(os.environ)
    return {key: os.environ[key] for key in names if key in os.environ}


def wire_headers() -> dict[str, str]:
    """The headers js adds to every model request."""
    return {SCRUB_HEADER: "on"}
