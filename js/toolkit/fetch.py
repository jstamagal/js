"""The fetch tool: an http, https or file:// URL read into the result, or
streamed to a file with save=."""

from __future__ import annotations

import codecs
import contextlib
import errno
import hashlib
import html
import http.client
import json
import mimetypes
import os
import re
import secrets
import shutil
import socket
import ssl
import string
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable, Iterator, Mapping
from pathlib import Path
from typing import Any

from .. import jail, messages as msgs, output, paths
from ..text_bytes import elide
from ..tool_binaries import (
    ARIA2_EXECUTABLE,
    DownloadError,
    DownloadTimeout,
    download_with_aria2,
    preserve_download_mode,
    resolve_binary,
    warn_urllib_fallback,
)
from .core import Tool, ToolContext, current_registry
from .descriptions import load_description
from .file_bytes import read_regular_bytes
from .fs import detect_visual_mime, image_marker
from .presentation import Presentation
from .results import spill_oversized_result
from .sanitize import text_or_default
from .web_search import Connections, absolutize, connections, credentials, same_server, urlopen

_TAG_RE = re.compile(r"<[^>]+>")
_ANCHOR_RE = re.compile(r"(?is)<a\b(?P<attrs>[^>]*)>(?P<label>.*?)</a\s*>")
_HREF_RE = (
    r"(?is)(?:^|\s)href\s*=\s*(?:\"(?P<double>[^\"]*)\"|'(?P<single>[^']*)'|(?P<bare>[^\s>]+))"
)
# Structural boundaries, so adjacent blocks do not fuse into one word when the
# remaining tags are swept away below. A block ends a line; a table cell ends a
# space, so `<td>A</td><td>B</td>` reads as "A B" rather than "AB".
_BLOCK_CLOSE_RE = (
    r"(?i)<(?:/(?:div|h[1-6]|li|tr|ul|ol|dl|dt|dd|blockquote|pre|section|article|"
    r"header|footer|aside|main|nav|figure|figcaption|form|table|title)\s*|hr\s*/?)>"
)
_CELL_CLOSE_RE = re.compile(r"(?i)</t[dh]\s*>")


def _html_to_text(raw: str, base_url: str) -> str:
    text = re.sub(r"(?is)<(script|style).*?>.*?</\1>", "", raw)

    def _anchor_to_markdown(match: re.Match[str]) -> str:
        href_match = re.search(_HREF_RE, match.group("attrs"))
        if href_match is None:
            return match.group("label")
        href = next(value for value in href_match.group("double", "single", "bare") if value is not None)
        return f"[{match.group('label')}]({href})"

    text = _ANCHOR_RE.sub(_anchor_to_markdown, text)
    text = re.sub(r"(?i)<br\s*/?>", "\n", text)
    text = re.sub(r"(?i)</p>", "\n\n", text)
    text = _CELL_CLOSE_RE.sub(" ", text)
    text = re.sub(_BLOCK_CLOSE_RE, "\n", text)
    text = _TAG_RE.sub("", text)
    text = html.unescape(text)
    text = absolutize(text, base_url)
    lines = "\n".join(map(str.strip, text.splitlines()))
    return re.sub(r"\n\n\n+", "\n\n", lines).strip()


# What may land in RAM for an INLINE result. A saved download is a different
# question entirely: it streams to disk and is bounded by DOWNLOAD_MAX,
# which defaults to unlimited. A 6GB ISO is a normal thing to fetch(save=...).
_DOWNLOAD_MAX_BYTES = 32 * 1024 * 1024
_CHUNK = 256 * 1024
# aria2c splits a body of two of its --min-split-size pieces or more.
_SPLIT_MIN_BYTES = 2 * 1024 * 1024
_SNIFF_BYTES = 4096


def _download_limit(context: ToolContext) -> int | None:
    """The configured save= ceiling, or None for unlimited (the default)."""
    limit = int(getattr(context, "max_download_bytes", 0) or 0)
    return limit if limit > 0 else None


def _chunks(read: Callable[[int], bytes], sock: Any = None, deadline: float | None = None) -> Iterator[bytes]:
    """What ``read(size)`` returns until it is empty. Past ``deadline`` it
    raises TimeoutError, ``sock`` waiting no longer than that."""
    while True:
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            if sock is not None:
                # http.client closes the socket itself once the last byte is in.
                with contextlib.suppress(OSError):
                    sock.settimeout(remaining)
        chunk = read(_CHUNK)
        if not chunk:
            return
        yield chunk


