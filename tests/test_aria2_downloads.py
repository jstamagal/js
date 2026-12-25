from __future__ import annotations

import contextlib
import re
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest
from jail_probe import needs_bwrap

from js import jail, messages as msgs, settings, tool_binaries
from js.toolkit import ToolContext, fetch

_PAYLOAD = (b"aria2-real-transfer\x00" * (12 * 1024 * 1024 // 20 + 1))[: 12 * 1024 * 1024]
_TEXT_PAYLOAD = (b"aria2 large text response\n" * (6 * 1024 * 1024 // 26 + 1))[
    : 6 * 1024 * 1024
]


class _TransferServer(ThreadingHTTPServer):
    daemon_threads = True


class _TransferHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, _format: str, *_args: object) -> None:
        pass

    @property
    def state(self) -> SimpleNamespace:
        return self.server.state  # type: ignore[attr-defined, no-any-return]

    def do_HEAD(self) -> None:
        if self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "/file")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.path == "/missing":
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Accept-Ranges", "bytes")
        payload = self._payload()
        length = len(payload) + 65536 if self.path == "/truncated" else len(payload)
        content_type = "text/plain" if self.path == "/text" else "application/octet-stream"
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(length))
        self.end_headers()

    def do_GET(self) -> None:
        requested_range = self.headers.get("Range", "")
        with self.state.lock:
            self.state.requests.append((self.path, requested_range))
            self.state.headers.append((self.path, dict(self.headers)))
        if self.path in {"/redirect", "/elsewhere"}:
            here = "" if self.path == "/redirect" else f"http://localhost:{self.server.server_port}"
            self.send_response(302)
            self.send_header("Location", f"{here}/file")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.path == "/missing":
            body = b"missing"
            self.send_response(404)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        payload = self._payload()
        advertised_length = len(payload) + 65536 if self.path == "/truncated" else None
        match = re.fullmatch(r"bytes=(\d+)-(\d*)", requested_range)
        if match is None:
            start, end, status = 0, len(payload) - 1, 200
        else:
            start = int(match.group(1))
            end = int(match.group(2)) if match.group(2) else len(payload) - 1
            end = min(end, len(payload) - 1)
            status = 206
        body = payload[start : end + 1]
        self.send_response(status)
        content_type = "text/plain" if self.path == "/text" else "application/octet-stream"
        self.send_header("Content-Type", content_type)
        self.send_header("Accept-Ranges", "bytes")
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{len(payload)}")
        self.send_header("Content-Length", str(advertised_length or len(body)))
        self.end_headers()
        try:
            for offset in range(0, len(body), 64 * 1024):
                chunk = body[offset : offset + 64 * 1024]
                self.wfile.write(chunk)
                self.wfile.flush()
                with self.state.lock:
                    self.state.bytes_sent += len(chunk)
                if self.path.startswith("/slow") and self.state.slow:
                    time.sleep(0.03)
        except (BrokenPipeError, ConnectionResetError):
            pass
        if self.path == "/truncated":
            self.close_connection = True

    def _payload(self) -> bytes:
        return _TEXT_PAYLOAD if self.path == "/text" else _PAYLOAD


@pytest.fixture(scope="module")
def transfer_server() -> Iterator[tuple[str, SimpleNamespace]]:
    state = SimpleNamespace(requests=[], headers=[], bytes_sent=0, slow=True, lock=threading.Lock())
    server = _TransferServer(("127.0.0.1", 0), _TransferHandler)
    server.state = state  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.fixture
def aria2c() -> str:
    binary = tool_binaries.resolve_binary(tool_binaries.ARIA2_EXECUTABLE)
    assert binary is not None
    return binary


def _ranges(state: SimpleNamespace, path: str) -> list[str]:
    with state.lock:
        return [value for requested_path, value in state.requests if requested_path == path and value]


def _clear_server_state(state: SimpleNamespace) -> None:
    with state.lock:
        state.requests.clear()
        state.headers.clear()
        state.bytes_sent = 0


def _tells_of_the_payload(result: str) -> bool:
    """Whether ``result`` gives the payload's type and size, and none of its bytes."""
    return (not result.startswith("ERROR") and "application/octet-stream" in result
            and str(len(_PAYLOAD)) in result and "aria2-real-transfer" not in result)


def _tells_of_the_fallback(err: str) -> bool:
    return all(part.strip() in err
               for part in msgs.URLLIB_FALLBACK.line(colour=False, purpose="PURPOSE").split("PURPOSE"))


