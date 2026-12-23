"""Pixel-level browser probing with Playwright, screenshots, and WebGL."""

from __future__ import annotations

import functools
import html
import http.server
import io
import json
import re
import socketserver
import threading
import time
import uuid
from collections import Counter
from pathlib import Path
from typing import Any
from urllib.parse import quote

from .. import jail, paranoid, paths, settings as _settings
from .core import Tool, ToolContext
from .descriptions import load_description
from .sanitize import int_or_default, text_or_default

GL_ARGS = (
    "--use-angle=vulkan",
    "--hide-scrollbars",
    "--mute-audio",
)


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *args: Any, context: ToolContext | None = None, **kwargs: Any) -> None:
        self.context = context
        super().__init__(*args, **kwargs)

    def send_head(self) -> Any:
        try:
            root = Path(self.directory).resolve()
            target = Path(self.translate_path(self.path))
            if target.is_dir():
                for name in ("index.html", "index.htm"):
                    index = target / name
                    if index.is_file():
                        target = index
                        break
            if not target.resolve().is_relative_to(root):
                self.send_error(403)
                return None
            if self.context is not None:
                self.context.resolve_path(target)
        except jail.JailError:
            self.send_error(403)
            return None
        except (OSError, RuntimeError):
            self.send_error(404)
            return None
        return super().send_head()

    def list_directory(self, path: str) -> Any:
        if self.context is None:
            return super().list_directory(path)
        try:
            entries = sorted(Path(path).iterdir(), key=lambda entry: entry.name.lower())
        except OSError:
            self.send_error(404)
            return None
        links = []
        for entry in entries:
            try:
                self.context.resolve_path(entry)
            except jail.JailError:
                continue
            name = entry.name + ("/" if entry.is_dir() else "")
            links.append(f'<li><a href="{quote(name)}">{html.escape(name)}</a></li>')
        body = ("<!DOCTYPE html><html><head><meta charset=\"utf-8\">"
                "<title>Directory listing</title></head><body><ul>"
                + "".join(links) + "</ul></body></html>").encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        return io.BytesIO(body)

    def do_GET(self) -> None:
        if self.path.partition("?")[0] == "/favicon.ico":
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        super().do_GET()

    def log_message(self, *_args: object) -> None:
        pass


class _ThreadingServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True
    daemon_threads = True


def _start_local_server(path: Path, *, context: ToolContext | None = None) -> tuple[_ThreadingServer, str, Path]:
    root = path if path.is_dir() else path.parent
    index = "" if path.is_dir() else quote(path.name)
    handler = functools.partial(_QuietHandler, directory=str(root), context=context)
    server = _ThreadingServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}/{index}", root


def _rgb_pixels(image: Any) -> Any:
    data = iter(image.tobytes())
    return zip(data, data, data, strict=True)


def _frame_metrics(png: bytes) -> tuple[dict[str, Any], Any]:
    try:
        from PIL import Image
    except ImportError as exc:
        raise RuntimeError('browser_probe image analysis needs Pillow, the `vision` extra; run `just install`') from exc

    image = Image.open(io.BytesIO(png)).convert("RGB")
    counts = Counter(
        ((red >> 3) << 10) | ((green >> 3) << 5) | (blue >> 3)
        for red, green, blue in _rgb_pixels(image)
    )
    pixels = image.width * image.height
    return (
        {
            "dimensions": [image.width, image.height],
            "dominant_color_share": round(max(counts.values()) / pixels, 4),
            "unique_colors": len(counts),
        },
        image,
    )


def _changed_pct(
    before: Any,
    after: Any,
    before_region: str | None,
    after_region: str,
) -> tuple[float | None, str | None]:
    if before is None:
        return None, "no_previous_frame"
    if before_region != after_region:
        return None, "region_changed"
    if after is None or before.size != after.size:
        return None, "dimensions_changed"
    changed = 0
    total = before.width * before.height
    for left, right in zip(_rgb_pixels(before), _rgb_pixels(after), strict=True):
        if max(abs(left[channel] - right[channel]) for channel in range(3)) > 8:
            changed += 1
    return round(changed * 100.0 / total, 3), None


def _record_error(report: dict[str, Any], key: str, value: object) -> None:
    entries = report[key]
    if len(entries) < 50:
        entries.append(str(value)[:500])
    else:
        report[f"{key}_dropped"] += 1