def _body(resp: Any, deadline: float) -> Iterator[bytes]:
    """The body of a urllib response, as it arrives."""
    raw = getattr(getattr(resp, "fp", None), "raw", None)
    return _chunks(getattr(resp, "read1", resp.read), getattr(raw, "_sock", None), deadline)


def _saved(target: Path, content_type: str) -> str:
    if not content_type:
        with target.open("rb") as stream:
            content_type = _guess_file_content_type(target, stream.read(_SNIFF_BYTES + 1))
    return f"SAVED_RESPONSE path={target} size={target.stat().st_size} bytes content-type={content_type}"


def _stream_download(
    chunks: Iterable[bytes],
    target: Path,
    content_type: str,
    context: ToolContext,
    expected_size: int | None = None,
) -> str:
    """Move bytes to disk without ever holding the whole transfer in memory.

    Writes to a hidden sibling and publishes with os.replace, so an interrupted
    or over-limit transfer never leaves a half-file at the name the caller asked
    for. This is what lets max_download_bytes default to unlimited.
    """
    limit = _download_limit(context)
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.parent / f".{target.name}.js-partial-{secrets.token_hex(6)}"
    written = 0
    try:
        with partial.open("xb") as out:
            for chunk in chunks:
                written += len(chunk)
                if limit is not None and written > limit:
                    raise DownloadError(f"response exceeds {limit} byte download limit")
                out.write(chunk)
            if expected_size is not None and written != expected_size:
                raise DownloadError(f"incomplete download: expected {expected_size} bytes, received {written}")
            out.flush()
            # Replacing a file keeps its permissions; a new one gets 0666 less the umask.
            preserve_download_mode(out.fileno(), target)
        context.changed(target)
        with jail.pinned(partial) as whole, jail.pinned(target) as at:
            os.replace(whole, at)
    finally:
        with jail.pinned(partial) as left:
            left.unlink(missing_ok=True)
    return _saved(target, content_type)


_TEXT_MEDIA_TYPES = {
    "application/csv",
    "application/ecmascript",
    "application/javascript",
    "application/json",
    "application/ld+json",
    "application/rtf",
    "application/x-ndjson",
    "application/x-www-form-urlencoded",
    "application/xhtml+xml",
    "application/xml",
}


def _media_type(content_type: str) -> str:
    return content_type.split(";", 1)[0].strip().lower()


def _looks_binary(data: bytes) -> bool:
    sample = data[:_SNIFF_BYTES]
    if b"\x00" in sample:
        return True
    try:
        codecs.getincrementaldecoder("utf-8")().decode(sample, final=len(data) <= _SNIFF_BYTES)
    except UnicodeDecodeError:
        return True
    controls = sum(byte < 32 and byte not in {9, 10, 12, 13} for byte in sample)
    return bool(sample) and controls / len(sample) > 0.30


def _is_text_response(content_type: str, data: bytes) -> bool:
    media_type = _media_type(content_type)
    if media_type.startswith("text/") or media_type in _TEXT_MEDIA_TYPES:
        return True
    if media_type.endswith("+json") or media_type.endswith("+xml"):
        return True
    # Any other type can name text (application/x-sh; a .ts file is
    # "video/mp2t"), so the bytes decide. A PDF may begin with plain ones.
    return not _looks_binary(data) and not data.startswith(b"%PDF-") and bool(data or not media_type)


def _image_mime(path: Path | None, content_type: str, data: bytes) -> str | None:
    media_type = _media_type(content_type)
    if media_type.startswith("image/"):
        return media_type
    detected = detect_visual_mime(path or Path("fetched"), data[:32])
    if detected and detected.startswith("image/"):
        return detected
    return None


def _guess_file_content_type(path: Path, data: bytes) -> str:
    guessed, _encoding = mimetypes.guess_type(path.name)
    detected = detect_visual_mime(path, data[:32])
    if detected:
        return detected
    if _looks_binary(data):
        return "application/octet-stream"
    return guessed or "text/plain"


def _set_header(headers: dict[str, str], name: str, value: str) -> None:
    lowered = name.lower()
    for existing in list(headers):
        if existing.lower() == lowered:
            del headers[existing]
    headers[name] = value


