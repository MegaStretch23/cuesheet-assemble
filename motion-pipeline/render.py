#!/usr/bin/env python
# /// script
# requires-python = ">=3.11"
# dependencies = ["pillow>=10", "jsonschema>=4.18"]
# ///
"""Render a motion brief (motion-brief/1) to one MP4, headless, with ffmpeg.

    uv run motion-pipeline/render.py motion-pipeline/briefs/sample-brief.json -o out.mp4

Template: a solid background (brief.background.color) and up to 12 text lines.
Each line is rasterised once with Pillow (no drawtext: this ffmpeg build lacks
it), then overlaid with ffmpeg: it fades in over motion.fade_s while rising
motion.rise_px, stays until its end_s, and is dropped after it (a line that
starts at 0 is shown at once, so the first frame is never blank). An optional
narration file is delayed to its start_s and scaled by gain.

Writes the MP4 and a sidecar <out>.render.json (brief sha256, filter graph,
measured duration and size) for check.py to read against.

Exit: 0 rendered, 1 brief invalid or text does not fit, 2 ffmpeg/ffprobe failed.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

sys.path.insert(0, str(Path(__file__).resolve().parent))
from brief_schema import HERE, BriefError, load_brief  # noqa: E402

PAD = 8          # transparent pixels around each rasterised line
SIDE_MARGIN = 40  # a line may not come closer than this to the canvas edge


def hex_to_rgba(value: str) -> tuple[int, int, int, int]:
    return tuple(int(value[i:i + 2], 16) for i in (1, 3, 5)) + (255,)


def rasterise_line(line: dict, font_path: str, canvas_w: int, out_png: Path) -> tuple[int, int, int]:
    """Draw one line to a transparent PNG. Returns (png_w, png_h, x_offset_on_canvas)."""
    font = ImageFont.truetype(font_path, line["size"])
    left, top, right, bottom = font.getbbox(line["text"])
    ink_w, ink_h = right - left, bottom - top
    if ink_w > canvas_w - 2 * SIDE_MARGIN:
        raise BriefError(
            f"line '{line['id']}' is {ink_w}px wide at size {line['size']}; "
            f"canvas is {canvas_w}px with a {SIDE_MARGIN}px margin. Shorten the text or lower size."
        )
    img = Image.new("RGBA", (ink_w + 2 * PAD, ink_h + 2 * PAD), (0, 0, 0, 0))
    ImageDraw.Draw(img).text((PAD - left, PAD - top), line["text"], font=font,
                             fill=hex_to_rgba(line["color"]))
    img.save(out_png)
    return img.size[0], img.size[1], (canvas_w - img.size[0]) // 2


def build_filter(brief: dict, pngs: list[tuple[Path, int, int, int]]) -> str:
    """Filtergraph: input 0 = background, inputs 1..n = line PNGs, last = narration."""
    canvas = brief["canvas"]
    motion = brief["motion"]
    fade, rise = motion["fade_s"], motion["rise_px"]
    parts: list[str] = []
    prev = "[0:v]"
    for i, (png, x, y_top, _) in enumerate(pngs):
        line = brief["lines"][i]
        start, end = line["start_s"], line["end_s"]
        k = i + 1
        # A line that starts at 0 is there on the first frame (no fade): that frame is what a player shows as the cover.
        fade_in = f"fade=t=in:st=0:d={fade}:alpha=1," if start else ""
        parts.append(
            f"[{k}:v]format=rgba,{fade_in}"
            f"trim=duration={round(end - start, 4)},setpts=PTS+{start}/TB[l{i}]"
        )
        y_expr = f"{y_top}+max(0,{fade}-(t-{start}))/{fade}*{rise}" if start else str(y_top)
        out = "[vout]" if i == len(pngs) - 1 else f"[v{i}]"
        parts.append(f"{prev}[l{i}]overlay=x={x}:y='{y_expr}':eof_action=pass{out}")
        prev = out
    if brief.get("audio"):
        a = brief["audio"]
        delay_ms = round(a["start_s"] * 1000)
        parts.append(
            f"[{len(pngs) + 1}:a]adelay={delay_ms}:all=1,volume={a['gain']},"
            f"atrim=duration={brief['duration_s']}[aout]"
        )
    return ";".join(parts)


def ffprobe_duration(path: Path) -> float:
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
        capture_output=True, text=True, check=True,
    )
    return float(result.stdout.strip())


def render(brief_path: Path, out_path: Path) -> dict:
    brief = load_brief(brief_path)
    canvas = brief["canvas"]
    font_path = brief["font"]
    if not Path(font_path).exists():
        raise BriefError(f"font not found: {font_path}")
    duration = brief["duration_s"]
    fps = canvas["fps"]

    with tempfile.TemporaryDirectory(prefix="motion-render-") as tmp:
        pngs: list[tuple[Path, int, int, int]] = []
        for line in brief["lines"]:
            png = Path(tmp) / f"line-{line['id']}.png"
            w, h, x = rasterise_line(line, font_path, canvas["width"], png)
            pngs.append((png, x, line["y"] - PAD, h))

        cmd = [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i",
            f"color=c={brief['background']['color']}:s={canvas['width']}x{canvas['height']}"
            f":r={fps}:d={duration}",
        ]
        for png, _, _, _ in pngs:
            cmd += ["-loop", "1", "-framerate", str(fps), "-i", str(png)]
        maps = ["-map", "[vout]"]
        if brief.get("audio"):
            cmd += ["-i", brief["audio"]["file"]]
            maps += ["-map", "[aout]", "-c:a", "aac", "-b:a", "160k", "-ar", "48000"]
        filt = build_filter(brief, pngs)
        cmd += ["-filter_complex", filt, *maps,
                "-c:v", "libx264", "-preset", "medium", "-crf", "18", "-pix_fmt", "yuv420p",
                "-movflags", "+faststart", "-r", str(fps), "-t", str(duration), str(out_path)]
        proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.returncode != 0:
            raise RuntimeError(f"ffmpeg exit {proc.returncode}: {proc.stderr.strip()[:800]}")

    measured = ffprobe_duration(out_path)
    repo = HERE.parent

    def rel(p: Path) -> str:
        """Repo-relative when inside the repo, so no server paths get committed."""
        try:
            return str(Path(p).resolve().relative_to(repo.resolve())).replace("\\", "/")
        except ValueError:
            return Path(p).name

    manifest = {
        "brief_id": brief["id"],
        "brief": rel(brief_path),
        "brief_sha256": hashlib.sha256(Path(brief_path).read_bytes()).hexdigest(),
        "out": rel(out_path),
        "bytes": out_path.stat().st_size,
        "duration_s": round(measured, 3),
        "canvas": canvas,
        "lines": [{"id": ln["id"], "text": ln["text"], "start_s": ln["start_s"], "end_s": ln["end_s"]}
                  for ln in brief["lines"]],
        "filter_complex": filt,
    }
    sidecar = out_path.with_suffix(".render.json")
    sidecar.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return manifest


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("brief", type=Path, help="motion brief JSON")
    parser.add_argument("-o", "--out", type=Path, required=True, help="output MP4 path")
    args = parser.parse_args()
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        print("FAILED: ffmpeg/ffprobe not on PATH", file=sys.stderr)
        return 2
    args.out.parent.mkdir(parents=True, exist_ok=True)
    try:
        m = render(args.brief, args.out.resolve())
    except BriefError as exc:
        print(f"FAILED brief: {exc}", file=sys.stderr)
        return 1
    except (RuntimeError, subprocess.CalledProcessError) as exc:
        print(f"FAILED render: {exc}", file=sys.stderr)
        return 2
    out = args.out.resolve()
    print(f"RENDERED {m['brief_id']} -> {out}")
    print(f"  bytes={m['bytes']} duration_s={m['duration_s']} canvas={m['canvas']['width']}x{m['canvas']['height']}@{m['canvas']['fps']}")
    print(f"  sidecar={out.with_suffix('.render.json')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
