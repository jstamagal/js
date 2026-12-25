"""Find js's command-line binaries and run aria2 downloads.

``install.sh`` installs the latest releases of rg, fd, bat, fzf, ast-grep,
aria2c, obscura and the rest through eget into ``tools/bin`` beside the source,
the one directory .gitignore has to cover. ``shell`` puts it on PATH so a
command can reach them by name. ``resolve_binary`` prefers ``tools/bin/<name>``
and consults PATH only when that file is missing and TOOL_BINARY_PATH_FALLBACK
allows it, so an installed tool is never resolved through PATH.

``download_with_aria2`` is the transfer fetch uses to download files for the
model: a resumable hidden partial, published atomically on success.

``built`` finds what `just rust-build` made of js's own ``rust/`` there.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path

from . import atomic, messages as msgs, oslock, output, settings as _settings

TOOLS_DIR = Path(__file__).resolve().parent.parent / "tools" / "bin"
ARIA2_EXECUTABLE = "aria2c"
# Holds the hash of the rust/ sources this js goes by (scripts/rust-build.sh).
RUST_BUILD = Path(__file__).with_name("rust-build")


class DownloadError(RuntimeError):
    """A byte transfer failed without publishing an incomplete destination.
    ``status`` is the HTTP status that refused it, when one did."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class DownloadTimeout(DownloadError):
    """The transfer ran out of time; what it has is kept to go on from."""


class NotBuilt(RuntimeError):
    """A part of js that `just rust-build` makes is not there; the message
    says what to run."""


def not_built(name: str) -> NotBuilt:
    return NotBuilt(msgs.PART_NOT_BUILT.said(name=name, repo=TOOLS_DIR.parent.parent).words())


def built(name: str) -> str:
    """The path of ``name``, built from this js's ``rust/``. Its file name
    ends in the hash of those sources: every release and worktree on a machine
    shares one tools folder, and each runs its own. Raises NotBuilt."""
    try:
        found = resolve_binary(f"{name}-{RUST_BUILD.read_text(encoding='ascii').strip()}")
    except OSError:
        found = None
    if found is None:
        raise not_built(name)
    return found


def resolve_binary(executable: str) -> str | None:
    """Return js's managed executable, falling back to PATH before install."""
    managed = TOOLS_DIR / executable
    if managed.is_file() and os.access(managed, os.X_OK):
        return str(managed)
    return shutil.which(executable) if _settings.live_value("TOOL_BINARY_PATH_FALLBACK") else None


# The purposes warn_urllib_fallback has reported in this process.
_URLLIB_FALLBACK_REPORTED: set[str] = set()


def warn_urllib_fallback(purpose: str, *, emit: Callable | None = None) -> None:
    """Make loss of aria2c's transfer guarantees visible without changing
    results: one output event per purpose per process."""
    if purpose in _URLLIB_FALLBACK_REPORTED:
        return
    _URLLIB_FALLBACK_REPORTED.add(purpose)
    (emit or output.notice)(msgs.URLLIB_FALLBACK, purpose=purpose)


def aria2_argv(
    binary: str,
    url: str,
    partial: Path,
    *,
    timeout_s: float,
    input_file: Path | None = None,
) -> list[str]:
    """Build the single-file aria2c invocation for a runtime download.

    `--no-conf=true`: a ~/.aria2/aria2.conf must not change what a download
    does (check-certificate=false, all-proxy, on-download-complete hooks).
    Headers never go on the command line, where `ps` and /proc/<pid>/cmdline
    show them to every user: a download with headers passes `input_file` (see
    `write_aria2_input`), and the URL and headers are read from it."""
    socket_timeout = max(1, min(30, math.ceil(timeout_s)))
    connect_timeout = max(1, min(10, math.ceil(timeout_s)))
    return [
        binary,
        "--no-conf=true",
        "--continue=true",
        "--allow-overwrite=true",
        "--auto-file-renaming=false",
        f"--split={_settings.live_value('DOWNLOAD_SPLITS_MAX')}",
        f"--max-connection-per-server={_settings.live_value('DOWNLOAD_CONNECTIONS_MAX')}",
        "--min-split-size=1M",
        f"--max-tries={_settings.live_value('DOWNLOAD_RETRIES_MAX')}",
        f"--retry-wait={_settings.live_value('DOWNLOAD_RETRY_WAIT')}",
        f"--connect-timeout={connect_timeout}",
        f"--timeout={socket_timeout}",
        "--file-allocation=none",
        "--follow-torrent=false",
        "--follow-metalink=false",
        "--enable-color=false",
        "--console-log-level=warn",
        "--summary-interval=0",
        "--download-result=hide",
        f"--dir={partial.parent}",
        f"--out={partial.name}",
        url if input_file is None else f"--input-file={input_file}",
    ]


