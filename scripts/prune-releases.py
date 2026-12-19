"""Retire old releases after switching current, under the install lock."""

import os
import subprocess
import sys
from pathlib import Path

root = Path(sys.argv[1])
current = (root / 'current').resolve()
releases = sorted((root / 'releases').iterdir(), key=lambda p: p.stat().st_mtime_ns, reverse=True)
unused = {path for path in releases[3:] if path.is_dir() and path != current}
for proc in Path('/proc').glob('[0-9]*'):
    if not unused:
        break
    for name in ('cmdline', 'maps'):
        try:
            data = (proc / name).read_bytes()
        except OSError:
            continue
        unused = {path for path in unused if os.fsencode(path) not in data}
for path in unused:
    subprocess.run(['trash-put', path], check=True)
