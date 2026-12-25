"""Retire old releases after switching current, under the install lock, and
the Rust parts in tools/bin that no release or checkout goes by any more."""

import os
import re
import shutil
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
    shutil.rmtree(path)

tools = (current / 'tools/bin').resolve()
listed = subprocess.run(['git', '-C', tools.parent, 'worktree', 'list', '--porcelain', '-z'],
                        check=True, capture_output=True, text=True).stdout.split('\0')
users = [*(root / 'releases').iterdir(), *(Path(line[9:]) for line in listed if line.startswith('worktree '))]
used = {named.read_text().strip() for user in users if (named := user / 'js/rust-build').is_file()}
for part in tools.glob('js-*'):
    if (of := re.fullmatch(r'js-[a-z]+-([0-9a-f]{12})', part.name)) and of[1] not in used:
        part.unlink()
