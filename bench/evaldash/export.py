"""Export a run as a video of the dashboard: headless, frame by frame, to mp4.

    uv run --extra browser python bench/evaldash/export.py RUN_DIR [--speed 4] [--fps 30]

The page is the dashboard in export mode (`/?export=1`): it loads every event
of the run and draws the state at a run time it is given, so each frame is the
dashboard at video time x speed, whatever the machine's pace. After the run's
end the scorecard is held as the closing frame. Headless Chromium draws the
frames and ffmpeg encodes them (H.264, yuv420p, faststart).

The video is written to RUN_DIR/dashboard.mp4, beside the run's results, and
the dashboard server serves it at /video.mp4. The run must have ended
(`--partial` exports what is there so far); exporting is heavy, so it is for
after a run, not during one.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import threading
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from evaldash import serve  # noqa: E402

WIDTH, HEIGHT = 1920, 1080
CLOSING_DELAY_S = 1.5


def frame_times(duration: float, speed: float, fps: int, hold: float) -> list[float]:
    """The run time of each video frame: the run at `speed`, then the end held in real time."""
    run_frames = int(duration / speed * fps) + 1
    times = [min(duration, i * speed / fps) for i in range(run_frames)]
    tail = int((CLOSING_DELAY_S + hold) * fps)
    times += [duration + (i + 1) / fps for i in range(tail)]
    return times


def ffmpeg_command(out: Path, fps: int) -> list[str]:
    return [
        "ffmpeg", "-y", "-loglevel", "error",
        "-f", "image2pipe", "-framerate", str(fps), "-c:v", "mjpeg", "-i", "-",
        "-c:v", "libx264", "-preset", "medium", "-crf", "20", "-pix_fmt", "yuv420p",
        "-movflags", "+faststart", "-r", str(fps), str(out),
    ]


def served_url(host: str, port: int, run_dir: Path) -> str | None:
    """/video.mp4 on a dashboard server already following this run, if one answers."""
    base = f"http://{host}:{port}"
    try:
        with urllib.request.urlopen(f"{base}/api/info", timeout=1) as resp:
            info = json.load(resp)
    except (OSError, ValueError):
        return None
    if Path(info.get("run_dir", "")).resolve() != run_dir.resolve():
        return None
    return f"{base}/video.mp4"


def export(run_dir: Path, out: Path, speed: float, fps: int, hold: float, partial: bool,
           progress: bool = True) -> Path:
    from playwright.sync_api import sync_playwright

    dash = serve.Dashboard(run_dir, follow=False)
    if not dash.log.ended and not partial:
        raise SystemExit(f"evaldash: {run_dir} has not ended; --partial exports it as it stands")
    if not dash.log.events:
        raise SystemExit(f"evaldash: no events in {run_dir}")
    if not shutil.which("ffmpeg"):
        raise SystemExit("evaldash: ffmpeg is not on PATH")
    server = serve.make_server(dash, "127.0.0.1", 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"{serve.url_of(server, '127.0.0.1')}?export=1&speed={speed:g}&closing_delay={CLOSING_DELAY_S}"
    tmp = out.with_name(f".{out.stem}.partial{out.suffix}")
    out.parent.mkdir(parents=True, exist_ok=True)
    encoder = subprocess.Popen(ffmpeg_command(tmp, fps), stdin=subprocess.PIPE)
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True, args=["--force-color-profile=srgb"])
            page = browser.new_page(viewport={"width": WIDTH, "height": HEIGHT}, device_scale_factor=1)
            page.goto(url)
            page.wait_for_function("window.evaldashReady === true", timeout=60_000)
            duration = page.evaluate("window.evaldash.duration")
            times = frame_times(duration, speed, fps, hold)
            for i, t in enumerate(times):
                page.evaluate("(t) => window.evaldash.renderAt(t)", t)
                encoder.stdin.write(page.screenshot(type="jpeg", quality=92))
                if progress and i % (fps * 5) == 0:
                    print(f"\revaldash: frame {i}/{len(times)}", end="", file=sys.stderr, flush=True)
            browser.close()
        encoder.stdin.close()
        if encoder.wait() != 0:
            raise SystemExit("evaldash: ffmpeg failed")
    except BaseException:
        encoder.kill()
        tmp.unlink(missing_ok=True)
        raise
    finally:
        server.shutdown()
        server.server_close()
    if progress:
        print(file=sys.stderr)
    os.replace(tmp, out)
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("run_dir", type=Path)
    ap.add_argument("--speed", type=float, default=1.0, help="run seconds per video second")
    ap.add_argument("--fps", type=int, default=30)
    ap.add_argument("--hold", type=float, default=6.0, help="seconds the closing scorecard is held")
    ap.add_argument("--out", type=Path, help=f"default: RUN_DIR/{serve.VIDEO_FILE}")
    ap.add_argument("--partial", action="store_true", help="export a run that has not ended")
    ap.add_argument("--host", default="127.0.0.1", help="the dashboard server the URL names")
    ap.add_argument("--port", type=int, default=serve.DEFAULT_PORT)
    ap.add_argument("--serve", action="store_true", help="serve the dashboard and the video afterwards")
    args = ap.parse_args(argv)
    if not args.run_dir.is_dir():
        ap.error(f"not a directory: {args.run_dir}")
    if args.speed <= 0 or args.fps <= 0:
        ap.error("--speed and --fps must be positive")
    serve.lower_priority(None)
    out = export(args.run_dir, args.out or args.run_dir / serve.VIDEO_FILE, args.speed, args.fps,
                 args.hold, args.partial)
    print(out.resolve())
    url = served_url(args.host, args.port, args.run_dir)
    custom_out = args.out and args.out.resolve() != (args.run_dir / serve.VIDEO_FILE).resolve()
    if url and not custom_out:
        print(url)
    elif args.serve and not custom_out:
        dash = serve.Dashboard(args.run_dir)
        server = serve.make_server(dash, args.host, args.port)
        print(f"{serve.url_of(server, args.host)}video.mp4", flush=True)
        try:
            server.serve_forever(poll_interval=0.5)
        except KeyboardInterrupt:
            pass
    elif not custom_out:
        print(f"evaldash: served at http://{args.host}:{args.port}/video.mp4 while "
              f"`just evaldash {args.run_dir}` runs (or pass --serve)", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