def write_aria2_input(path: Path, url: str, headers: dict[str, str], partial: Path) -> None:
    """An aria2c input file holding `url`, its headers and where it goes, mode
    0600 from the first byte (aria2c ignores a command-line --out for input-file
    entries). A line break in any value is refused: it would end the option and
    start another."""
    for value in (url, str(partial)):
        if any(ch in value for ch in "\r\n"):
            raise DownloadError("download URL or path contains a line break")
    if "\t" in url:
        # A TAB on the URI line separates mirror URIs in aria2's input format.
        raise DownloadError("download URL contains a TAB")
    lines = [url, f"  dir={partial.parent}", f"  out={partial.name}"]
    for name, value in headers.items():
        if any(ch in f"{name}{value}" for ch in "\r\n"):
            raise DownloadError(f"header {name!r} contains a line break")
        lines.append(f"  header={name}: {value}")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write("\n".join(lines) + "\n")


def _discard(partial: Path) -> None:
    """Remove a partial download, aria2c's control file and its identity."""
    for suffix in ("", ".aria2", ".js-meta"):
        Path(f"{partial}{suffix}").unlink(missing_ok=True)


def _captured_tail(stream) -> str:
    stream.flush()
    stream.seek(0, os.SEEK_END)
    size = stream.tell()
    stream.seek(max(0, size - 500))
    return stream.read().decode("utf-8", errors="replace").strip()


# The end of an aria2c error line says what happened, before any advice.
_ARIA2_CAUSE = re.compile(r"errorCode=\d+ (?!URI=)(.+?)(?= aria2 will resume | \d\d/\d\d |$)")
# The statuses aria2c tells by its exit code alone.
_ARIA2_STATUS = {3: 404, 24: 401}


def _aria2_failure(code: int, said: str, url: str) -> DownloadError:
    """Why aria2c exited with ``code``, from what it ``said``."""
    named = re.search(r"\bstatus=(\d{3})\b", said)
    cause = _ARIA2_CAUSE.search(said)
    return DownloadError(
        f"aria2c could not download {url}: {cause[1] if cause else said or 'it gave no reason'} (exit {code})",
        status=int(named[1]) if named else _ARIA2_STATUS.get(code))


def _stop_process(process: subprocess.Popen[bytes]) -> None:
    process.terminate()
    try:
        process.wait(timeout=1)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def _wait_for_aria2(process: subprocess.Popen[bytes], partial: Path, *, url: str, deadline: float,
                    timeout_s: float, max_bytes: int | None) -> None:
    """Wait for aria2c to exit, stopping it on the size limit or the deadline."""
    while True:
        done = process.poll() is not None
        if max_bytes is not None and partial.exists() and partial.stat().st_size > max_bytes:
            if not done:
                _stop_process(process)
            _discard(partial)
            raise DownloadError(f"response exceeds {max_bytes} byte download limit")
        if done:
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            _stop_process(process)
            raise DownloadTimeout(f"aria2c timed out after {timeout_s:g}s downloading {url}")
        # Only a size limit needs a look at the file while it grows.
        with contextlib.suppress(subprocess.TimeoutExpired):
            process.wait(timeout=remaining if max_bytes is None else min(0.05, remaining))


