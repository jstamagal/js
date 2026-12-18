"""Local media inputs, output naming and atomic publication."""
from __future__ import annotations

import base64
import io
import ipaddress
import json
import mimetypes
import os
import socket
import struct
import tempfile
import threading
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import getproxies

import httpcore
import httpx


@dataclass(frozen=True)
class Asset:
    source: str

    def __post_init__(self):
        if not self.remote and not Path(self.source).is_file():
            raise ValueError(f"input file does not exist: {self.source}")

    @property
    def remote(self):
        return self.source.startswith(("http://", "https://"))

    def upload(self, client):
        name = Path(urlsplit(self.source).path if self.remote else self.source).name
        mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
        if self.remote:
            r = client.get(self.source, follow_redirects=True)
            r.raise_for_status()
            return name, r.content, r.headers.get("content-type", mime)
        return name, Path(self.source).read_bytes(), mime

    def url(self, client):
        if self.remote:
            return self.source
        _, data, mime = self.upload(client)
        return f"data:{mime};base64," + base64.b64encode(data).decode("ascii")


@dataclass(frozen=True)
class InlineImage(Asset):
    """A Gemini inlineData part."""


def destinations(a):
    text = a.op == "stt" or a.list_voices
    default = {"image": "png", "video": "mp4", "tts": "mp3", "music": "mp3", "sfx": "mp3",
               "stt": "json" if a.timestamps or a.diarize else "txt"}[a.kind]
    if a.list_voices:
        default = "json"
    suffix = Path(a.output or "").suffix.lstrip(".").lower()
    fmt = (a.format or suffix or default).lower()
    ext = fmt.split("_")[0] if a.kind in {"music", "sfx", "tts"} else fmt
    if not ext.isalnum():
        raise ValueError(f"invalid output format {fmt!r}")
    alias = {"jpg": "jpeg", "wave": "wav", "text": "txt"}
    if suffix and alias.get(suffix, suffix) != alias.get(ext, ext):
        raise ValueError("--format and output filename extension disagree")
    if text and fmt not in ({"json"} if a.list_voices or a.timestamps or a.diarize else {"txt", "text", "json"}):
        raise ValueError("use JSON to retain transcript metadata or voice listings, or txt for plain transcription")
    if a.kind == "video" and fmt != "mp4":
        raise ValueError("video output requires mp4")
    path = Path(a.output or ("-" if text else "out." + ext))
    path = path if path == Path("-") else a.base / path
    count = a.count or 1
    if count > 1 and path == Path("-"):
        raise ValueError("-o - takes one artifact")
    outputs = ([path] if count == 1 else
               [path.with_name(f"{path.stem}-{i:03}{path.suffix}") for i in range(1, count + 1)])
    if a.submit_only:
        return fmt, []
    outputs = [dest if dest == Path("-") else a.writable(dest) for dest in outputs]
    for dest in outputs:
        if dest == Path("-"):
            continue
        if not dest.parent.is_dir():
            raise ValueError(f"output directory does not exist: {dest.parent}")
        if dest.is_dir():
            raise ValueError(f"output is a directory: {dest}")
    return fmt, outputs


# GIF89a fixed-size headers for graphic control, plain text and application extensions.
_GIF_EXTENSION_HEADERS = {0xF9: 4, 0x01: 12, 0xFF: 11}