@pytest.mark.parametrize("jailed", [False, pytest.param(True, marks=needs_bwrap)])
def test_fetch_saved_response_uses_segmented_aria2_transfer(
    transfer_server, tmp_path: Path, monkeypatch, jailed: bool
) -> None:
    if jailed:
        monkeypatch.chdir(tmp_path)
        jail.enter(tmp_path)
    base_url, state = transfer_server
    _clear_server_state(state)
    target = tmp_path / "saved.bin"

    result = fetch.fetch(
        f"{base_url}/file",
        save=target.name,
        context=ToolContext(cwd=tmp_path, download_timeout_s=10),
    )

    assert target.read_bytes() == _PAYLOAD
    assert _tells_of_the_payload(result) and str(target) in result
    assert len(_ranges(state, "/file")) >= 2


@pytest.mark.parametrize("save", [None, "saved.bin"])
@pytest.mark.parametrize(("path", "kept"), [("redirect", True), ("elsewhere", False)])
def test_a_redirect_to_another_server_leaves_the_credentials_behind(
    transfer_server, tmp_path: Path, path: str, kept: bool, save: str | None
) -> None:
    base_url, state = transfer_server
    _clear_server_state(state)
    secrets = {"Authorization": "Bearer SECRET", "Cookie": "id=SECRET", "X-Api-Key": "SECRET"}

    result = fetch.fetch(
        f"{base_url}/{path}",
        headers=secrets | {"X-Plain": "yes"},
        save=save,
        context=ToolContext(cwd=tmp_path, download_timeout_s=10),
    )

    assert _tells_of_the_payload(result)
    if save:
        assert (tmp_path / save).read_bytes() == _PAYLOAD
    asked = [headers for requested, headers in state.headers if requested == f"/{path}"]
    answered = [headers for requested, headers in state.headers if requested == "/file"]
    assert all(headers["Authorization"] == "Bearer SECRET" for headers in asked)
    assert len(answered) >= (3 if save else 1)
    for headers in answered:
        assert headers["X-plain" if "X-plain" in headers else "X-Plain"] == "yes"
        assert ("SECRET" in str(headers)) is kept


def test_a_download_resumes_though_its_url_is_another_each_time(
    transfer_server, aria2c: str, tmp_path: Path
) -> None:
    """A redirect to a signed URL names another URL at every attempt."""
    base_url, state = transfer_server
    _clear_server_state(state)
    state.slow = True
    target = tmp_path / "signed.bin"

    @contextlib.contextmanager
    def stopped_midway(stop):
        """Not at a fixed time: aria2 can have begun and hold no whole block of the start yet."""
        def wait() -> None:
            while state.bytes_sent < len(_PAYLOAD) // 2:
                time.sleep(0.01)
            stop()

        threading.Thread(target=wait, daemon=True).start()
        yield

    with pytest.raises(tool_binaries.DownloadError):
        tool_binaries.download_with_aria2(aria2c, f"{base_url}/slow?signed=1", target, timeout_s=30,
                                          known_as=f"{base_url}/file", stoppable=stopped_midway)
    with (tmp_path / ".signed.bin.aria2-part").open("r+b") as left:
        left.write(b"KEPT!")
    state.slow = False

    tool_binaries.download_with_aria2(aria2c, f"{base_url}/slow?signed=2", target, timeout_s=10,
                                      known_as=f"{base_url}/file")

    assert target.read_bytes() == b"KEPT!" + _PAYLOAD[5:]


def test_unsaved_binary_response_uses_aria2_and_keeps_descriptor_contract(
    transfer_server,
) -> None:
    base_url, state = transfer_server
    _clear_server_state(state)

    result = fetch.fetch(
        f"{base_url}/file",
        context=ToolContext(cwd=Path.cwd(), download_timeout_s=10),
    )

    assert _tells_of_the_payload(result)
    assert len(_ranges(state, "/file")) >= 2


def test_unsaved_large_text_uses_aria2_and_keeps_spill_contract(
    transfer_server, monkeypatch, tmp_path: Path
) -> None:
    base_url, state = transfer_server
    _clear_server_state(state)
    monkeypatch.setenv("HOME", str(tmp_path))

    result = fetch.fetch(
        f"{base_url}/text",
        context=ToolContext(
            cwd=tmp_path,
            max_tool_result_bytes=1024,
            download_timeout_s=10,
        ),
    )

    named = [path for path in tmp_path.rglob("*") if path.is_file() and str(path) in result]
    assert [path.read_bytes() for path in named] == [_TEXT_PAYLOAD]
    assert len(_ranges(state, "/text")) >= 2


