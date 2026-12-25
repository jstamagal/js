"""Has glibc give back what js frees. It keeps an arena for each thread, and in
them what is left of the megabyte strings of a long chat's requests. Another C
library has none of these calls, or takes them for nothing."""

from __future__ import annotations

import contextlib
import ctypes

# malloc.h's M_ARENA_MAX and M_MMAP_THRESHOLD.
_ARENA_MAX, _MMAP_THRESHOLD = -8, -3


def set_up() -> None:
    """One arena for the threads started from now on, and a mapping of its own for each large string."""
    with contextlib.suppress(AttributeError):
        mallopt = ctypes.CDLL(None).mallopt
        mallopt(_ARENA_MAX, 1)
        mallopt(_MMAP_THRESHOLD, 256 * 1024)


def trim() -> None:
    """Give back the free pages between what is held; a millisecond or two."""
    with contextlib.suppress(AttributeError):
        ctypes.CDLL(None).malloc_trim(0)
