#!/usr/bin/env python
# /// script
# requires-python = ">=3.11"
# dependencies = ["jsonschema>=4.18"]
# ///
"""Check a rendered MP4 against a motion brief (brief-vs-output checker).

    uv run motion-pipeline/check.py motion-pipeline/briefs/sample-brief.json \
        motion-pipeline/samples/sample-motion-01.mp4

Reads the file back, it does not trust the render sidecar:
  - container: duration within 0.10 s of duration_s
  - video: h264, yuv420p, width/height and fps equal the brief's canvas
  - audio: present if and only if the brief names an audio file
  - pixels: background colour at t=0.1 s matches background.color
  - each line: its colour is present in its band (y .. y+1.25*size) once the
    fade has finished, and absent from that band just before start_s

Prints one PASS/FAIL row per check and a RESULT line. Exit 0 = every check
passed, 1 = at least one check failed, 2 = the brief or file could not be read.
"""
from __future__ import annotations

import argparse
import json
import math
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from brief_schema import BriefError, load_brief  # noqa: E402

DURATION_TOL_S = 0.10
BG_TOL = 30      # Euclidean RGB distance for the background pixel
INK_TOL = 60     # Euclidean RGB distance for a text colour match
MIN_INK = 80     # matching pixels needed to call a line present


def ffprobe(path: Path) -> dict:
    proc = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries",
         "stream=codec_type,codec_name,width,height,pix_fmt,r_frame_rate:format=duration",
         "-of", "json", str(path)],
        capture_output=True, text=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"ffprobe failed on {path}: {proc.stderr.strip()[:300]}")
    return json.loads(proc.stdout)


def decode_frame(path: Path, t: float, width: int, height: int) -> bytes:
    proc = subprocess.run(
        ["ffmpeg", "-v", "error", "-ss", f"{t:.3f}", "-i", str(path),
         "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
        capture_output=True,
    )
    if proc.returncode != 0 or len(proc.stdout) != width * height * 3:
        raise RuntimeError(f"could not decode a frame at t={t:.3f}s")
    return proc.stdout


def rgb(hex_color: str) -> tuple[int, int, int]:
    return tuple(int(hex_color[i:i + 2], 16) for i in (1, 3, 5))


def ink_pixels(frame: bytes, width: int, y0: int, y1: int, color: tuple[int, int, int]) -> int:
    """Count pixels in rows [y0, y1) within INK_TOL of color."""
    tr, tg, tb = color
    limit = INK_TOL * INK_TOL
    count = 0
    row_bytes = width * 3
    for y in range(max(0, y0), y1):
        row = frame[y * row_bytes:(y + 1) * row_bytes]
        for i in range(0, row_bytes, 3):
            dr, dg, db = row[i] - tr, row[i + 1] - tg, row[i + 2] - tb
            if dr * dr + dg * dg + db * db <= limit:
                count += 1
    return count


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("brief", type=Path)
    parser.add_argument("mp4", type=Path)
    args = parser.parse_args()
    try:
        brief = load_brief(args.brief)
        probe = ffprobe(args.mp4)
    except (BriefError, RuntimeError, OSError) as exc:
        print(f"ERROR {exc}")
        return 2

    results: list[tuple[bool, str]] = []

    def check(ok: bool, label: str, detail: str) -> None:
        results.append((ok, label))
        print(f"{'PASS' if ok else 'FAIL'} {label}: {detail}")

    canvas = brief["canvas"]
    width, height, fps = canvas["width"], canvas["height"], canvas["fps"]
    streams = probe.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    file_duration = float(probe.get("format", {}).get("duration", "nan"))

    check(math.isfinite(file_duration) and abs(file_duration - brief["duration_s"]) <= DURATION_TOL_S,
          "duration", f"brief {brief['duration_s']:.3f}s, file {file_duration:.3f}s (tol {DURATION_TOL_S}s)")
    if video is None:
        check(False, "video stream", "no video stream in file")
        return _finish(results)
    check(video.get("codec_name") == "h264", "codec", f"brief h264, file {video.get('codec_name')}")
    check(video.get("pix_fmt") == "yuv420p", "pixel format", f"brief yuv420p, file {video.get('pix_fmt')}")
    check((video.get("width"), video.get("height")) == (width, height), "size",
          f"brief {width}x{height}, file {video.get('width')}x{video.get('height')}")
    num, _, den = (video.get("r_frame_rate") or "0/1").partition("/")
    file_fps = float(num) / float(den or 1)
    check(abs(file_fps - fps) < 0.01, "frame rate", f"brief {fps}, file {file_fps:g}")

    want_audio = brief.get("audio") is not None
    have_audio = audio is not None
    check(have_audio == want_audio, "audio track",
          f"brief {'has' if want_audio else 'has no'} audio, file {'has' if have_audio else 'has no'} audio")
    if have_audio:
        check(audio.get("codec_name") == "aac", "audio codec", f"file {audio.get('codec_name')} (expected aac)")

    frame_t = 0.1
    frame = decode_frame(args.mp4, frame_t, width, height)
    bg = rgb(brief["background"]["color"])
    px = frame[(4 * width + 4) * 3:(4 * width + 4) * 3 + 3]
    dist = math.dist(px, bg)
    check(dist <= BG_TOL, "background",
          f"brief {brief['background']['color']}, file pixel (4,4) at t={frame_t}s = #{px[0]:02X}{px[1]:02X}{px[2]:02X} (distance {dist:.0f}, tol {BG_TOL})")

    for line in brief["lines"]:
        color = rgb(line["color"])
        y0 = line["y"]
        y1 = min(height, y0 + math.ceil(line["size"] * 1.25))
        fade = brief["motion"]["fade_s"]
        t_on = line["start_s"] + fade + 0.25
        if t_on < line["end_s"] - 0.05:
            on = ink_pixels(decode_frame(args.mp4, t_on, width, height), width, y0, y1, color)
            check(on >= MIN_INK, f"line {line['id']} on-screen",
                  f"text '{line['text']}' colour {line['color']} at t={t_on:.2f}s: {on} matching px in rows {y0}-{y1} (min {MIN_INK})")
        t_off = line["start_s"] - 0.2
        if t_off >= 0:
            early = ink_pixels(decode_frame(args.mp4, t_off, width, height), width, y0, y1, color)
            check(early < MIN_INK, f"line {line['id']} not early",
                  f"colour {line['color']} at t={t_off:.2f}s (before start_s {line['start_s']}): {early} matching px (max {MIN_INK - 1})")
    return _finish(results)


def _finish(results: list[tuple[bool, str]]) -> int:
    failed = [label for ok, label in results if not ok]
    if failed:
        print(f"RESULT: FAIL ({len(failed)} of {len(results)} checks failed: {', '.join(failed)})")
        return 1
    print(f"RESULT: PASS ({len(results)} checks)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