def _gif_blocks_complete(data: bytes) -> bool:
    """Check block lengths and terminators through the GIF trailer."""
    def color_table_size(flags: int) -> int:
        return 3 * (2 << (flags & 7)) if flags & 0x80 else 0

    if len(data) < 13:
        return False
    pos = 13 + color_table_size(data[10])
    while pos < len(data):
        block = data[pos]
        if block == 0x3B:  # Trailer
            return True
        if block == 0x21 and pos + 2 < len(data):
            label = data[pos + 1]
            pos += 2
            header_size = _GIF_EXTENSION_HEADERS.get(label)
            if header_size is not None:
                if data[pos] != header_size:
                    return False
                pos += 1 + header_size
                if label == 0xF9 and data[pos:pos + 1] != b"\x00":
                    return False
        elif block == 0x2C and pos + 10 < len(data):  # Image descriptor
            # Skip the descriptor, optional local color table and LZW code size.
            pos += 11 + color_table_size(data[pos + 9])
        else:
            return False
        while pos < len(data) and data[pos]:
            pos += 1 + data[pos]
        pos += 1  # Zero-length sub-block terminates this block.
    return False


def image_bytes(data, fmt):
    fmt = {"jpg": "JPEG"}.get(fmt, fmt.upper())
    from PIL import Image, ImageSequence

    # Verify the container, then decode its frames before publishing the bytes.
    source = io.BytesIO(data)
    with Image.open(source) as img:
        img.verify()
        if img.format == "PNG":
            # Pillow stops at the IEND header, before its checksum.
            end = source.tell()
            if data[end - 8:end + 4] != bytes.fromhex("00000000 49454e44 ae426082"):
                raise ValueError("invalid PNG end chunk")
    source.seek(0)
    out = io.BytesIO()
    with Image.open(source) as img:
        for frame in ImageSequence.Iterator(img):
            frame.load()
        if img.format == "GIF" and not _gif_blocks_complete(data):
            raise ValueError("invalid or incomplete GIF blocks")
        if img.format == fmt:
            return data
        img.seek(0)
        img = img.convert("RGB") if fmt == "JPEG" else img
        img.save(out, format=fmt)
    return out.getvalue()


def mp4_boxes(data):
    while len(data) >= 8:
        size, kind = struct.unpack_from(">I4s", data)
        header = 8
        if size == 1 and len(data) >= 16:
            size, = struct.unpack_from(">Q", data, 8)
            header = 16
        elif size == 0:
            size = len(data)
        if not header <= size <= len(data):
            raise ValueError("invalid MP4 box size")
        yield kind, data[header:size]
        data = data[size:]
    if data:
        raise ValueError("truncated MP4 box")


def mp4_has_video(movie):
    for kind, track in mp4_boxes(movie):
        if kind != b"trak":
            continue
        for kind, media in mp4_boxes(track):
            if kind == b"mdia" and any(
                field == b"hdlr" and value[8:12] == b"vide" for field, value in mp4_boxes(media)
            ):
                return True
    return False


def check_video(data):
    boxes = {"format": False, "video": False, "samples": False}
    try:
        for kind, payload in mp4_boxes(memoryview(data)):
            if kind == b"ftyp":
                boxes["format"] |= len(payload) >= 8
            elif kind == b"moov":
                boxes["video"] |= mp4_has_video(payload)
            elif kind == b"mdat":
                boxes["samples"] |= bool(payload)
    except ValueError as exc:
        raise ValueError("expected an MP4 video artifact") from exc
    if not all(boxes.values()):
        raise ValueError("expected an MP4 video artifact")


def save(outputs, results, fmt, a):
    """Write ``results`` to ``outputs``, each whole or not at all; the
    artifact for stdout (`-`) is returned instead, else None."""
    if len(results) != len(outputs):
        raise ValueError(f"endpoint returned {len(results)} artifacts for {len(outputs)} outputs")
    staged = []
    try:
        for path, data in zip(outputs, results, strict=True):
            if not data:
                raise ValueError("endpoint returned an empty artifact")
            if a.kind == "image":
                data = image_bytes(data, fmt)
            elif a.kind == "video":
                check_video(data)
            if path == Path("-"):
                return data
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
                staged.append((Path(f.name), path))
                f.write(data)
        for tmp, path in staged:
            os.replace(tmp, path)
    finally:
        for tmp, _ in staged:
            tmp.unlink(missing_ok=True)
    return None


