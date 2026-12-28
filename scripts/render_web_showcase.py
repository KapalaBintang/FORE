"""Record the live GSAP-animated web landing hero into docs/assets/web-showcase.gif.

Starts a local `vite preview` server for `web/dist`, records real-time Chromium
video via Playwright, extracts cropped & Lanczos-scaled PNG frames using
Playwright's bundled ffmpeg, and encodes a looping GIF with Pillow.

Usage:
    uv run --with pillow python scripts/render_web_showcase.py
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

DEFAULT_OUT = Path("docs/assets/web-showcase.gif")


def _find_ffmpeg() -> Path:
    system_ffmpeg = shutil.which("ffmpeg")
    if system_ffmpeg:
        return Path(system_ffmpeg)

    candidates: list[Path] = []
    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app_data:
        candidates.extend((Path(local_app_data) / "ms-playwright").glob("ffmpeg-*/ffmpeg*"))
    home_cache = Path.home() / ".cache" / "ms-playwright"
    if home_cache.is_dir():
        candidates.extend(home_cache.glob("ffmpeg-*/ffmpeg*"))
    for cand in sorted(candidates, reverse=True):
        if cand.is_file():
            return cand
    raise RuntimeError(
        "Could not find ffmpeg on PATH or in Playwright's cache. "
        "Install ffmpeg or run `npx playwright install` in web/."
    )


def _wait_for_http(url: str, *, timeout_seconds: float = 20.0) -> None:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1.5) as resp:
                if resp.status < 500:
                    return
        except OSError:
            time.sleep(0.25)
    raise RuntimeError(f"Timed out waiting for preview server at {url}")


def _record_hero_video(
    *,
    web_dir: Path,
    preview_url: str,
    video_dir: Path,
    duration_ms: int,
    warmup_ms: int,
    viewport_w: int,
    viewport_h: int,
) -> tuple[Path, dict[str, int]]:
    node_script = r"""