def test_interrupted_transfer_resumes_hidden_partial(
    transfer_server, aria2c: str, tmp_path: Path
) -> None:
    base_url, state = transfer_server
    _clear_server_state(state)
    state.slow = True
    target = tmp_path / "resumed.bin"

    with pytest.raises(tool_binaries.DownloadTimeout):
        tool_binaries.download_with_aria2(
            aria2c,
            f"{base_url}/slow",
            target,
            timeout_s=0.25,
        )
    # The bytes so far wait in a hidden file beside the target.
    assert any(partial.stat().st_size > 0 for partial in tmp_path.glob(f".{target.name}*"))
    first_bytes = state.bytes_sent

    _clear_server_state(state)
    state.slow = False
    tool_binaries.download_with_aria2(
        aria2c,
        f"{base_url}/slow",
        target,
        timeout_s=10,
    )

    assert target.read_bytes() == _PAYLOAD
    assert first_bytes > 0
    assert len(_ranges(state, "/slow")) >= 2


def test_redirect_is_followed_by_real_transfer(
    transfer_server, aria2c: str, tmp_path: Path
) -> None:
    base_url, _state = transfer_server
    target = tmp_path / "redirected.bin"

    tool_binaries.download_with_aria2(
        aria2c,
        f"{base_url}/redirect",
        target,
        timeout_s=10,
    )

    assert target.read_bytes() == _PAYLOAD


def test_failed_http_transfer_keeps_existing_complete_destination(
    transfer_server,
    aria2c: str,
    tmp_path: Path,
) -> None:
    base_url, _state = transfer_server
    target = tmp_path / "truncated.bin"
    target.write_bytes(b"known-complete-file")

    with pytest.raises(tool_binaries.DownloadError) as failed:
        tool_binaries.download_with_aria2(
            aria2c,
            f"{base_url}/truncated",
            target,
            timeout_s=5,
        )

    assert not isinstance(failed.value, tool_binaries.DownloadTimeout)
    assert f"{base_url}/truncated" in str(failed.value)
    assert target.read_bytes() == b"known-complete-file"


def test_http_404_returns_plain_error_and_preserves_complete_destination(
    transfer_server, tmp_path: Path
) -> None:
    base_url, _state = transfer_server
    target = tmp_path / "missing.bin"
    target.write_bytes(b"known-complete-file")

    result = fetch.fetch(
        f"{base_url}/missing",
        save=target.name,
        context=ToolContext(cwd=tmp_path, download_timeout_s=5),
    )

    assert result.startswith("ERROR") and "404" in result
    assert "missing" in result      # what the server said
    assert target.read_bytes() == b"known-complete-file"


def test_slow_fetch_obeys_download_timeout_and_preserves_complete_destination(
    transfer_server, tmp_path: Path
) -> None:
    base_url, state = transfer_server
    state.slow = True
    target = tmp_path / "slow.bin"
    target.write_bytes(b"known-complete-file")
    started = time.monotonic()

    result = fetch.fetch(
        f"{base_url}/slow",
        save=target.name,
        context=ToolContext(cwd=tmp_path, download_timeout_s=0.25),
    )

    assert target.read_bytes() == b"known-complete-file"
    assert result.startswith("ERROR") and "DOWNLOAD_TIMEOUT" in result and "0.25" in result
    assert time.monotonic() - started < 1.5


def test_fetch_download_cap_stops_transfer_before_publishing(
    transfer_server, monkeypatch, tmp_path: Path
) -> None:
    base_url, _state = transfer_server
    target = tmp_path / "capped.bin"
    target.write_bytes(b"known-complete-file")

    result = fetch.fetch(
        f"{base_url}/file",
        save=target.name,
        context=ToolContext(
            cwd=tmp_path, download_timeout_s=10, max_download_bytes=1024 * 1024
        ),
    )

    assert result.startswith("ERROR") and "1048576" in result
    assert target.read_bytes() == b"known-complete-file"


def test_aria2_argv_resumes_and_obeys_the_download_settings(
    aria2c: str, tmp_path: Path
) -> None:
    argv = tool_binaries.aria2_argv(
        aria2c,
        "https://example.test/file",
        tmp_path / ".file.aria2-part",
        timeout_s=12,
        input_file=tmp_path / "in",
    )

    assert "--continue=true" in argv
    for option, name in (("split", "DOWNLOAD_SPLITS_MAX"),
                         ("max-connection-per-server", "DOWNLOAD_CONNECTIONS_MAX"),
                         ("max-tries", "DOWNLOAD_RETRIES_MAX"), ("retry-wait", "DOWNLOAD_RETRY_WAIT")):
        assert f"--{option}={settings.live_value(name)}" in argv
    assert "--timeout=12" in argv
    assert any(arg.startswith("--connect-timeout=") for arg in argv)   # aria2's own is a minute a try
    assert "--enable-color=false" in argv   # its escape codes would be in the error js tells
    assert "--download-result=hide" in argv   # its table would push the cause out of that error
    assert "--no-conf=true" in argv
    assert f"--input-file={tmp_path / 'in'}" in argv
    assert "https://example.test/file" not in argv   # the URL rides in the input file