def pretty(value):
    return (json.dumps(value, indent=2, ensure_ascii=False) + "\n").encode()


def cost_ticks(data):
    """The cost a response reports in `usage.cost_in_usd_ticks` (xAI; 10**10 ticks to the dollar), else None."""
    usage = data.get("usage") if isinstance(data, dict) else None
    ticks = usage.get("cost_in_usd_ticks") if isinstance(usage, dict) else None
    return ticks if type(ticks) is int and ticks >= 0 else None


def dollars(ticks):
    whole, _, frac = format(Decimal(ticks).scaleb(-10).normalize(), "f").partition(".")
    return f"${whole}.{frac.ljust(2, '0')}"


class Charged(ValueError):
    """A failed request whose response reports a charge."""

    def __init__(self, ticks, where, detail):
        self.ticks = ticks
        if "moderat" in detail.lower():
            first = f"the provider's content filter rejected the result after generating it ({where}: {detail})"
        else:
            first = f"endpoint returned {where}: {detail}"
        super().__init__(f"{first}\nthe provider reported charging {dollars(ticks)} for it")


def error_detail(data, context=None):
    error = data.get("error")
    if isinstance(error, dict):
        code, message = error.get("code") or data.get("code"), error.get("message")
    else:
        code, message = data.get("code"), error or data.get("message")
    parts = [str(part) for part in (code, message) if part]
    detail = ": ".join(parts) if parts else json.dumps(data, ensure_ascii=False)[:2000]
    return f"{context}: {detail}" if context else detail


def refusal(data, where):
    """Charged for a failure body that reports a cost, else None."""
    ticks = cost_ticks(data)
    return Charged(ticks, where, error_detail(data)) if ticks is not None else None


def checked(response):
    if response.is_error:
        try:
            charged = refusal(response.json(), f"HTTP {response.status_code}")
        except ValueError:
            charged = None
        if charged:
            raise charged
        raise ValueError(f"endpoint returned HTTP {response.status_code}: {response.text[:2000]}")
    response.raise_for_status()
    return response


def resolved_addresses(url):
    try:
        answers = socket.getaddrinfo(url.raw_host.decode("ascii"), url.port, type=socket.SOCK_STREAM)
        addresses = list(dict.fromkeys(ipaddress.ip_address(answer[4][0]) for answer in answers))
    except (OSError, ValueError) as exc:
        raise ValueError(f"cannot resolve artifact host: {url}") from exc
    if not addresses:
        raise ValueError(f"cannot resolve artifact host: {url}")
    return addresses


def public_address(address):
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped:
            address = address.ipv4_mapped
        elif address.is_site_local or address in ipaddress.IPv6Network("64:ff9b::/96"):
            return False
    return address.is_global and not (address.is_multicast or address.is_reserved)


def record_peer(response):
    # Capture the peer while the response still holds its connection.
    stream = response.extensions.get("network_stream")
    if stream is not None:
        try:
            peer = stream.get_extra_info("server_addr")
        except OSError:
            return
        if peer:
            response.extensions["generate_peer"] = (ipaddress.ip_address(peer[0]), peer[1])


def local_endpoint(response):
    address, port = response.extensions.get("generate_peer", (None, None))
    origin = response.url
    if address is None or public_address(address) or port != endpoint_port(origin):
        return False
    # A proxy's TCP peer can also be on the local network.
    proxies = getproxies()
    try:
        for key in (origin.scheme, "all"):
            if proxy := proxies.get(key):
                proxy_url = httpx.URL(proxy if "://" in proxy else "http://" + proxy)
                if port == endpoint_port(proxy_url) and address in resolved_addresses(proxy_url):
                    return False
        return address in resolved_addresses(origin)
    except ValueError:
        return False


def endpoint_port(url):
    return url.port or {"http": 80, "https": 443, "socks5": 1080, "socks5h": 1080}.get(url.scheme)


