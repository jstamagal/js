"""Resolve --home before CLI startup reads or migrates a profile."""
from __future__ import annotations

from . import paths


def configure_home(argv: list[str]) -> list[str]:
    """Select the profile and return arguments with --home removed for dispatch."""
    selected = None
    remaining: list[str] = []
    words = iter(argv)
    for arg in words:
        if arg == '--':
            remaining += [arg, *words]
        elif arg == '--home':
            selected = next(words, '-')
            if selected.startswith('-'):
                raise ValueError('--home requires a directory')
        elif arg.startswith('--home='):
            selected = arg.partition('=')[2]
            if not selected:
                raise ValueError('--home requires a directory')
        else:
            remaining.append(arg)
    paths.configure_home(selected)
    return remaining
