"""Find js's command-line binaries and run aria2 downloads.

``install.sh`` installs the latest releases of rg, fd, bat, fzf, ast-grep,
aria2c, obscura and the rest through eget into ``tools/bin`` beside the source,
the one directory .gitignore has to cover. ``shell`` puts it on PATH so a
command can reach them by name. ``resolve_binary`` prefers ``tools/bin/<name>``
and consults PATH only when that file is missing and TOOL_BINARY_PATH_FALLBACK
allows it, so an installed tool is never resolved through PATH.

``download_with_aria2`` is the transfer fetch uses to download files for the
model: a resumable hidden partial, published atomically on success.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import math
import os
import shutil
import stat
import subprocess
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

from . import atomic, messages as msgs, output, settings as _settings

TOOLS_DIR = Path(__file__).resolve().parent.parent / "tools" / "bin"
ARIA2_EXECUTABLE = "aria2c"


class DownloadError(RuntimeError):
    """A byte transfer failed without publishing an incomplete destination."""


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
    headers: dict[str, str] | None = None,
    input_file: Path | None = None,
) -> list[str]:
    """Build the single-file aria2c invocation for a runtime download.

    `--no-conf=true`: a ~/.aria2/aria2.conf must not change what a download
    does (check-certificate=false, all-proxy, on-download-complete hooks).
    Headers never go on the command line, where `ps` and /proc/<pid>/cmdline
    show them to every user: with headers, pass `input_file` (see
    `write_aria2_input`) and the URL and headers are read from it."""
    socket_timeout = max(1, min(30, math.ceil(timeout_s)))
    connect_timeout = max(1, min(10, math.ceil(timeout_s)))
    argv = [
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
    ]
    if headers:
        if input_file is None:
            raise ValueError("aria2c headers go through input_file, never argv")
        argv.append(f"--input-file={input_file}")
    else:
        argv.append(url)
    return argv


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


def _partial_download_path(destination: Path) -> Path:
    return destination.with_name(f".{destination.name}.aria2-part")


def _captured_tail(stream) -> str:
    stream.flush()
    stream.seek(0, os.SEEK_END)
    size = stream.tell()
    stream.seek(max(0, size - 500))
    return stream.read().decode("utf-8", errors="replace").strip()


def _stop_process(process: subprocess.Popen[bytes]) -> None:
    process.terminate()
    try:
        process.wait(timeout=1)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def _wait_for_aria2(
    process: subprocess.Popen[bytes],
    partial: Path,
    control: Path,
    metadata: Path,
    *,
    url: str,
    timeout_s: float,
    max_bytes: int | None,
    started: float,
    stopped: Callable[[], bool],
) -> None:
    """Wait for aria2c to exit, stopping it on the size limit, the deadline or a cancel."""
    while process.poll() is None:
        if stopped():
            _stop_process(process)
            raise DownloadError("cancelled")
        if max_bytes is not None and partial.exists() and partial.stat().st_size > max_bytes:
            _stop_process(process)
            partial.unlink(missing_ok=True)
            control.unlink(missing_ok=True)
            metadata.unlink(missing_ok=True)
            raise DownloadError(f"response exceeds {max_bytes} byte download limit")
        remaining = timeout_s - (time.monotonic() - started)
        if remaining <= 0:
            _stop_process(process)
            raise DownloadError(f"aria2c timed out after {timeout_s:g}s downloading {url}")
        try:
            process.wait(timeout=min(0.05, remaining))
        except subprocess.TimeoutExpired:
            pass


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
    stopped: Callable[[], bool] = lambda: False,
    resumes: str | None = None,
) -> None:
    """Download to a resumable hidden partial and atomically publish on success.
    It is given up, the partial kept, once ``stopped()`` is true. ``resumes``
    names the download where ``url`` is another at each attempt."""
    started = time.monotonic()
    destination.parent.mkdir(parents=True, exist_ok=True)
    # The lock is on the directory the download is published into: it covers
    # partials, identity metadata and publication, and is never replaced.
    lock = os.open(destination.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if stopped():
                    raise DownloadError("cancelled") from None
                remaining = timeout_s - (time.monotonic() - started)
                if remaining <= 0:
                    raise DownloadError(
                        f"aria2c timed out after {timeout_s:g}s waiting to download {url}"
                    ) from None
                time.sleep(min(0.05, remaining))
        _download_with_aria2(binary, url, destination, timeout_s=timeout_s, headers=headers,
                             max_bytes=max_bytes, before_publish=before_publish, started=started, stopped=stopped,
                             resumes=resumes or url)
    finally:
        os.close(lock)


def _download_with_aria2(
    binary: str,
    url: str,
    destination: Path,
    *,
    timeout_s: float,
    headers: dict[str, str] | None,
    max_bytes: int | None,
    before_publish: Callable[[], None] | None,
    started: float,
    stopped: Callable[[], bool],
    resumes: str,
) -> None:
    partial = _partial_download_path(destination)
    control = Path(f"{partial}.aria2")
    metadata = Path(f"{partial}.js-meta")
    identity_payload = json.dumps(
        [resumes, sorted((headers or {}).items())], ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")
    identity = hashlib.sha256(identity_payload).hexdigest()
    try:
        existing_identity = metadata.read_text(encoding="ascii").strip()
    except OSError:
        existing_identity = ""
    if existing_identity != identity:
        partial.unlink(missing_ok=True)
        control.unlink(missing_ok=True)
    atomic.write(metadata, identity.encode("ascii"), mode=0o600)
    with tempfile.TemporaryDirectory(prefix="js-aria2-") as private, \
            tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        input_file = None
        if headers:
            input_file = Path(private) / "input"
            write_aria2_input(input_file, url, headers, partial)
        argv = aria2_argv(binary, url, partial, timeout_s=timeout_s, headers=headers, input_file=input_file)
        try:
            process = subprocess.Popen(argv, stdout=stdout, stderr=stderr)
        except OSError as exc:
            raise DownloadError(f"could not start aria2c for {url}: {exc}") from exc
        try:
            _wait_for_aria2(process, partial, control, metadata, url=url, timeout_s=timeout_s,
                            max_bytes=max_bytes, started=started, stopped=stopped)
        except BaseException:
            # Ctrl-C, a cancelled task, an OSError from stat racing aria2's
            # rename: the caller gave up, so aria2c must not keep writing.
            if process.poll() is None:
                _stop_process(process)
            raise

        if process.returncode != 0:
            captured = _captured_tail(stderr) or _captured_tail(stdout)
            detail = " ".join(captured.split()) if captured else "no diagnostic output"
            raise DownloadError(
                f"aria2c exited {process.returncode} downloading {url}: {detail}"
            )
    if not partial.is_file():
        raise DownloadError(f"aria2c exited 0 but wrote no file downloading {url}")
    size = partial.stat().st_size
    if max_bytes is not None and size > max_bytes:
        partial.unlink(missing_ok=True)
        control.unlink(missing_ok=True)
        metadata.unlink(missing_ok=True)
        raise DownloadError(f"response exceeds {max_bytes} byte download limit")
    try:
        fd = os.open(partial, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            preserve_download_mode(fd, destination)
        finally:
            os.close(fd)
    except OSError:
        partial.unlink(missing_ok=True)
        control.unlink(missing_ok=True)
        metadata.unlink(missing_ok=True)
        raise
    if before_publish is not None:
        before_publish()
    os.replace(partial, destination)
    control.unlink(missing_ok=True)
    metadata.unlink(missing_ok=True)