def _normalize_headers(headers: Any, user_agent: str) -> dict[str, str] | str:
    if headers is None:
        headers = {}
    if isinstance(headers, Mapping):
        pairs = [[str(key), "" if value is None else str(value)] for key, value in headers.items()]
    elif isinstance(headers, (list, tuple)):
        pairs = [item.split(":", 1) if isinstance(item, str) else [] for item in headers]
    else:
        return "ERROR: headers must be a mapping or a list of 'Name: value' strings"
    normalized: dict[str, str] = {}
    for pair in pairs:
        if len(pair) != 2:
            return "ERROR: headers list entries must be strings like 'Name: value'"
        name, value = (part.strip() for part in pair)
        if not name or re.search(r"[\r\n]", name + value):
            return "ERROR: headers must not contain empty names or newlines"
        _set_header(normalized, name, value)
    if not any(key.lower() == "user-agent" for key in normalized):
        normalized["User-Agent"] = user_agent
    return normalized


def _request_body(headers: dict[str, str], body: str | None, json_body: Any) -> bytes | str | None:
    if json_body is not None:
        if body is not None:
            return "ERROR: pass either body or json_body, not both"
        if not any(key.lower() == "content-type" for key in headers):
            headers["Content-Type"] = "application/json"
        return json.dumps(json_body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if body is not None:
        return text_or_default(body).encode("utf-8")
    return None


def _download_target(save: str | None, context: ToolContext) -> Path | None:
    return context.resolve_path(save, write=True) if save else None


def _content_length(headers: Any) -> int | None:
    value = headers.get("Content-Length", "")
    return int(value) if value.isdecimal() else None


def _descriptor(kind: str, content_type: str, size: int, truncated: bool) -> str:
    suffix = " [truncated]" if truncated else ""
    return f"{kind} content-type={content_type or 'unknown'} size={size} bytes{suffix}"


def _temp_image_path(mime: str, data: bytes) -> Path:
    suffix = mimetypes.guess_extension(mime) or ".img"
    with tempfile.NamedTemporaryFile(prefix="js-fetch-", suffix=suffix, delete=False, dir=paths.tmp_dir()) as handle:
        handle.write(data)
        return Path(handle.name)


def _format_payload(
    *,
    data: bytes,
    content_type: str,
    raw: bool | None,
    context: ToolContext,
    truncated: bool = False,
    source_path: Path | None = None,
    total_size: int | None = None,
    base_url: str = "",
) -> str:
    size = len(data) if total_size is None else total_size
    image_mime = _image_mime(source_path, content_type, data)
    if image_mime:
        # `truncated` is the text budget; an image arrives here whole, and an
        # image over imagefit's limits is fitted, not refused.
        if context.vision_enabled:
            marker_path = source_path or _temp_image_path(image_mime, data)
            return image_marker(marker_path, image_mime, size, data)
        return _descriptor("IMAGE_RESPONSE", image_mime, size, truncated)

    if not _is_text_response(content_type, data):
        return _descriptor("BINARY_RESPONSE", content_type, size, truncated)

    text = data.decode("utf-8", errors="replace")
    if not raw and "html" in _media_type(content_type):
        text = _html_to_text(text, base_url)
    if truncated:
        # Fetch must retain the tail itself: the generic runtime spill happens
        # after the handler returns, which is too late if only cap+1 bytes were
        # read. Reuse that spill function so fetch has the same directory,
        # content-addressed name, preview, and pointer as every other large tool
        # result. Prefer the ordinary inline cap when it is the tighter bound;
        # this also prevents the runtime from spilling the pointer a second time.
        caps = ((int(getattr(context, "max_tool_result_inline_bytes", 0) or 0), "TOOL_RESULT_INLINE_MAX"),
                (int(context.max_tool_result_bytes), "TOOL_RESULT_MAX"))
        spill_cap, limit_name = min((cap for cap in caps if cap[0] > 0), default=(0, "TOOL_RESULT_MAX"))
        return spill_oversized_result(text, spill_cap, limit_name=limit_name, force=True,
                                      registry=context.tool_registry, spill_dir=context.tool_results_dir)
    return text


def _fetch_file_url(
    url: str,
    *,
    raw: bool | None,
    save_target: Path | None,
    context: ToolContext,
) -> str:
    parsed = urllib.parse.urlparse(url)
    if parsed.netloc and parsed.netloc not in {"localhost", "127.0.0.1"}:
        return f"ERROR: unsupported file:// host {parsed.netloc!r}"
    path = context.resolve_path(urllib.request.url2pathname(parsed.path))
    size = path.stat().st_size
    if save_target is not None:
        # Copying a local file to another path is a transfer, not a read: it
        # streams, so the size of the thing is the caller's business. The
        # head read doubles as the non-regular-file guard.
        head = read_regular_bytes(path, _SNIFF_BYTES + 1)
        content_type = _guess_file_content_type(path, head)
        with path.open("rb") as source:
            return _stream_download(_chunks(source.read), save_target, content_type, context)

    # Read the whole file, not just cap+1: an oversized text response is
    # spilled in full below, and the spill is only honest if the tail was
    # actually read. _DOWNLOAD_MAX_BYTES bounds that so a multi-GB log does
    # not land in RAM, and read_regular_bytes refuses devices/FIFOs whose
    # st_size is 0 and whose read never reaches EOF.
    if size > _DOWNLOAD_MAX_BYTES:
        return f'ERROR: file exceeds {_DOWNLOAD_MAX_BYTES} byte read limit; use save= or fs_read'
    data = read_regular_bytes(path, _DOWNLOAD_MAX_BYTES + 1)
    if len(data) > _DOWNLOAD_MAX_BYTES:
        return f'ERROR: file exceeds {_DOWNLOAD_MAX_BYTES} byte read limit; use save= or fs_read'
    truncated = len(data) > context.max_tool_result_bytes
    content_type = _guess_file_content_type(path, data)
    return _format_payload(
        data=data,
        content_type=content_type,
        raw=raw,
        context=context,
        truncated=truncated,
        source_path=path,
        total_size=size,
        base_url=url,
    )


# How much of an error response the model sees: an API's own words, whole; of
# a web page, which is mostly menus, the first line's worth.
_ERROR_BODY_MAX = 16 * 1024
_ERROR_PAGE_READ_MAX = 256 * 1024
_ERROR_PAGE_WORDS = 300
# A script or style, closed or cut off, and the tags of a link.
_ERROR_PAGE_UNSHOWN_RE = re.compile(r"(?is)<(script|style)\b.*?(?:</\1\s*>|\Z)|</?a\b[^>]*>")

# What a status means to the one who asked; one not here is told by its class.
_STATUS_MEANS = {
    304: "it has not changed since the copy you named",
    400: "the server cannot make sense of the request",
    403: "the server refuses this request",
    404: "there is nothing at this URL",
    405: "the server does not take {method} here",
    407: "the proxy wants a login",
    408: "the server gave up on a slow request",
    410: "it was here and is gone for good",
    429: "it was asked too often",
    451: "it may not be shown where you are",
}
_DOWN = frozenset({502, 503, 504, *range(520, 528), 530})  # 52x: Cloudflare cannot reach the site

# A User-Agent in a browser's form, which still names js: web firewalls refuse
# any other. It is not the stock one, because Anubis (kernel.org,
# freedesktop.org, archlinux.org) gives a Mozilla a puzzle to run, not the page.
_BROWSER_FORM = "Mozilla/5.0 (X11; Linux x86_64) {agent}"


def _is_page(headers: Any) -> bool:
    return "html" in _media_type(headers.get("Content-Type", ""))


def _refuses_the_agent(exc: urllib.error.HTTPError) -> bool:
    """Whether a web firewall may have refused the request for its User-Agent.
    Cloudflare's check (`cf-mitigated`) refuses every program."""
    if exc.code == 405:
        return "x-amzn-waf-action" in exc.headers
    return (exc.code == 403 and _is_page(exc.headers)
            and "cf-mitigated" not in exc.headers and "Retry-After" not in exc.headers)


def _answer(url: str, data: bytes | None, headers: dict[str, str], method: str, timeout_s: float,
            context: ToolContext, opened: Connections) -> Any:
    """The server's answer. A firewall that refuses js's own User-Agent is
    asked once more under `_BROWSER_FORM`; ``headers`` keeps the one that got
    the answer."""
    deadline = time.monotonic() + timeout_s
    try:
        return urlopen(urllib.request.Request(url, data=data, headers=headers, method=method), timeout_s, opened)
    except urllib.error.HTTPError as exc:
        own = headers.get("User-Agent") == context.user_agent and not context.user_agent.startswith("Mozilla")
        if not own or data is not None or method not in {"GET", "HEAD"} or not _refuses_the_agent(exc):
            raise
        exc.close()
    headers["User-Agent"] = _BROWSER_FORM.format(agent=context.user_agent)
    return urlopen(urllib.request.Request(url, headers=headers, method=method),
                   max(0.001, deadline - time.monotonic()), opened)


def _can_browse(context: ToolContext) -> bool:
    """Whether the model can call `browse`, now or once it has loaded it."""
    registry = current_registry() or context.tool_registry
    return registry is not None and (
        "browse" in registry.by_name or '"native:browse"' in getattr(registry, "unavailable_errors", {}).get("browse", ""))


def _status_line(code: int, headers: Any, *, reason: str = "", method: str = "GET", keyed: bool = False,
                 context: ToolContext) -> str:
    """An HTTP status in one line: what it means here, and what to do next
    where that is known. ``keyed`` is whether the request carried a login."""
    if code in {301, 302, 303, 307, 308}:
        why = "it redirects in a circle" if "infinite loop" in reason else "it redirects where fetch cannot follow"
        reason = ""
    elif code == 401:
        why = "the login or key it was sent is not accepted" if keyed else "it wants a login or a key; send one with headers="
    elif "cf-mitigated" in headers:
        why = "Cloudflare lets only a person's browser in" + ("; it refuses browse too" if _can_browse(context) else "")
    else:
        why = _STATUS_MEANS.get(code) or (
            "the server is down or overloaded" if code in _DOWN else
            "the server failed, not the request" if code >= 500 else "the server does not accept the request")
        if "x-amzn-waf-action" in headers:
            why = _STATUS_MEANS[403]
        if (code == 403 or "x-amzn-waf-action" in headers) and method == "GET" and _is_page(headers) and _can_browse(context):
            why += "; browse, which is a browser, may get it"
    wait = (headers.get("Retry-After") or "").strip()
    if wait and wait != "0":
        why += f"; it asks to wait {msgs.duration(int(wait))}" if wait.isdecimal() else f"; it asks to wait until {wait}"
    if not reason:
        with contextlib.suppress(ValueError):
            reason = http.HTTPStatus(code).phrase
    return f"ERROR: HTTP {code} {' '.join(reason.split())}".rstrip() + ": " + why.format(method=method)


def _http_error_text(exc: urllib.error.HTTPError, *, method: str, raw: bool, headers: dict[str, str],
                     context: ToolContext) -> str:
    """An HTTP error as the model reads it: the status in one line, with the
    first words of the page the server sent; or an API's body whole under it,
    which is what says why the request failed. ``raw`` asks for a page whole."""
    line = _status_line(exc.code, exc.headers, reason=str(exc.reason or ""), method=method,
                        keyed=bool(credentials(headers)), context=context)
    try:
        sent = exc.read(_ERROR_PAGE_READ_MAX) or b""
    except Exception:  # noqa: BLE001 - the status alone is still worth returning
        sent = b""
    if not raw and (_is_page(exc.headers) or sent.lstrip()[:14].lower().startswith((b"<html", b"<!doctype html"))):
        shown = _ERROR_PAGE_UNSHOWN_RE.sub(" ", sent.decode("utf-8", errors="replace"))
        words = " ".join(_html_to_text(shown, "").split())
        return f"{line}. The page says: {elide(words, _ERROR_PAGE_WORDS)}" if words else line
    body = sent[:_ERROR_BODY_MAX].decode("utf-8", errors="replace").strip()
    if len(sent) > _ERROR_BODY_MAX:
        body += f"\n[error body cut at {_ERROR_BODY_MAX} bytes]"
    return f"{line}\n{body}" if body else line


def _timeout_text(host: str, *, save: bool, answered: bool, resumes: bool, context: ToolContext) -> str:
    """The time limit that ran out, and what waits longer or goes on."""
    seconds, name = ((context.download_timeout_s, "DOWNLOAD_TIMEOUT") if save
                     else (context.fetch_timeout_s, "FETCH_TIMEOUT"))
    what = f"{host} was not done sending after" if answered else f"{host} sent no answer in"
    line = f"ERROR: timed out: {what} {seconds:g} s ({name})"
    if resumes:
        return f"{line}; the same call again goes on from what it has"
    if not save and context.download_timeout_s > context.fetch_timeout_s:
        return f"{line}; with save= it gets {context.download_timeout_s:g} s"
    return line


def _connection_text(exc: Exception, host: str, answered: bool) -> str | None:
    """Why no whole answer came from ``host``; None when ``exc`` says something else."""
    why = exc.reason if isinstance(exc, urllib.error.URLError) else exc
    if isinstance(why, str):
        return f"ERROR: {why}"
    if isinstance(why, socket.gaierror):
        if why.errno in (socket.EAI_NONAME, getattr(socket, "EAI_NODATA", None)):
            return f"ERROR: no such host: {host}"
        return f"ERROR: could not look up {host}: {why.strerror}"
    if isinstance(why, ssl.SSLCertVerificationError):
        return f"ERROR: the certificate of {host} is not trusted: {why.verify_message}"
    if isinstance(why, ssl.SSLError):
        return f"ERROR: no TLS connection to {host}: {why.reason or why}"
    if isinstance(why, ConnectionRefusedError):
        return f"ERROR: {host} refused the connection: nothing answers on that port"
    if isinstance(why, (ConnectionError, http.client.IncompleteRead, http.client.BadStatusLine)):
        return f"ERROR: {host} closed the connection {'before it was done sending' if answered else 'without an answer'}"
    if isinstance(why, OSError) and why.errno in (errno.ENETUNREACH, errno.EHOSTUNREACH):
        return f"ERROR: no route to {host}: {why.strerror}"
    return None


def _ascii_url(url: str) -> str:
    """``url`` as a request can carry it: a space or a letter outside ASCII
    escaped, what is escaped already left alone."""
    if url.isascii() and not re.search(r"[\x00-\x20\x7f]", url):
        return url
    parts = urllib.parse.urlsplit(url)
    with contextlib.suppress(UnicodeError):
        parts = parts._replace(netloc=parts.netloc.encode("idna").decode("ascii"))
    return urllib.parse.urlunsplit(parts._replace(**{
        name: urllib.parse.quote(getattr(parts, name), safe=string.punctuation) for name in ("path", "query", "fragment")}))


def fetch(
    url: str,
    raw: bool | None = False,
    method: str | None = "GET",
    headers: Any = None,
    body: str | None = None,
    json_body: Any = None,
    save: str | None = None,
    context: ToolContext | None = None,
    *,
    download_resolver=None,
) -> str:
    if context is None:
        return "ERROR: missing ToolContext"
    with connections(context) as opened:
        result = _fetch(url, raw, method, headers, body, json_body, save, context, opened,
                        resolve_binary if download_resolver is None else download_resolver)
        return "ERROR: cancelled" if opened.stopped and result.startswith("ERROR: ") else result


def _fetch(
    url: str, raw: bool | None, method: str | None, headers: Any, body: str | None, json_body: Any,
    save: str | None, context: ToolContext, opened: Connections, resolver: Callable[[str], str | None],
) -> str:
    timeout_s = context.download_timeout_s if save else context.fetch_timeout_s
    answered = False
    try:
        method_name = (text_or_default(method, "GET") or "GET").upper()
        normalized_headers = _normalize_headers(headers, context.user_agent)
        if isinstance(normalized_headers, str):
            return normalized_headers
        data = _request_body(normalized_headers, body, json_body)
        if isinstance(data, str):
            return data
        save_target = _download_target(save, context)
        url = urllib.parse.unwrap(url)
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme not in {"http", "https", "file"}:
            return f"ERROR: unsupported URL scheme {parsed.scheme!r}; expected http, https, or file"
        if parsed.scheme == "file":
            if method_name != "GET":
                return "ERROR: file:// fetch only supports GET"
            return _fetch_file_url(url, raw=raw, save_target=save_target, context=context)

        url = _ascii_url(url)
        deadline = time.monotonic() + timeout_s
        with _answer(url, data, normalized_headers, method_name, timeout_s, context, opened) as resp:
            answered = True
            content_type = resp.headers.get("Content-Type", "")
            length = _content_length(resp.headers) if method_name != "HEAD" else None
            response_url = str(getattr(resp, "geturl", lambda: url)() or url)
            too_large = (f"ERROR: response exceeds {_DOWNLOAD_MAX_BYTES} byte inline read limit; "
                         "use save= to stream the full response to disk")
            if save_target is None and (length or 0) > _DOWNLOAD_MAX_BYTES:
                return too_large
            aria2c = None
            if method_name == "GET" and data is None and (length or 0) >= _SPLIT_MIN_BYTES:
                aria2c = resolver(ARIA2_EXECUTABLE)
                if aria2c is None:
                    warn_urllib_fallback("fetch(save=...)" if save else "fetch() response transfer", emit=output.notice)
            if aria2c is None and save_target is not None:
                return _stream_download(_body(resp, deadline), save_target, content_type, context,
                                        expected_size=length)
            payload = bytearray()
            for chunk in _body(resp, deadline) if aria2c is None else ():
                payload += chunk
                if len(payload) > _DOWNLOAD_MAX_BYTES:
                    return too_large
            if aria2c is None and length is not None and len(payload) != length:
                raise DownloadError(f"incomplete response: expected {length} bytes, received {len(payload)}")
        if aria2c is not None:
            # aria2c downloads in pieces, faster where a server limits each
            # connection, and resumes what an earlier save left unfinished. It
            # sends its headers wherever it is redirected, so it is given the
            # URL that answered, and only what that server may see.
            if not same_server(url, response_url):
                for name in credentials(normalized_headers):
                    del normalized_headers[name]
            with tempfile.TemporaryDirectory(prefix="js-fetch-", dir=paths.tmp_dir()) as unsaved:
                target = save_target or Path(unsaved) / "response"
                # aria2c opens its files by name, where a jailed program could put a link:
                # it gets a place out of the jail's sight, the same at the next call to go on from.
                jailed = save_target is not None and jail.active() is not None
                if jailed:
                    target = paths.tmp_dir() / f"js-fetch-{hashlib.sha256(bytes(save_target)).hexdigest()[:24]}" / "response"
                download_with_aria2(
                    aria2c,
                    response_url,
                    target,
                    timeout_s=timeout_s if save_target else deadline - time.monotonic(),
                    headers=normalized_headers,
                    max_bytes=_download_limit(context) if save_target else _DOWNLOAD_MAX_BYTES,
                    before_publish=lambda: context.changed(save_target) if save_target and not jailed else None,
                    stoppable=context.stoppable,
                    known_as=url,
                )
                if jailed:
                    with target.open("rb") as whole:
                        shutil.rmtree(target.parent)
                        return _stream_download(_chunks(whole.read), save_target, content_type, context, expected_size=length)
                if save_target is not None:
                    return _saved(save_target, content_type)
                payload += target.read_bytes()
        return _format_payload(data=bytes(payload), content_type=content_type, raw=raw, context=context,
                               truncated=len(payload) > context.max_tool_result_bytes, base_url=response_url)
    except DownloadError as exc:
        if isinstance(exc, DownloadTimeout):
            return _timeout_text(opened.host, save=bool(save), answered=True, resumes=bool(save), context=context)
        if exc.status is None:
            return f"ERROR: {exc}"
        return (_status_line(exc.status, {}, keyed=bool(credentials(normalized_headers)), context=context)
                + ". It answered the first request and refused aria2c, which asks for the file in pieces")
    except urllib.error.HTTPError as exc:
        return _http_error_text(exc, method=method_name, raw=bool(raw), headers=normalized_headers, context=context)
    except Exception as exc:  # noqa: BLE001
        host = opened.host or urllib.parse.urlsplit(url).netloc.rpartition("@")[2]
        if isinstance(getattr(exc, "reason", exc), TimeoutError):
            return _timeout_text(host, save=bool(save), answered=answered, resumes=False, context=context)
        return _connection_text(exc, host, answered) or f"ERROR: {type(exc).__name__}: {exc}"


def _fetch_is_read_only(args: dict[str, Any]) -> bool:
    """A GET or HEAD that saves nothing."""
    method = (text_or_default(args.get("method"), "GET") or "GET").upper()
    return method in {"GET", "HEAD"} and not args.get("save")


def tools() -> tuple[Tool, ...]:
    return (
        Tool(
            "fetch",
            load_description("fetch"),
            fetch,
            {
                "url": {"type": "string"},
                "raw": {"type": "boolean", "default": False},
                "method": {"type": "string", "default": "GET"},
                "headers": {
                    "anyOf": [
                        {"type": "object", "additionalProperties": {"type": "string"}},
                        {"type": "array", "items": {"type": "string"}},
                    ]
                },
                "body": {"type": "string"},
                "json_body": {"type": "object", "additionalProperties": True},
                "save": {"type": "string"},
            },
            required=("url",),
            read_only_when=_fetch_is_read_only,
            presentation=Presentation(key=("url",), counts="page"),
        ),
    )
