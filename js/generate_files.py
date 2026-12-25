"""Local media: the files a request sends, and the artifacts written."""
from __future__ import annotations

import base64
import io
import mimetypes
import struct
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from . import atomic, jail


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
        return name, jail.named(Path(self.source)).read_bytes(), mime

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


def image_bytes(data, fmt):
    """``data``, an image Pillow can decode whole, in format ``fmt``."""
    fmt = {"jpg": "JPEG"}.get(fmt, fmt.upper())
    from PIL import Image, ImageSequence

    with Image.open(io.BytesIO(data)) as img:
        for frame in ImageSequence.Iterator(img):
            frame.load()
        if img.format == fmt:
            return data
        img.seek(0)
        out = io.BytesIO()
        (img.convert("RGB") if fmt == "JPEG" else img).save(out, format=fmt)
    return out.getvalue()


def check_video(data):
    """Refuse what is not a whole MP4 with a video track. An MP4 is a run of
    boxes, each saying its size, so a file cut off ends inside one."""
    data, boxes = memoryview(data), {}
    try:
        while data:
            size, kind = struct.unpack_from(">I4s", data)
            header = 8
            if size == 1:
                size, = struct.unpack_from(">Q", data, 8)
                header = 16
            size = size or len(data)
            if not header <= size <= len(data):
                raise ValueError("a box runs past the end of the file")
            boxes[kind] = boxes.get(kind) or data[header:size]
            data = data[size:]
    except (struct.error, ValueError) as exc:
        raise ValueError("expected an MP4 video artifact") from exc
    # b"vide" is the handler a video track names.
    if not (boxes.get(b"ftyp") and boxes.get(b"mdat") and b"vide" in bytes(boxes.get(b"moov", b""))):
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
        with jail.pinned(path) as at:
            atomic.write(at, data, mode=0o600)
    return None