def test_headers_reach_the_server_without_touching_argv(
    transfer_server, aria2c: str, tmp_path: Path, monkeypatch
) -> None:
    """Headers on argv are world-readable in ps."""
    base_url, state = transfer_server
    _clear_server_state(state)
    seen_argv: list[list[str]] = []
    seen_input: list[tuple[int, str]] = []
    real_popen = tool_binaries.subprocess.Popen

    def spy(argv, **kwargs):
        seen_argv.append(list(argv))
        for arg in argv:
            if arg.startswith("--input-file="):
                path = Path(arg.split("=", 1)[1])
                seen_input.append((path.stat().st_mode & 0o777, path.read_text()))
        return real_popen(argv, **kwargs)

    monkeypatch.setattr(tool_binaries.subprocess, "Popen", spy)
    target = tmp_path / "authed.bin"
    tool_binaries.download_with_aria2(aria2c, f"{base_url}/file", target, timeout_s=10,
                                      headers={"Authorization": "Bearer SECRET-TOKEN"})
    assert target.read_bytes() == _PAYLOAD
    assert not any("SECRET-TOKEN" in arg for arg in seen_argv[0])
    assert seen_input and seen_input[0][0] == 0o600 and "SECRET-TOKEN" in seen_input[0][1]
    with state.lock:
        sent = [h for path, h in state.headers if path == "/file"]
    assert sent and all(h.get("Authorization") == "Bearer SECRET-TOKEN" for h in sent)
    assert not list(tmp_path.glob("**/input"))      # the input file is gone afterwards


def test_a_url_with_a_tab_is_refused(tmp_path: Path) -> None:
    """TAB on the input-file URI line means 'another mirror URI'."""
    with pytest.raises(tool_binaries.DownloadError):
        tool_binaries.write_aria2_input(tmp_path / "in", "https://x.test/f\thttps://evil.test/g",
                                        {"X": "1"}, tmp_path / ".f.aria2-part")


def test_a_header_with_a_line_break_is_refused(tmp_path: Path) -> None:
    with pytest.raises(tool_binaries.DownloadError):
        tool_binaries.write_aria2_input(tmp_path / "in", "https://x.test/f", {"X": "a\n  out=/etc/x"},
                                        tmp_path / ".f.aria2-part")


def test_aria2c_is_stopped_when_the_caller_gives_up(
    transfer_server, aria2c: str, tmp_path: Path, monkeypatch
) -> None:
    """Ctrl-C or a cancelled task left aria2c
    running and writing after the caller was gone."""
    base_url, state = transfer_server
    _clear_server_state(state)
    state.slow = True
    started: list = []
    real_popen = tool_binaries.subprocess.Popen

    def spy(argv, **kwargs):
        process = real_popen(argv, **kwargs)
        started.append(process)
        return process

    monkeypatch.setattr(tool_binaries.subprocess, "Popen", spy)

    def wait_then_interrupt(process, *args, **kwargs):
        time.sleep(0.2)
        raise KeyboardInterrupt

    monkeypatch.setattr(tool_binaries, "_wait_for_aria2", wait_then_interrupt)
    with pytest.raises(KeyboardInterrupt):
        tool_binaries.download_with_aria2(aria2c, f"{base_url}/slow", tmp_path / "x.bin", timeout_s=30)
    assert started and started[0].poll() is not None


def test_missing_aria2_fallback_is_visible_and_saves_the_same_file(
    transfer_server, monkeypatch, tmp_path: Path, capsys
) -> None:
    base_url, _state = transfer_server
    monkeypatch.setattr(fetch, "resolve_binary", lambda _name: None)
    monkeypatch.setattr(tool_binaries, "_URLLIB_FALLBACK_REPORTED", set())

    result = fetch.fetch(
        f"{base_url}/file",
        save="saved.bin",
        context=ToolContext(cwd=tmp_path),
    )

    assert _tells_of_the_fallback(capsys.readouterr().err)

    target = tmp_path / "saved.bin"
    assert target.read_bytes() == _PAYLOAD
    assert _tells_of_the_payload(result) and str(target) in result


def test_missing_aria2_fallback_is_visible_and_preserves_binary_result(
    transfer_server, monkeypatch, tmp_path: Path, capsys
) -> None:
    base_url, _state = transfer_server
    monkeypatch.setattr(fetch, "resolve_binary", lambda _name: None)
    monkeypatch.setattr(tool_binaries, "_URLLIB_FALLBACK_REPORTED", set())

    result = fetch.fetch(
        f"{base_url}/file",
        context=ToolContext(cwd=tmp_path),
    )

    assert _tells_of_the_fallback(capsys.readouterr().err)

    assert _tells_of_the_payload(result)