const { chromium } = require('playwright');
const fs = require('fs');
(async () => {
  const browser = await chromium.launch();
  const w = Number(process.env.REC_W);
  const h = Number(process.env.REC_H);
  const t0 = Date.now();
  const context = await browser.newContext({
    viewport: { width: w, height: h },
    deviceScaleFactor: 1,
    colorScheme: 'dark',
    recordVideo: { dir: process.env.REC_DIR, size: { width: w, height: h } },
  });
  const page = await context.newPage();
  await page.route('**/v1/gallery', (route) =>
    route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ items: [], total: 16 }),
    }),
  );
  await page.goto(process.env.REC_URL, { waitUntil: 'networkidle' });
  const hero = page.locator('section').first();
  await hero.waitFor({ state: 'visible' });
  await page.waitForTimeout(Number(process.env.REC_WARMUP_MS));
  const captureStartSec = (Date.now() - t0) / 1000;
  const box = await hero.boundingBox();
  if (!box) {
    throw new Error('Could not determine hero section bounding box');
  }
  await page.waitForTimeout(Number(process.env.REC_DURATION_MS));
  const videoPath = await page.video().path();
  await context.close();
  await browser.close();
  const x = Math.max(0, Math.round(box.x));
  const y = Math.max(0, Math.round(box.y));
  const cw = Math.min(w - x, Math.round(box.width));
  const ch = Math.min(h - y, Math.round(box.height));
  fs.writeFileSync(
    process.env.REC_META,
    JSON.stringify({ videoPath, x, y, width: cw, height: ch, captureStartSec }),
    'utf-8',
  );
})().catch((err) => { console.error(err); process.exit(1); });
"""
    meta_file = video_dir / "meta.json"
    env = dict(os.environ)
    env["REC_URL"] = preview_url
    env["REC_DIR"] = str(video_dir)
    env["REC_META"] = str(meta_file)
    env["REC_W"] = str(viewport_w)
    env["REC_H"] = str(viewport_h)
    env["REC_WARMUP_MS"] = str(warmup_ms)
    env["REC_DURATION_MS"] = str(duration_ms)

    proc = subprocess.run(
        ["node", "-e", node_script],
        cwd=str(web_dir),
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=90,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"Playwright recording failed:\n{proc.stdout}\n{proc.stderr}")

    meta = json.loads(meta_file.read_text(encoding="utf-8"))
    return Path(meta["videoPath"]), {
        "x": int(meta["x"]),
        "y": int(meta["y"]),
        "width": int(meta["width"]),
        "height": int(meta["height"]),
        "start_ms": int(float(meta["captureStartSec"]) * 1000),
    }


def _extract_png_frames(
    *,
    ffmpeg: Path,
    video_path: Path,
    frames_dir: Path,
    crop: dict[str, int],
    start_sec: float,
    duration_sec: float,
    fps: int,
    width: int,
) -> list[Path]:
    frames_dir.mkdir(parents=True, exist_ok=True)
    vf = (
        f"crop={crop['width']}:{crop['height']}:{crop['x']}:{crop['y']},"
        f"scale={width}:-1:flags=lanczos"
    )
    proc = subprocess.run(
        [
            str(ffmpeg),
            "-y",
            "-ss",
            f"{start_sec:.2f}",
            "-t",
            f"{duration_sec:.2f}",
            "-i",
            str(video_path),
            "-r",
            str(fps),
            "-vf",
            vf,
            str(frames_dir / "frame_%04d.png"),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=90,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg frame extraction failed:\n{proc.stderr}")
    frames = sorted(frames_dir.glob("frame_*.png"))
    if not frames:
        raise RuntimeError("No frames were extracted from recorded video.")
    return frames


def _encode_gif_with_pillow(
    frames: list[Path],
    out_path: Path,
    *,
    fps: int,
    colors: int = 160,
) -> None:
    try:
        from PIL import Image
    except ImportError as exc:
        raise RuntimeError(
            "Pillow is required to encode the GIF. Run with: "
            "`uv run --with pillow python scripts/render_web_showcase.py`"
        ) from exc

    out_path.parent.mkdir(parents=True, exist_ok=True)
    # FASTOCTREE preserves vivid #E8651A orange accents alongside dark obsidian neutrals.
    ref_img = Image.open(frames[len(frames) // 2]).convert("RGB")
    palette_src = ref_img.quantize(colors=colors, method=Image.Quantize.FASTOCTREE)

    quantized: list[Image.Image] = []
    for frame_path in frames:
        rgb = Image.open(frame_path).convert("RGB")
        q = rgb.quantize(palette=palette_src, dither=Image.Dither.NONE)
        quantized.append(q)

    frame_ms = max(20, round(1000 / fps))
    quantized[0].save(
        out_path,
        save_all=True,
        append_images=quantized[1:],
        optimize=True,
        duration=frame_ms,
        loop=0,
        disposal=1,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Record the live GSAP-animated web hero to a looping GIF."
    )
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--port", type=int, default=4179)
    parser.add_argument("--fps", type=int, default=12)
    parser.add_argument("--width", type=int, default=780)
    parser.add_argument("--duration", type=float, default=3.2)
    parser.add_argument("--colors", type=int, default=160)
    args = parser.parse_args(argv)

    repo_root = Path(__file__).resolve().parent.parent
    web_dir = repo_root / "web"
    if not (web_dir / "dist" / "index.html").is_file():
        print(
            "Error: web/dist/index.html missing. Run `cd web && npm run build` first.",
            file=sys.stderr,
        )
        return 1

    ffmpeg = _find_ffmpeg()
    preview_url = f"http://127.0.0.1:{args.port}/"
    npm_cmd = "npm.cmd" if os.name == "nt" else "npm"
    server = subprocess.Popen(
        [npm_cmd, "run", "preview", "--", "--host", "127.0.0.1", "--port", str(args.port)],
        cwd=str(web_dir),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        _wait_for_http(preview_url)
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            video_path, crop = _record_hero_video(
                web_dir=web_dir,
                preview_url=preview_url,
                video_dir=tmp_path / "video",
                duration_ms=int((args.duration + 0.6) * 1000),
                warmup_ms=2600,
                viewport_w=1220,
                viewport_h=1260,
            )
            start_sec = max(0.0, crop["start_ms"] / 1000.0)
            frames = _extract_png_frames(
                ffmpeg=ffmpeg,
                video_path=video_path,
                frames_dir=tmp_path / "frames",
                crop=crop,
                start_sec=start_sec,
                duration_sec=args.duration,
                fps=args.fps,
                width=args.width,
            )
            out_path = args.out if args.out.is_absolute() else repo_root / args.out
            _encode_gif_with_pillow(frames, out_path, fps=args.fps, colors=args.colors)
            print(
                f"Rendered web showcase GIF: {out_path} "
                f"({out_path.stat().st_size} bytes, {len(frames)} frames, crop={crop})"
            )
    finally:
        server.terminate()
        try:
            server.wait(timeout=5)
        except subprocess.TimeoutExpired:
            server.kill()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