class Network(httpcore.SyncBackend):
    """The connections of one run, for stopping it from another thread.

    `client` makes an httpx client whose connections this backend opens and
    keeps; `abort` shuts their sockets down, so a request blocked on one fails
    at once, and every connection asked for after it fails. Closing a client
    does not do this: a socket closed while another thread reads it leaves that
    read waiting for the server.
    """

    def __init__(self):
        self.aborted = threading.Event()
        self._streams = []
        self._lock = threading.Lock()

    def client(self, **kwargs):
        client = httpx.Client(**kwargs)
        # httpx takes no network backend, so each pool's is set here, the
        # proxies' mounted from the environment included.
        for transport in (client._transport, *client._mounts.values()):
            pool = getattr(transport, "_pool", None)
            if isinstance(pool, httpcore.ConnectionPool):
                pool._network_backend = self
        return client

    def keep(self, stream):
        with self._lock:
            self._streams.append(stream)
        if self.aborted.is_set():
            stream.close()
            raise httpcore.ConnectError("cancelled")
        return stream

    def connect_tcp(self, *args, **kwargs):
        return self.keep(_KeptStream(super().connect_tcp(*args, **kwargs), self))

    def abort(self):
        self.aborted.set()
        with self._lock:
            streams = list(self._streams)
        for stream in streams:
            try:
                socket.socket.shutdown(stream.get_extra_info("socket"), socket.SHUT_RDWR)
            except OSError:  # closed already, or detached into its TLS stream
                pass


class _KeptStream(httpcore.NetworkStream):
    """A connection of a `Network`; the TLS stream it becomes is kept too."""

    def __init__(self, stream, network):
        self.stream, self.network = stream, network

    def read(self, max_bytes, timeout=None):
        return self.stream.read(max_bytes, timeout)

    def write(self, buffer, timeout=None):
        self.stream.write(buffer, timeout)

    def close(self):
        self.stream.close()

    def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        return self.network.keep(_KeptStream(self.stream.start_tls(ssl_context, server_hostname, timeout),
                                             self.network))

    def get_extra_info(self, info):
        return self.stream.get_extra_info(info)


def public_get(client, url, headers, network):
    addresses = resolved_addresses(url)
    if not all(public_address(address) for address in addresses):
        raise ValueError(f"artifact URL resolves to a non-public address: {url}")

    # Use the checked IP for TCP and the URL hostname for HTTP and TLS.
    request = client.build_request("GET", url, headers=headers,
                                   extensions={"sni_hostname": url.raw_host.decode("ascii")})
    request.headers["Host"] = url.netloc.decode("ascii")
    verify = httpx.create_ssl_context() if url.scheme == "https" else True
    with network.client(timeout=client.timeout, trust_env=False, verify=verify) as direct:
        for address in addresses:
            request.url = url.copy_with(host=str(address))
            try:
                response = direct.send(request, follow_redirects=False)
                break
            except (httpx.ConnectError, httpx.ConnectTimeout):
                if address == addresses[-1]:
                    raise
        request.url = url
        client.cookies.extract_cookies(response)
        return response


def download(client, url, source, headers, network):
    origin = source.url
    dest = origin.join(url)
    local = local_endpoint(source)
    # Compare each hop to the endpoint so its custom headers stay on its origin.
    for _ in range(10):
        if dest.scheme not in {"http", "https"} or not dest.host or dest.userinfo:
            raise ValueError(f"invalid artifact URL: {dest}")
        same_origin = (dest.scheme, dest.host, dest.port) == (origin.scheme, origin.host, origin.port)
        request_headers = headers if same_origin else {}
        if local:
            response = client.get(dest, headers=request_headers, follow_redirects=False)
        else:
            response = public_get(client, dest, request_headers, network)
        if not response.is_redirect:
            return checked(response).content
        dest = dest.join(response.headers["location"])
    raise ValueError(f"too many artifact redirects: {dest}")
