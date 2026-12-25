from __future__ import annotations

import os
from pathlib import Path


def write(path: str | os.PathLike[str], data: bytes, *, mode: int | None = None) -> None:
    """Old bytes stay if the write fails; the staged temp file is removed."""
    folder, name = os.path.split(path)
    # A long name is cut, or the staged one would be longer than a name may be.
    staged = os.path.join(folder, f".{name[:48]}.{os.urandom(6).hex()}.tmp")
    how = os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666 if mode is None else 0o600
    try:
        descriptor = os.open(staged, *how)
    except FileNotFoundError:
        os.makedirs(folder, exist_ok=True)
        descriptor = os.open(staged, *how)
    try:
        with open(descriptor, "wb") as file:
            if mode is not None:
                os.fchmod(file.fileno(), mode)
            file.write(data)
        os.replace(staged, path)
    except BaseException:
        Path(staged).unlink(missing_ok=True)
        raise