def preserve_download_mode(partial_fd: int, destination: Path) -> None:
    """Give the file at ``partial_fd`` the permissions of the regular file
    ``destination`` names (through a symlink too), when there is one."""
    try:
        info = destination.stat()
    except FileNotFoundError:
        return
    if stat.S_ISREG(info.st_mode):
        os.fchmod(partial_fd, stat.S_IMODE(info.st_mode))


def download_with_aria2(
    binary: str,
    url: str,
    destination: Path,
    *,
    timeout_s: float,
    headers: dict[str, str] | None = None,
    max_bytes: int | None = None,
    before_publish: Callable[[], None] | None = None,
    stoppable: Callable[[Callable[[], None]], AbstractContextManager] = contextlib.nullcontext,
    known_as: str | None = None,
) -> None:
    """Download to a resumable hidden partial and atomically publish on success.
    Within ``stoppable(stop)``, calling ``stop`` gives it up, the partial kept.
    ``known_as`` names the download where ``url`` is another at each attempt."""
    deadline = time.monotonic() + timeout_s
    destination.parent.mkdir(parents=True, exist_ok=True)
    # The lock is on the directory the download is published into: it covers
    # partials, identity metadata and publication, and is never replaced.
    given_up = threading.Event()
    with stoppable(given_up.set):
        while True:
            try:
                lock = oslock.take(destination.parent, oslock.EXCLUSIVE, wait=False)
                break
            except oslock.Busy:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise DownloadError(f"aria2c timed out after {timeout_s:g}s waiting to download {url}") from None
                if given_up.wait(min(0.05, remaining)):
                    raise DownloadError("cancelled") from None
    try:
        partial = destination.with_name(f".{destination.name}.aria2-part")
        _fetch_partial(binary, url, partial, deadline=deadline, timeout_s=timeout_s, headers=headers or {},
                       max_bytes=max_bytes, stoppable=stoppable, known_as=known_as or url)
        try:
            with partial.open("rb") as file:
                preserve_download_mode(file.fileno(), destination)
        except OSError:
            _discard(partial)
            raise
        if before_publish is not None:
            before_publish()
        os.replace(partial, destination)
        _discard(partial)
    finally:
        os.close(lock)


def _fetch_partial(binary: str, url: str, partial: Path, *, deadline: float, timeout_s: float,
                   headers: dict[str, str], max_bytes: int | None,
                   stoppable: Callable[[Callable[[], None]], AbstractContextManager], known_as: str) -> None:
    """Run aria2c until ``partial`` holds the whole response, going on from
    what an interrupted download of the same name and headers left there."""
    metadata = Path(f"{partial}.js-meta")
    identity = hashlib.sha256(json.dumps(
        [known_as, sorted(headers.items())], ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")).hexdigest()
    try:
        resumes = metadata.read_text(encoding="ascii").strip() == identity
    except OSError:
        resumes = False
    if not resumes:
        _discard(partial)
        atomic.write(metadata, identity.encode("ascii"), mode=0o600)
    with tempfile.TemporaryDirectory(prefix="js-aria2-") as private, \
            tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        input_file = None
        if headers:
            input_file = Path(private) / "input"
            write_aria2_input(input_file, url, headers, partial)
        argv = aria2_argv(binary, url, partial, timeout_s=timeout_s, input_file=input_file)
        try:
            process = subprocess.Popen(argv, stdout=stdout, stderr=stderr)
        except OSError as exc:
            raise DownloadError(f"could not start aria2c for {url}: {exc}") from exc
        try:
            with stoppable(process.terminate):
                _wait_for_aria2(process, partial, url=url, deadline=deadline, timeout_s=timeout_s, max_bytes=max_bytes)
        except BaseException:
            # Ctrl-C, a cancelled task, an OSError from stat racing aria2's
            # rename: the caller gave up, so aria2c must not keep writing.
            if process.poll() is None:
                _stop_process(process)
            raise
        if process.returncode != 0:
            said = " ".join((_captured_tail(stderr) or _captured_tail(stdout)).split())
            raise _aria2_failure(process.returncode, said, url)
    if not partial.is_file():
        raise DownloadError(f"aria2c exited 0 but wrote no file downloading {url}")
