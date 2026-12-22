#!/usr/bin/env python
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Assemble a video from a markdown cue sheet + on-disk assets, with plain ffmpeg.

The sheet's `## TRACK A` table is the input contract. Every row must match a known
shape or the run FAILS and names the row. Durations are re-measured with ffprobe;
the sheet's own numbers are never trusted (they drift ~50ms/row in practice).

ROW GRAMMARS -- several dialects, all valid in the same sheet (see README):

  `clip [...] play FULL`        clip plays full at the beat start; the following
                                `still [...]` then holds (slow ~105% zoom) for the
                                rest of that beat's narration.
  `clip [...] play MOTION`      plays full, timeline advances, NO still-hold after.
  `... play MOTION chain`       same, and asserts the previous segment is a clip
                                (cut-on-action butt-join; error if it isn't).
  `... play SPEAKING`           motion clip whose OWN audio is the dialogue: not
                                ducked, and no VO cue may overlap its span
                                (overlap = parse error naming both rows).
  `insert still|card [...]`+len deliberate freeze of an EXPLICIT duration.
  `TITLE CARD - TEXT`           fixed-length black text card, pushes the VO cursor.
  `-- ANYTHING --`              marker; no timeline effect.
  `NO-AUDIO HOLD` + len         silence beat: the open still simply runs longer.
  `> [A] VO [`x.mp3`]`          narration cue, laid back-to-back from real lengths.
  `> [A] VO some-id`            narration referenced by ID, resolved against the
                                asset search path.

  uv run cuesheet_assemble.py --self-check
  uv run cuesheet_assemble.py --demo                     # end-to-end, no arguments
  uv run cuesheet_assemble.py sheet.md --dry-run --assets ./assets
  uv run cuesheet_assemble.py sheet.md -o out.mp4 --assets ./assets
"""

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

W, H, FPS = 1080, 1920, 24
CARD_TEXT_SECONDS = 3.0
BED_VOLUME = 0.5  # clip live audio ducked under narration

# ponytail: first font that exists wins; --font overrides. No font discovery library.
FONT_CANDIDATES = [
    Path(r"C:\Windows\Fonts\impact.ttf"),
    Path(r"C:\Windows\Fonts\arialbd.ttf"),
    Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
    Path("/System/Library/Fonts/Supplemental/Impact.ttf"),
]

MOTION_KINDS = {"clip", "motion", "speaking"}


class SheetError(Exception):
    """Raised with the offending row identified. Never guess, never skip."""


# --- parsing ---------------------------------------------------------------

_AT = re.compile(r"^\**\s*(\d+):(\d+(?:\.\d+)?)\s*\**$")
_LEN = re.compile(r"^([\d.]+)s$")

_SHAPES = [
    ("clip", re.compile(r"^\[A\]\s*clip\b.*\[`([^`]+\.mp4)`\]\s*play FULL$")),
    ("motion", re.compile(r"^\[A\]\s*clip\b.*\[`([^`]+\.mp4)`\]\s*play MOTION(?P<chain>\s+chain)?$")),
    ("speaking", re.compile(r"^\[A\]\s*clip\b.*\[`([^`]+\.mp4)`\]\s*play SPEAKING(?P<chain>\s+chain)?$")),
    ("insert", re.compile(r"^\[A\]\s*insert (?:still|card)\s*\[`([^`]+\.png)`\]$")),
    ("still", re.compile(r"^\[A\]\s*still\s*\[`([^`]+\.png)`\]$")),
    ("card", re.compile(r"^\[A\]\s*card\s*\[`([^`]+\.png)`\]$")),
    ("textcard", re.compile(r"^\[A\]\s*(?:TITLE|END) CARD\s*-\s*(.+)$")),
    ("caption", re.compile(r"^\[A\]\s*OVERLAY caption:\s*(.+)$")),
    ("vo", re.compile(r"^>\s*\[A\]\s*VO\s*\[`([^`]+\.mp3)`\]$")),
    ("marker", re.compile(r"^\[A\]\s*--\s*(.+?)\s*--$")),
]

# --- older sheet dialects ---------------------------------------------------
# Real sheets written by hand over months do not agree with each other. These
# patterns are APPENDED, never inserted: every pattern above still matches first,
# so a sheet that parses today keeps parsing to exactly the same plan. That
# invariant is what `--plan-md5` exists to prove (see README).
_SHAPES += [
    # silence beat. "still holds, NO VO": the open still simply runs longer.
    ("hold", re.compile(r"^\[A\]\s*NO-AUDIO HOLD\s*[-\u2014\u2013]?\s*(.*)$")),
    # TITLE/END CARD written with an em/en dash where the newest dialect uses a hyphen.
    ("textcard", re.compile(r"^\[A\]\s*(?:TITLE|END) CARD\s*[\u2014\u2013]\s*(.+)$")),
    # a labelled card: a human label sits between [A] and the PNG,
    # e.g. "[A] RECAP - cold open [`card-recap.png`]", "[A] card 07 - b [`x.png`]".
    ("card", re.compile(r"^\[A\]\s*(?!clip\b)[^\[]*\[`([^`]+\.png)`\]\s*$")),
    # a clip row with no play directive; the newest dialect always writes "play FULL".
    ("clip", re.compile(r"^\[A\]\s*clip\b[^\[]*\[`([^`]+\.mp4)`\]\s*$")),
    # VO referenced by ID, not by path: "> [A] VO 01-intro", "> [A] NEW 03-outro".
    # Resolved against the audio search path, then folded into the "vo" kind.
    ("void", re.compile(r"^\u21b3?\s*>?\s*\[A\]\s*(?:VO|NEW)\s+(\S+)\s*$")),
    # trailing-word text card: "[A] A AND B - STILL STANDING card".
    # Deliberately LAST: it is the broadest pattern here.
    ("textcard", re.compile(r"^\[A\]\s*(.+?)\s+card\s*$")),
]

_ASSET_KINDS = ("clip", "motion", "speaking", "still", "card", "insert", "vo")


def parse_at(cell: str, lineno: int, raw: str) -> float:
    m = _AT.match(cell.strip())
    if not m:
        raise SheetError(f"line {lineno}: bad AT timestamp {cell!r} in row: {raw}")
    return int(m.group(1)) * 60 + float(m.group(2))


def parse_sheet(text: str) -> list[dict]:
    """Markdown TRACK A table -> ordered rows. Raises SheetError naming any bad row."""
    rows, in_track_a = [], False
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if line.startswith("#"):
            in_track_a = "TRACK A" in line.upper()
            continue
        if not in_track_a or not line.startswith("|"):
            continue
        cells = [c.strip() for c in line.strip("|").split("|")]
        if len(cells) != 4:
            raise SheetError(f"line {lineno}: expected 4 columns, got {len(cells)}: {raw}")
        if cells[0].lower() in ("at", "---") or set(cells[0]) <= {"-", ":"}:
            continue  # header / separator

        at_s, element, len_s, note = cells
        for kind, pat in _SHAPES:
            m = pat.match(element)
            if m:
                break
        else:
            raise SheetError(f"line {lineno}: unrecognized element {element!r} in row: {raw}")

        row = {
            "lineno": lineno,
            "kind": kind,
            "value": m.group(1),
            "note": note,
            "raw": raw.strip(),
            "sheet_at": parse_at(at_s, lineno, raw) if kind != "marker" else None,
            "sheet_len": None,
            "chain": bool(m.groupdict().get("chain")),
        }
        if len_s:
            lm = _LEN.match(len_s)
            if not lm:
                raise SheetError(f"line {lineno}: bad length {len_s!r} in row: {raw}")
            row["sheet_len"] = float(lm.group(1))
        rows.append(row)

    if not rows:
        raise SheetError("no TRACK A table rows found in sheet")
    return rows


# --- media probing ---------------------------------------------------------


def ffprobe_duration(path: Path) -> float:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "json", str(path)],
        capture_output=True, text=True, check=True,
    )
    return float(json.loads(out.stdout)["format"]["duration"])


def narration_duration(path: Path) -> float:
    """Length of a narration file as it is HEARD: decoded samples / sample rate.

    The container duration of an MP3 is not stable across ffprobe versions: some report
    the frame count (encoder delay and padding included, about 30 ms long for a 44.1 kHz
    file), others the trimmed length. The decoder drops that padding in every version,
    so the decoded sample count is the same everywhere, and it is what the mix plays.
    The plan fingerprint depends on these numbers, so they must not move with the machine.
    """
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a:0",
         "-show_entries", "stream=sample_rate:frame=nb_samples", "-of", "json", str(path)],
        capture_output=True, text=True, check=True,
    )
    doc = json.loads(out.stdout)
    samples = sum(int(f["nb_samples"]) for f in doc.get("frames", []) if f.get("nb_samples"))
    rate = int((doc.get("streams") or [{}])[0].get("sample_rate") or 0)
    if samples <= 0 or rate <= 0:  # no decodable audio: fall back to what the container says
        return ffprobe_duration(path)
    return samples / rate


def search_dirs(sheet: Path, extra: list[Path]) -> list[Path]:
    """ORDERED search path. First hit wins, and the order never changes between runs,
    so a sheet that resolves today resolves to exactly the same files tomorrow.

    --assets dirs come first, in the order given, then the sheet's own directory,
    then its conventional `assets/` subdir. Deliberately non-recursive: a resolver
    that walks a tree resolves differently the day someone adds a file.
    """
    return [*extra, sheet.parent, sheet.parent / "assets"]


def _find(name: str, cands: list[Path]) -> Path | None:
    for d in cands:
        p = d / name
        if p.is_file():
            return p
    return None


def resolve_assets(rows: list[dict], sheet: Path, extra: list[Path]) -> None:
    """Locate + ffprobe every referenced file. Missing file = loud failure."""
    dirs = search_dirs(sheet, extra)
    shown = [str(d) for d in dirs]
    for r in rows:
        if r["kind"] == "void":
            # VO by ID: no path in the sheet. Try the bare stem across the search path.
            vid = r["value"]
            p = _find(f"{vid}.mp3", dirs)
            if p is None:
                raise SheetError(f"line {r['lineno']}: VO id {vid!r} matches no mp3 in "
                                 f"{shown}  (row: {r['raw']})")
            r["path"], r["dur"], r["kind"] = p, narration_duration(p), "vo"
            continue
        if r["kind"] not in _ASSET_KINDS:
            continue
        p = _find(r["value"], dirs)
        if p is None:
            raise SheetError(f"line {r['lineno']}: asset not found {r['value']} in "
                             f"{shown}  (row: {r['raw']})")
        r["path"] = p
        # stills are single PNG frames: no duration of their own, the narration decides it
        if r["value"].endswith(".png"):
            r["dur"] = 0.0
        elif r["kind"] == "vo":
            r["dur"] = narration_duration(p)
        else:
            r["dur"] = ffprobe_duration(p)


# --- timeline --------------------------------------------------------------


def build_timeline(rows: list[dict]) -> tuple[list[dict], list[dict], list[str]]:
    """Apply the sheet's layout algorithm. Returns (video segments, vo cues, notes).

    Video time is tracked in whole frames so concat is frame-exact; the VO cursor
    stays in seconds so lines land on their real audio boundaries.
    """
    segs: list[dict] = []
    vos: list[dict] = []
    notes: list[str] = []
    t = 0  # frames
    vo_t = 0.0  # seconds
    open_elastic: dict | None = None  # still/card whose length the narration decides
    speaking: list[dict] = []  # spans whose own audio is the dialogue

    def close() -> None:
        nonlocal t, open_elastic
        if open_elastic is None:
            return
        s = open_elastic
        want = max(round(vo_t * FPS) - s["start"], round(s["min_dur"] * FPS))
        if want <= 0:
            notes.append(f"line {s['lineno']}: zero-length {s['kind']}, dropped")
        else:
            s["frames"] = want
            segs.append(s)
            t = s["start"] + want
        open_elastic = None

    for r in rows:
        k = r["kind"]
        if k == "marker":
            notes.append(f"line {r['lineno']}: marker, no timeline effect ({r['value']})")
        elif k in ("motion", "speaking"):
            close()
            if r["chain"] and not (segs and segs[-1]["kind"] in MOTION_KINDS):
                prev = f"line {segs[-1]['lineno']} ({segs[-1]['kind']})" if segs else "nothing"
                raise SheetError(
                    f"line {r['lineno']}: 'chain' requires the previous segment to be a "
                    f"clip, but it is {prev}: {r['raw']}")
            f = round(r["dur"] * FPS)
            seg = {"kind": k, "path": r["path"], "start": t, "frames": f,
                   "lineno": r["lineno"], "text": [], "note": r["note"]}
            segs.append(seg)
            t += f
            if k == "speaking":
                speaking.append(seg)
            # narration rides ON the motion: a line still running carries across the cut
            vo_t = max(vo_t, seg["start"] / FPS)
        elif k == "insert":
            close()
            if not r["sheet_len"]:
                raise SheetError(f"line {r['lineno']}: insert needs an explicit len: {r['raw']}")
            f = round(r["sheet_len"] * FPS)
            segs.append({"kind": "insert", "path": r["path"], "start": t, "frames": f,
                         "lineno": r["lineno"], "text": [], "note": r["note"]})
            t += f
            vo_t = t / FPS
        elif k == "clip":
            close()
            f = round(r["dur"] * FPS)
            segs.append({"kind": "clip", "path": r["path"], "start": t, "frames": f,
                         "lineno": r["lineno"], "text": [], "note": r["note"]})
            t += f
            vo_t = (t - f) / FPS  # narration for this beat starts at the beat start
        elif k == "still":
            open_elastic = {"kind": "still", "path": r["path"], "start": t,
                            "min_dur": 0.0, "lineno": r["lineno"], "text": [],
                            "note": r["note"]}
        elif k == "card":
            close()
            vo_t = t / FPS
            overlay = r["note"].split("OVERLAY:", 1)[1].strip() if "OVERLAY:" in r["note"] else ""
            open_elastic = {"kind": "card", "path": r["path"], "start": t,
                            "min_dur": r["sheet_len"] or 0.0, "lineno": r["lineno"],
                            "note": r["note"],
                            "text": [{"lines": _split_lines(overlay), "y": 1650,
                                      "size": 62}] if overlay else []}
        elif k == "textcard":
            close()
            f = round(CARD_TEXT_SECONDS * FPS)
            segs.append({"kind": "textcard", "path": None, "start": t, "frames": f,
                         "lineno": r["lineno"], "note": r["note"],
                         "text": [{"lines": _split_lines(r["value"]), "y": None, "size": 96}]})
            t += f
            vo_t = t / FPS
        elif k == "caption":
            if open_elastic is None:
                raise SheetError(f"line {r['lineno']}: caption with no preceding still/card: {r['raw']}")
            open_elastic["text"].append({"lines": [r["value"]], "y": 220, "size": 58})
            notes.append(f"line {r['lineno']}: overlay caption drawn over the still hold only "
                         f"(its AT sits at the clip start; sheet says 'no added time')")
        elif k == "hold":
            # Silence beat. The sheet says "still holds, NO VO", so nothing is appended
            # and no VO is queued -- the VO cursor simply advances, which is exactly
            # what makes close() run the open still that much longer.
            if r["sheet_len"] is None:
                raise SheetError(f"line {r['lineno']}: NO-AUDIO HOLD needs an explicit len: {r['raw']}")
            if open_elastic is None:
                notes.append(f"line {r['lineno']}: NO-AUDIO HOLD with no still open - "
                             f"{r['sheet_len']:.2f}s of silence over the previous segment")
            vo_t += r["sheet_len"]
        elif k == "vo":
            vos.append({"at": vo_t, "path": r["path"], "dur": r["dur"], "lineno": r["lineno"]})
            vo_t += r["dur"]
    close()

    for s in speaking:
        a, b = s["start"] / FPS, (s["start"] + s["frames"]) / FPS
        for v in vos:
            if v["at"] < b - 1e-6 and v["at"] + v["dur"] > a + 1e-6:
                raise SheetError(
                    f"VO cue on line {v['lineno']} ({v['at']:.2f}-{v['at'] + v['dur']:.2f}s) "
                    f"overlaps SPEAKING clip on line {s['lineno']} ({a:.2f}-{b:.2f}s); "
                    f"a speaking clip's own audio IS the dialogue")
    return segs, vos, notes


def plan_md5(segs: list[dict], vos: list[dict]) -> str:
    """Stable fingerprint of the PLAN, not of any rendered file.

    Deliberately location-independent (basenames only) and float-rounded, so the
    same sheet + same assets hash identically from any checkout on any machine.
    Its job: prove a parser change did not silently move an existing sheet's cut.
    """
    doc = {
        "segments": [
            {"kind": s["kind"], "start": s["start"], "frames": s["frames"],
             "asset": Path(s["path"]).name if s["path"] else None,
             "text": [t["lines"] for t in s.get("text", [])]}
            for s in segs
        ],
        "vo": [{"at": round(v["at"], 4), "dur": round(v["dur"], 4),
                "asset": Path(v["path"]).name} for v in vos],
    }
    blob = json.dumps(doc, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.md5(blob).hexdigest()


def _split_lines(text: str) -> list[str]:
    return [p.strip() for p in text.split(" - ") if p.strip()]


# --- rendering -------------------------------------------------------------


def pick_font(explicit: Path | None) -> Path:
    if explicit:
        if not explicit.is_file():
            raise SheetError(f"font not found: {explicit}")
        return explicit
    for f in FONT_CANDIDATES:
        if f.is_file():
            return f
    raise SheetError("no usable font found; pass --font /path/to/font.ttf")


def _drawtexts(text_specs: list[dict], font: str) -> list[str]:
    """One drawtext per line; text comes from files so nothing needs escaping."""
    out = []
    for si, spec in enumerate(text_specs):
        n = len(spec["lines"])
        for li in range(n):
            if spec["y"] is None:  # vertically centered block
                y = f"(h-th)/2+{int((li - (n - 1) / 2) * spec['size'] * 1.35)}"
            else:
                y = str(spec["y"] + int(li * spec["size"] * 1.35))
            out.append(
                f"drawtext=fontfile={font}:textfile=t{si}_{li}.txt:fontsize={spec['size']}"
                f":fontcolor=white:borderw=6:bordercolor=black@0.9:x=(w-tw)/2:y={y}"
            )
    return out


def render_segment(seg: dict, tmp: Path, font: str) -> Path:
    out = tmp / f"seg{seg['start']:07d}.mp4"
    dur = seg["frames"] / FPS
    # text + font live in a private cwd per segment, so drawtext takes bare
    # relative filenames and no Windows path escaping is ever needed
    seg_dir = tmp / f"w{seg['start']:07d}"
    seg_dir.mkdir(exist_ok=True)
    shutil.copy(tmp / font, seg_dir / font)
    for si, spec in enumerate(seg["text"]):
        for li, line in enumerate(spec["lines"]):
            (seg_dir / f"t{si}_{li}.txt").write_text(line, encoding="utf-8")

    silence = ["-f", "lavfi", "-t", f"{dur:.4f}", "-i", "anullsrc=r=48000:cl=stereo"]
    draws = _drawtexts(seg["text"], font)

    if seg["kind"] in MOTION_KINDS:
        vf = [f"scale={W}:-2", f"crop={W}:{H}", f"fps={FPS}", "setsar=1", *draws]
        cmd = ["ffmpeg", "-y", "-v", "error", "-i", str(seg["path"]),
               "-vf", ",".join(vf), "-af", "aresample=48000,aformat=channel_layouts=stereo",
               "-frames:v", str(seg["frames"])]
    elif seg["kind"] == "textcard":
        vf = [*draws] or ["null"]
        cmd = ["ffmpeg", "-y", "-v", "error",
               "-f", "lavfi", "-i", f"color=c=black:s={W}x{H}:r={FPS}", *silence,
               "-vf", ",".join(vf), "-frames:v", str(seg["frames"])]
    else:  # still / card / insert -- single-frame + zoompan d=frames (the multiplier trap)
        n = seg["frames"]
        # ponytail: crop at source res first, zoompan outputs final size directly
        vf = [f"crop=iw:'min(ih,iw*{H}/{W})'",
              f"zoompan=z='min(1+0.05*on/{max(n - 1, 1)},1.05)':d={n}"
              f":x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':s={W}x{H}:fps={FPS}",
              "setsar=1", *draws]
        cmd = ["ffmpeg", "-y", "-v", "error", "-i", str(seg["path"]), *silence,
               "-vf", ",".join(vf), "-frames:v", str(n)]

    cmd += ["-c:v", "libx264", "-preset", "medium", "-crf", "20", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
            "-video_track_timescale", str(FPS * 1000), str(out)]
    subprocess.run(cmd, check=True, cwd=seg_dir)
    return out


def has_drawtext() -> bool:
    """True when the ffmpeg on PATH has the drawtext filter (it needs libfreetype)."""
    out = subprocess.run(["ffmpeg", "-hide_banner", "-filters"], capture_output=True, text=True)
    return re.search(r"\bdrawtext\b", out.stdout) is not None


def render(segs: list[dict], vos: list[dict], out_path: Path, tmp: Path,
           font_path: Path) -> None:
    texted = sum(1 for s in segs if s["text"])
    if texted and not has_drawtext():
        # Say it before any encode starts, instead of a traceback from the first text segment.
        raise SheetError(
            f"the ffmpeg on PATH ({shutil.which('ffmpeg')}) has no drawtext filter, and "
            f"{texted} of {len(segs)} segments draw text. Some static builds leave it out. "
            "Put an ffmpeg that lists drawtext in `ffmpeg -filters` first on PATH.")
    shutil.copy(font_path, tmp / "font.ttf")
    font = "font.ttf"

    with ThreadPoolExecutor(max_workers=4) as pool:
        for i, (seg, path) in enumerate(zip(segs, pool.map(
                lambda s: render_segment(s, tmp, font), segs)), 1):
            seg["file"] = path
            print(f"  [{i}/{len(segs)}] {seg['kind']:9s} "
                  f"{seg['frames'] / FPS:6.2f}s  {Path(seg.get('path') or '(text card)').name}")

    listing = tmp / "concat.txt"
    listing.write_text("".join(f"file '{s['file'].as_posix()}'\n" for s in segs), encoding="utf-8")
    bed = tmp / "bed.mp4"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0",
                    "-i", str(listing), "-c", "copy", str(bed)], check=True)

    # Does the concatenated bed actually HAVE audio? Some source clips are
    # video-only. Without this the graph below binds [0:a] against a stream that
    # does not exist and ffmpeg fails with the unhelpful
    # "Error binding filtergraph inputs/outputs: Invalid argument".
    probe = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a",
                            "-show_entries", "stream=codec_type", "-of", "csv=p=0", str(bed)],
                           capture_output=True, text=True)
    bed_has_audio = "audio" in (probe.stdout or "")

    cmd = ["ffmpeg", "-y", "-v", "error", "-i", str(bed)]
    if not bed_has_audio:
        # Silent bed of the right shape so every downstream label still resolves.
        # MUST be duration-bounded: anullsrc is infinite, and amix's `duration=first`
        # takes its length from this input -- unbounded, the render never terminates.
        total_s = sum(s["frames"] for s in segs) / FPS
        cmd += ["-f", "lavfi", "-i", f"anullsrc=r=48000:cl=stereo:d={total_s:.3f}"]
    for v in vos:
        cmd += ["-i", str(v["path"])]
    # speaking clips carry the dialogue themselves -> never ducked (sheets with none
    # keep the exact original single-value filter)
    talk = [s for s in segs if s["kind"] == "speaking"]
    # index 0 is the bed's own audio when it has one; otherwise index 1 is the
    # synthesized silence and the VO inputs shift by one.
    bedsrc = "[0:a]" if bed_has_audio else "[1:a]"
    voff = 1 if bed_has_audio else 2
    if talk:
        spans = "+".join(f"between(t,{s['start'] / FPS:.4f},"
                         f"{(s['start'] + s['frames']) / FPS:.4f})" for s in talk)
        parts = [f"{bedsrc}volume='if({spans},1.0,{BED_VOLUME})':eval=frame[bed]"]
    else:
        parts = [f"{bedsrc}volume={BED_VOLUME}[bed]"]
    labels = ["[bed]"]
    for i, v in enumerate(vos, voff):
        parts.append(f"[{i}:a]aresample=48000,aformat=channel_layouts=stereo,"
                     f"adelay={round(v['at'] * 1000)}:all=1[v{i}]")
        labels.append(f"[v{i}]")
    parts.append(f"{''.join(labels)}amix=inputs={len(labels)}:normalize=0"
                 f":duration=first:dropout_transition=0[aout]")
    cmd += ["-filter_complex", ";".join(parts), "-map", "0:v", "-c:v", "copy",
            "-map", "[aout]", "-c:a", "aac", "-b:a", "192k",
            "-movflags", "+faststart", str(out_path)]
    subprocess.run(cmd, check=True)


# --- self-check ------------------------------------------------------------

GOOD_SHEET = """
## TRACK A - video + narration (in order)

| AT | element | len | note |
|---|---|---|---|
| **0:00.00** | [A] clip 01 - HOOK - clip [`01-hook.mp4`] play FULL | 5.09s | x |
| **0:05.09** | [A] still [`01-hook.png`] | 17.09s | slow ~105% zoom |
| **0:05.09** | [A] OVERLAY caption: HELLO - WORLD |  | text over still |
| **0:00.00** |     > [A] VO [`vo-01.mp3`] | 15.49s | y |
| **0:15.49** |     > [A] VO [`vo-02.mp3`] | 6.69s | y |
| **0:22.18** | [A] TITLE CARD - CHAPTER ONE - THE SETUP | 3.00s | card |
| **0:25.18** | [A] -- SECTION BREAK -- |  | no clip |
| **0:25.18** | [A] card [`card-stats.png`] | 11.23s | OVERLAY: SUBJECT A - Score: 42 |
| **0:25.18** |     > [A] VO [`vo-03.mp3`] | 11.23s | y |
"""

MOTION_SHEET = """
## TRACK A - video + narration (in order)

| AT | element | len | note |
|---|---|---|---|
| **0:00.00** | [A] -- PART 1 -- |  | marker |
| **0:00.00** | [A] clip a - approach - clip [`m-a.mp4`] play MOTION | 10.00s | windup |
| **0:10.00** | [A] clip b - connect - clip [`m-b.mp4`] play MOTION chain | 12.00s | cut-on-action |
| **0:10.00** |     > [A] VO [`vo-04.mp3`] | 8.00s | narration over the motion |
| **0:22.00** | [A] clip c - speech - clip [`m-c.mp4`] play SPEAKING | 9.00s | born-speaking |
| **0:31.00** | [A] insert still [`freeze.png`] | 1.50s | deliberate freeze |
| **0:32.50** | [A] insert card [`stat.png`] | 8.00s | stat card |
"""

DIALECT_SHEET = """
## TRACK A

| AT | element | len | note |
|---|---|---|---|
| **0:00.00** | [A] RECAP - cold open [`card-stats.png`] | 2.00s | labelled card, no `card` keyword |
| **0:00.00** |     > [A] VO vo-01 |  | VO referenced by ID, not path |
| **0:02.00** | [A] clip 02 - no play directive [`01-hook.mp4`] |  | bare clip row |
| **0:07.00** | [A] insert still [`freeze.png`] | 1.00s | resets the cursor to the timeline head |
| **0:08.00** | [A] still [`01-hook.png`] |  | elastic hold |
| **0:08.00** | [A] NO-AUDIO HOLD - beat of silence | 4.00s | pushes the cursor, adds no row |
| **0:11.00** | [A] END CARD \u2014 THE END | 3.00s | em-dash dialect |
| **0:14.00** | [A] A AND B - STILL STANDING card |  | trailing-word text card |
"""

BAD_SHEETS = {
    "unknown element shape": "## TRACK A\n\n| AT | element | len | note |\n"
                             "| **0:00.00** | [A] fade to black over 2s |  | ? |\n",
    "bad timestamp": "## TRACK A\n\n| AT | element | len | note |\n"
                     "| **oh:no** | [A] still [`01-hook.png`] | 1.0s | x |\n",
    "wrong column count": "## TRACK A\n\n| AT | element | len |\n"
                          "| **0:00.00** | [A] still [`01-hook.png`] | 1.0s |\n",
    "bad length": "## TRACK A\n\n| AT | element | len | note |\n"
                  "| **0:00.00** | [A] still [`01-hook.png`] | eleven | x |\n",
    "caption before any still": "## TRACK A\n\n| AT | element | len | note |\n"
                                "| **0:00.00** | [A] OVERLAY caption: ORPHAN |  | x |\n",
    "chain with no preceding clip":
        "## TRACK A\n\n| AT | element | len | note |\n"
        "| **0:00.00** | [A] insert card [`stat.png`] | 3.0s | x |\n"
        "| **0:03.00** | [A] clip b - clip [`m-b.mp4`] play MOTION chain | 5.0s | x |\n",
    "insert with no explicit len":
        "## TRACK A\n\n| AT | element | len | note |\n"
        "| **0:00.00** | [A] insert still [`freeze.png`] |  | x |\n",
    "VO over a speaking clip":
        "## TRACK A\n\n| AT | element | len | note |\n"
        "| **0:00.00** | [A] clip c - clip [`m-c.mp4`] play SPEAKING | 9.0s | x |\n"
        "| **0:00.00** |     > [A] VO [`vo-04.mp3`] | 8.0s | x |\n",
}

FAKE_DURS = {"01-hook.mp4": 5.0417, "01-hook.png": 0, "card-stats.png": 0,
             "vo-01.mp3": 15.46, "vo-02.mp3": 6.69, "vo-03.mp3": 11.23,
             "m-a.mp4": 10.0, "m-b.mp4": 12.0, "m-c.mp4": 9.0,
             "freeze.png": 0, "stat.png": 0, "vo-04.mp3": 8.0}


def _inject(rows: list[dict]) -> list[dict]:
    """Stand in for resolve_assets: the real path re-probes, here we test the algorithm."""
    for r in rows:
        if r["kind"] == "void":
            r["kind"] = "vo"
            r["value"] += ".mp3"
        if r["kind"] in _ASSET_KINDS:
            r["path"] = Path(r["value"])
            r["dur"] = FAKE_DURS[r["value"]]
    return rows


def self_check() -> int:
    rows = parse_sheet(GOOD_SHEET)
    kinds = [r["kind"] for r in rows]
    assert kinds == ["clip", "still", "caption", "vo", "vo", "textcard", "marker",
                     "card", "vo"], kinds
    assert rows[0]["value"] == "01-hook.mp4" and rows[0]["sheet_at"] == 0.0
    assert rows[5]["value"] == "CHAPTER ONE - THE SETUP"
    assert rows[3]["sheet_len"] == 15.49

    segs, vos, notes = build_timeline(_inject(rows))
    assert [s["kind"] for s in segs] == ["clip", "still", "textcard", "card"], segs
    assert segs[0]["frames"] == 121, segs[0]  # 5.0417s @24
    # still fills to the end of the beat's narration: 15.46+6.69 = 22.15s -> 532 frames
    assert segs[1]["start"] == 121 and segs[1]["frames"] == 532 - 121, segs[1]
    assert segs[2]["frames"] == 72, segs[2]  # 3.00s text card
    assert segs[3]["frames"] == round(11.23 * FPS), segs[3]
    assert [round(v["at"], 2) for v in vos] == [0.0, 15.46, 25.17], vos
    assert len(segs[1]["text"]) == 1 and segs[1]["text"][0]["lines"] == ["HELLO - WORLD"]
    assert segs[3]["text"][0]["lines"] == ["SUBJECT A", "Score: 42"]
    assert any("marker" in n for n in notes)
    print("PASS  legacy rows -> expected structure (9 rows, 4 segments, 3 VO cues)")

    # --- motion-primary grammar ---
    frows = parse_sheet(MOTION_SHEET)
    assert [r["kind"] for r in frows] == ["marker", "motion", "motion", "vo",
                                          "speaking", "insert", "insert"], frows
    assert frows[2]["chain"] and not frows[1]["chain"]
    fsegs, fvos, fnotes = build_timeline(_inject(frows))
    assert [s["kind"] for s in fsegs] == ["motion", "motion", "speaking",
                                          "insert", "insert"], fsegs
    # motion-primary: clips butt-join, NO still-hold inserted between them
    assert [s["start"] for s in fsegs] == [0, 240, 528, 744, 780], fsegs
    assert [s["frames"] for s in fsegs] == [240, 288, 216, 36, 192], fsegs
    assert fvos[0]["at"] == 10.0, fvos  # narration rides the motion from that clip's start
    print("PASS  motion-primary rows -> 5 butt-joined segments, chain asserted")

    # --- older dialects still parse to a timeline ---
    drows = parse_sheet(DIALECT_SHEET)
    assert [r["kind"] for r in drows] == ["card", "void", "clip", "insert", "still",
                                          "hold", "textcard", "textcard"], drows
    assert drows[1]["value"] == "vo-01", drows[1]
    assert drows[6]["value"] == "THE END" and drows[7]["value"] == "A AND B - STILL STANDING"
    dsegs, dvos, _ = build_timeline(_inject(drows))
    assert [s["kind"] for s in dsegs] == ["card", "clip", "insert", "still", "textcard",
                                          "textcard"], dsegs
    # the NO-AUDIO HOLD adds 4.00s of silence to the open still, appending no row
    assert dsegs[3]["frames"] == round(4.0 * FPS), dsegs[3]
    print("PASS  older dialects  -> labelled card, VO-by-id, bare clip, hold, em-dash card")

    # --- plan md5 is stable and content-sensitive ---
    h1 = plan_md5(*build_timeline(_inject(parse_sheet(GOOD_SHEET)))[:2])
    h2 = plan_md5(*build_timeline(_inject(parse_sheet(GOOD_SHEET)))[:2])
    assert h1 == h2, (h1, h2)
    # the sheet's own numbers are advisory: editing a declared len moves nothing,
    # because every duration comes from the measured file (or a fixed constant)
    edited = GOOD_SHEET.replace("| 15.49s | y |", "| 99.00s | y |")
    assert plan_md5(*build_timeline(_inject(parse_sheet(edited)))[:2]) == h1
    # swapping in a longer narration file DOES move the cut
    retimed = GOOD_SHEET.replace("[`vo-02.mp3`]", "[`vo-03.mp3`]")
    assert plan_md5(*build_timeline(_inject(parse_sheet(retimed)))[:2]) != h1
    print(f"PASS  plan md5 stable -> {h1} (changes when the cut changes)")

    for label, bad in BAD_SHEETS.items():
        try:
            build_timeline(_inject(parse_sheet(bad)))
        except SheetError as e:
            assert "line" in str(e) or "column" in str(e), e
            print(f"PASS  {label:28s} -> SheetError: {e}")
        else:
            print(f"FAIL  {label}: expected SheetError, got none")
            return 1

    missing = Path(__file__).parent / "no-such-dir" / "sheet.md"
    try:
        resolve_assets(parse_sheet(GOOD_SHEET), missing, [])
    except SheetError as e:
        assert "asset not found" in str(e), e
        print(f"PASS  missing asset               -> SheetError: {str(e)[:80]}...")
    else:
        print("FAIL  missing asset: expected SheetError")
        return 1
    return 0


# --- demo ------------------------------------------------------------------

DEMO_MD5 = "a94de25e5af4e03e8d4d2425e24a19b5"  # regenerated by --demo --update-md5


def demo(update_md5: bool) -> int:
    """One-command end-to-end proof on the bundled synthetic example."""
    here = Path(__file__).parent
    sheet = here / "example" / "demo-sheet.md"
    if not sheet.is_file():
        print(f"ERROR: example sheet missing: {sheet}")
        return 1
    print("== self-check ==")
    if self_check():
        return 1

    print("\n== example sheet: parse + resolve + plan ==")
    rows = parse_sheet(sheet.read_text(encoding="utf-8"))
    resolve_assets(rows, sheet, [])
    segs, vos, notes = build_timeline(rows)
    print_plan(sheet, rows, segs, vos, notes)

    h = plan_md5(segs, vos)
    if update_md5:
        src = Path(__file__).read_text(encoding="utf-8")
        Path(__file__).write_text(
            src.replace(f'DEMO_MD5 = "{DEMO_MD5}"', f'DEMO_MD5 = "{h}"'), encoding="utf-8")
        print(f"\nDEMO_MD5 updated -> {h}")
        return 0
    print(f"\n== determinism check ==\nplan md5 {h}")
    if h != DEMO_MD5:
        print(f"FAIL  expected {DEMO_MD5} - the example's cut changed")
        return 1
    print("PASS  matches the recorded plan md5")

    out = here / "example" / "demo-out.mp4"
    print(f"\n== render -> {out} ==")
    try:
        with tempfile.TemporaryDirectory(prefix="cuesheet-") as td:
            render(segs, vos, out, Path(td), pick_font(None))
    except SheetError as e:
        print(f"FAIL  cannot render on this machine: {e}")
        return 1
    total = sum(s["frames"] for s in segs) / FPS
    actual = ffprobe_duration(out)
    print(f"\nDONE  {out.name}  {actual:.2f}s (plan {total:.2f}s)  "
          f"{out.stat().st_size / 1e6:.2f} MB")
    if abs(actual - total) > 1.0:
        print(f"FAIL  output differs from plan by {abs(actual - total):.2f}s")
        return 1
    print("PASS  rendered runtime matches the plan")

    # The video-only regression case: nothing in the bed has an audio stream, so the
    # narration graph has to bind against a synthesized, DURATION-BOUNDED silent bed.
    # (anullsrc is infinite; unbounded, amix duration=first never terminates.)
    print("\n== video-only sources -> synthesized silent bed ==")
    ssheet = here / "example" / "silent-source-sheet.md"
    srows = parse_sheet(ssheet.read_text(encoding="utf-8"))
    resolve_assets(srows, ssheet, [])
    ssegs, svos, _ = build_timeline(srows)
    sout = here / "example" / "demo-silent-source-out.mp4"
    with tempfile.TemporaryDirectory(prefix="cuesheet-") as td:
        render(ssegs, svos, sout, Path(td), pick_font(None))
    streams = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type",
         "-of", "csv=p=0", str(sout)], capture_output=True, text=True).stdout
    if "audio" not in streams:
        print("FAIL  no audio stream in the output; the silent bed did not bind")
        return 1
    print(f"PASS  {sout.name}  {ffprobe_duration(sout):.2f}s, narration audible over "
          f"silent-source footage")
    return 0


# --- main ------------------------------------------------------------------


def print_plan(sheet: Path, rows: list[dict], segs: list[dict], vos: list[dict],
               notes: list[str]) -> None:
    total = sum(s["frames"] for s in segs) / FPS
    vo_end = max((v["at"] + v["dur"] for v in vos), default=0.0)
    print(f"\n{sheet.name}: {len(rows)} rows -> {len(segs)} video segments, {len(vos)} VO cues")
    print(f"computed runtime {total:.2f}s ({int(total // 60)}:{total % 60:05.2f})  "
          f"| narration ends {vo_end:.2f}s")
    for s in segs:
        print(f"  {s['start'] / FPS:7.2f}  {s['kind']:9s} {s['frames'] / FPS:6.2f}s  "
              f"{Path(s['path']).name if s['path'] else '(text card)'}"
              + (f"  +text: {'; '.join(' / '.join(t['lines']) for t in s['text'])}"
                 if s["text"] else ""))
    if notes:
        print("\nrows needing interpretation (review flags):")
        for n in notes:
            print(f"  - {n}")


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("sheet", nargs="?", type=Path, help="path to the cue sheet .md")
    ap.add_argument("-o", "--out", type=Path, help="output .mp4")
    ap.add_argument("--assets", type=Path, action="append", default=[],
                    metavar="DIR", help="asset dir, repeatable; searched in the order given")
    ap.add_argument("--font", type=Path, help="TTF for text cards / overlays")
    ap.add_argument("--dry-run", action="store_true", help="parse + verify assets, print plan")
    ap.add_argument("--plan-md5", action="store_true",
                    help="print ONLY the plan fingerprint (determinism check)")
    ap.add_argument("--self-check", action="store_true", help="run the built-in test harness")
    ap.add_argument("--demo", action="store_true",
                    help="self-check + the bundled example, end to end")
    ap.add_argument("--update-md5", action="store_true", help=argparse.SUPPRESS)
    args = ap.parse_args()

    if args.demo:
        return demo(args.update_md5)
    if args.self_check:
        return self_check()
    if not args.sheet:
        ap.error("sheet is required (or use --demo / --self-check)")

    try:
        font = pick_font(args.font) if not (args.dry_run or args.plan_md5) else None
        rows = parse_sheet(args.sheet.read_text(encoding="utf-8"))
        resolve_assets(rows, args.sheet, args.assets)
        segs, vos, notes = build_timeline(rows)
    except SheetError as e:
        print(f"SHEET ERROR: {e}")
        return 1

    if args.plan_md5:
        print(plan_md5(segs, vos))
        return 0

    print_plan(args.sheet, rows, segs, vos, notes)
    print(f"\nplan md5 {plan_md5(segs, vos)}")

    if args.dry_run:
        print("DRY RUN - all assets verified, nothing rendered.")
        return 0
    if not args.out:
        print("ERROR: -o/--out required to render")
        return 1

    total = sum(s["frames"] for s in segs) / FPS
    args.out.parent.mkdir(parents=True, exist_ok=True)
    t0 = time.time()
    print(f"\nrendering {len(segs)} segments -> {args.out}")
    try:
        with tempfile.TemporaryDirectory(prefix="cuesheet-") as td:
            render(segs, vos, args.out, Path(td), font)
    except SheetError as e:
        print(f"ERROR: {e}")
        return 1
    actual = ffprobe_duration(args.out)
    print(f"\nDONE  {args.out}  {actual:.2f}s  "
          f"{args.out.stat().st_size / 1e6:.1f} MB  in {time.time() - t0:.0f}s wall")
    if abs(actual - total) > 1.0:
        print(f"WARNING: output {actual:.2f}s differs from plan {total:.2f}s by "
              f"{abs(actual - total):.2f}s")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
