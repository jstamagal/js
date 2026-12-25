"""What js frees goes back to the machine.

A long chat makes a string of megabytes for each request, on whichever thread
it runs. glibc keeps an arena for each thread, and what such strings leave in
them: after days of a chat that is more than the chat. Another C library has
none of these calls, or takes them for nothing."""

from __future__ import annotations

import contextlib
import ctypes

# malloc.h's M_ARENA_MAX and M_MMAP_THRESHOLD.
_ARENA_MAX, _MMAP_THRESHOLD = -8, -3
# A string over this size has a mapping of its own, gone when it is freed.
_MAPPED = 256 * 1024


def set_up() -> None:
    """One arena for every thread started from now on, none kept for large strings."""
    with contextlib.suppress(AttributeError):
        mallopt = ctypes.CDLL(None).mallopt
        mallopt(_ARENA_MAX, 1)
        mallopt(_MMAP_THRESHOLD, _MAPPED)


def trim() -> None:
    """Give back the free pages between what is held. It takes a millisecond
    or two: for when js has let go of much, a compacted or a finished chat."""
    with contextlib.suppress(AttributeError):
        ctypes.CDLL(None).malloc_trim(0)
