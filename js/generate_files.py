"""Local media: the files a request sends, and the artifacts written."""
from __future__ import annotations

import base64
import io
import mimetypes
import struct
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from . import atomic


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

    def wire(self, client):
        """This file as a JSON field: its URL, or its bytes in a data: URL."""
        if self.remote:
            return self.source
        _, data, mime = self.upload(client)
        return f"data:{mime};base64," + base64.b64encode(data).decode("ascii")


class InlineImage(Asset):
    """A Gemini inlineData part."""

    def wire(self, client):
        _, data, mime = self.upload(client)
        return {"inlineData": {"mimeType": mime, "data": base64.b64encode(data).decode("ascii")}}


def fill(value, leaf):
    """``value``, a request's fields, with ``leaf(asset)`` for each `Asset` in it."""
    if isinstance(value, Asset):
        return leaf(value)
    if isinstance(value, dict):
        return {k: fill(v, leaf) for k, v in value.items()}
    if isinstance(value, list):
        return [fill(v, leaf) for v in value]
    return value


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


def save(outputs, results, a):
    """Write ``results`` to ``outputs``, none before all of them are known to
    be good; the artifact for stdout (`-`) is returned instead, else None."""
    if len(results) != len(outputs):
        raise ValueError(f"endpoint returned {len(results)} artifacts for {len(outputs)} outputs")
    if not all(results):
        raise ValueError("endpoint returned an empty artifact")
    if a.kind == "image":
        results = [image_bytes(data, a.fmt) for data in results]
    elif a.kind == "video":
        for data in results:
            check_video(data)
    if outputs == [Path("-")]:
        return results[0]
    for path, data in zip(outputs, results, strict=True):
        atomic.write(path, data, mode=0o600)
    return None
