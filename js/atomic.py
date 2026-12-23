"""Write a file whole: a reader sees the old bytes or the new, never half."""

from __future__ import annotations

import os
import secrets
from pathlib import Path


def write(path: Path, data: bytes, *, mode: int | None = None) -> None:
    """``path`` replaced by ``data`` in one rename, its directory made when
    there is none. ``mode`` is the new file's; None is what the umask gives.
    A write that fails leaves ``path`` as it was and no temporary file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    # A long name is cut, or the staged one would be longer than a name may be.
    staged = path.with_name(f".{path.name[:48]}.{secrets.token_hex(6)}.tmp")
    descriptor = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666 if mode is None else 0o600)
    try:
        with open(descriptor, "wb") as file:
            if mode is not None:
                os.fchmod(file.fileno(), mode)
            file.write(data)
        os.replace(staged, path)
    except BaseException:
        staged.unlink(missing_ok=True)
        raise