def _serialize_report(report: dict[str, Any], max_bytes: int) -> str:
    """Fit a report at JSON boundaries so callers always receive valid JSON."""

    def render(value: dict[str, Any]) -> str:
        return json.dumps(value, indent=2)

    text = render(report)
    if len(text.encode("utf-8")) <= max_bytes:
        return text

    limited = {
        key: list(value) if isinstance(value, list) else value
        for key, value in report.items()
    }
    limited["result_truncated"] = True
    for key in ("console_errors", "page_errors", "clicked", "frames"):
        entries = limited.get(key)
        if not isinstance(entries, list):
            continue
        dropped_key = f"{key}_dropped"
        while entries and len(render(limited).encode("utf-8")) > max_bytes:
            remove_count = max(1, len(entries) // 2)
            del entries[-remove_count:]
            limited[dropped_key] = int(limited.get(dropped_key, 0)) + remove_count

    text = render(limited)
    if len(text.encode("utf-8")) <= max_bytes:
        return text

    minimal = {
        "error": "browser probe report exceeded the tool-result byte limit",
        "output_dir": str(report.get("output_dir", ""))[:500],
        "result_truncated": True,
    }
    text = render(minimal)
    if len(text.encode("utf-8")) <= max_bytes:
        return text
    return "{}"


def _largest_canvas(page: Any) -> Any | None:
    best = None
    best_area = 0.0
    for canvas in page.locator("canvas").all():
        try:
            if not canvas.is_visible():
                continue
            box = canvas.bounding_box() or {}
            area = float(box.get("width") or 0) * float(box.get("height") or 0)
            if area > best_area:
                best = canvas
                best_area = area
        except Exception:
            continue
    return best if best_area > 10_000 else None


def _safe_label(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")[:50] or "step"


def _launch_browser(playwright: Any, context: ToolContext | None = None) -> Any:
    def launch(**program: str) -> Any:
        """Under `js -C` the browser runs in the jail, as every tool's process does."""
        if jail.active() is None:
            return playwright.chromium.launch(args=list(GL_ARGS), **program)
        env = paranoid.tool_environment(context, context.shell_env_allow)
        path = Path(program.get("executable_path") or playwright.chromium.executable_path)
        with jail.browser_launcher(path, context, env) as script:
            return playwright.chromium.launch(executable_path=script, args=list(GL_ARGS), env=env)

    try:
        return launch()
    except Exception as first:
        fallback = _settings.knob_attr(context, "browser_fallback_file", "BROWSER_FALLBACK_FILE")
        if not fallback or not Path(fallback).is_file():
            raise first
        return launch(executable_path=str(fallback))


def _webgl_report(page: Any) -> dict[str, Any]:
    return page.evaluate(
        """
        () => {
          const result = {webgl: false, webgl2: false, renderer: null, version: null};
          for (const kind of ['webgl2', 'webgl', 'experimental-webgl']) {
            const canvas = document.createElement('canvas');
            const gl = canvas.getContext(kind);
            if (!gl) continue;
            if (kind === 'webgl2') result.webgl2 = true;
            else result.webgl = true;
            result.version ||= gl.getParameter(gl.VERSION);
            const ext = gl.getExtension('WEBGL_debug_renderer_info');
            if (ext) result.renderer ||= gl.getParameter(ext.UNMASKED_RENDERER_WEBGL);
          }
          return result;
        }
        """
    )


def browser_probe(
    target: str,
    click: str | None = "",
    press: str | None = "",
    output_dir: str | None = "",
    settle_ms: int | None = 1200,
    hold_ms: int | None = 1600,
    viewport_width: int | None = 1280,
    viewport_height: int | None = 800,
    context: ToolContext | None = None,
) -> str:
    """Render and interact with a page, preserving screenshots and visual metrics."""
    if context is None:
        return "ERROR: missing ToolContext"
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return (
            'ERROR: browser_probe requires the optional Playwright backend; install js[browser] (Playwright does not publish musllinux wheels)'
        )

    target = text_or_default(target).strip()
    if not target:
        return "ERROR: target is required"
    click = text_or_default(click)
    press = text_or_default(press)
    settle = min(int_or_default(settle_ms, 1200, minimum=0), 30_000)
    hold = min(int_or_default(hold_ms, 1600, minimum=0), 30_000)
    width = min(int_or_default(viewport_width, 1280, minimum=100), 3840)
    height = min(int_or_default(viewport_height, 800, minimum=100), 2160)
    base = context.resolve_path(output_dir, write=True) if output_dir else paths.browser_probes_dir(context.chat_dir)
    run_dir = base / f"probe-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:8]}"

    server: _ThreadingServer | None = None
    url = target
    if not re.match(r"^https?://", target, flags=re.IGNORECASE):
        path = context.resolve_path(target)
        if not path.exists():
            return f"ERROR: no such local target: {path}"
        try:
            server, url, _root = _start_local_server(path, context=context)
        except OSError as exc:
            return f"ERROR: could not serve local target: {type(exc).__name__}: {exc}"

    report: dict[str, Any] = {
        "url": url,
        "output_dir": str(run_dir),
        "frames": [],
        "webgl": {},
        "clicked": [],
        "console_errors": [],
        "console_errors_dropped": 0,
        "page_errors": [],
        "page_errors_dropped": 0,
    }
    previous_image = None
    previous_region = None
    browser = None

    try:
        context.changed(run_dir)
        run_dir.mkdir(parents=True, exist_ok=False)
        with sync_playwright() as playwright:
            browser = _launch_browser(playwright, context)
            page = browser.new_page(viewport={"width": width, "height": height})
            page.on(
                "console",
                lambda message: _record_error(
                    report, "console_errors", message.text
                )
                if message.type == "error"
                else None,
            )
            page.on(
                "pageerror", lambda error: _record_error(report, "page_errors", error)
            )
            page.goto(url, wait_until="load", timeout=30_000)
            page.wait_for_timeout(settle)
            report["webgl"] = _webgl_report(page)
            surface = _largest_canvas(page)
            capture_region = "canvas" if surface is not None else "page"

            def capture(label: str) -> None:
                nonlocal previous_image, previous_region
                png = surface.screenshot() if surface is not None else page.screenshot()
                path = run_dir / f"{len(report['frames']) + 1:02d}-{_safe_label(label)}.png"
                path.write_bytes(png)
                metrics, image = _frame_metrics(png)
                changed_pct, unavailable_reason = _changed_pct(
                    previous_image,
                    image,
                    previous_region,
                    capture_region,
                )
                metrics.update(
                    {
                        "label": label,
                        "region": capture_region,
                        "path": str(path),
                        "changed_pct_from_previous": changed_pct,
                    }
                )
                if unavailable_reason is not None:
                    metrics["change_unavailable_reason"] = unavailable_reason
                report["frames"].append(metrics)
                previous_image = image
                previous_region = capture_region

            capture("landing")

            for pattern in [part.strip() for part in click.split(">") if part.strip()]:
                try:
                    matcher = re.compile(pattern, re.IGNORECASE)
                except re.error as exc:
                    report["clicked"].append(
                        {"pattern": pattern, "error": f"invalid regex: {exc}"}
                    )
                    break
                hit = None
                hit_text = ""
                for element in (
                    page.get_by_role("button").all() + page.get_by_role("link").all()
                ):
                    try:
                        if not element.is_visible():
                            continue
                        text = (element.inner_text() or element.text_content() or "").strip()
                        if matcher.search(text):
                            hit = element
                            hit_text = text[:100]
                            break
                    except Exception:
                        continue
                if hit is None:
                    report["clicked"].append(
                        {"pattern": pattern, "error": "matched no visible button or link"}
                    )
                    break
                hit.click()
                page.wait_for_timeout(settle)
                report["clicked"].append({"pattern": pattern, "text": hit_text})
                capture(f"after click {pattern}")

            if press:
                page.keyboard.down(press)
                page.wait_for_timeout(hold)
                page.keyboard.up(press)
                page.wait_for_timeout(120)
                report["pressed"] = press
                capture(f"after key {press}")

            browser.close()
            browser = None
    except Exception as exc:
        report["error"] = f"{type(exc).__name__}: {str(exc)[:500]}"
    finally:
        if browser is not None:
            try:
                browser.close()
            except Exception:
                pass
        if server is not None:
            server.shutdown()
            server.server_close()

    changed = [
        frame["changed_pct_from_previous"]
        for frame in report["frames"]
        if frame["changed_pct_from_previous"] is not None
    ]
    report["changed_pixel_percentages"] = changed
    report["pixel_change_unavailable"] = [
        {"label": frame["label"], "reason": frame["change_unavailable_reason"]}
        for frame in report["frames"][1:]
        if "change_unavailable_reason" in frame
    ]
    failed = "error" in report and not report["frames"]
    report["reading"] = (
        'The probe failed before it captured a frame; do not infer page, WebGL, or visual state from the empty measurements.'
        if failed
        else (
            'Frame paths are PNGs; use read on them when available. dominant_color_share and unique_colors describe each frame. changed_pct_from_previous is the percent of pixels moving by more than eight RGB levels after each interaction. These are measurements, not verdicts.'
        )
    )
    prefix = "ERROR: browser probe failed\n" if failed else ""
    return prefix + _serialize_report(
        report, max(2, context.max_tool_result_bytes - len(prefix.encode("utf-8")))
    )


def tools() -> tuple[Tool, ...]:
    return (
        Tool(
            "browser_probe",
            load_description("browser_probe"),
            browser_probe,
            {
                "target": {"type": "string"},
                "click": {"type": "string"},
                "press": {"type": "string"},
                "output_dir": {"type": "string"},
                "settle_ms": {"type": "integer", "minimum": 0, "maximum": 30_000, "default": 1200},
                "hold_ms": {"type": "integer", "minimum": 0, "maximum": 30_000, "default": 1600},
                "viewport_width": {"type": "integer", "minimum": 100, "maximum": 3840, "default": 1280},
                "viewport_height": {"type": "integer", "minimum": 100, "maximum": 2160, "default": 800},
            },
            required=("target",),
        ),
    )
