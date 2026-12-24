# motion-pipeline (sample)

A headless renderer and a brief-vs-output checker for short vertical motion-text videos.
One JSON brief in, one MP4 out, then the checker reads the MP4 back and compares it with
the brief.

This is a **sample**. It shows that the chain works end to end on one brief. It does not
show that anyone buys it, and it contains no client, sales or revenue claims.

## Files

| file | role |
|---|---|
| `brief.schema.json` | JSON Schema (2020-12) for the brief, `motion-brief/1` |
| `brief_schema.py` | loads and validates a brief; shared by the renderer and the checker |
| `render.py` | renderer entrypoint: brief -> MP4 (+ a `.render.json` sidecar) |
| `check.py` | brief-vs-output checker: MP4 + brief -> PASS/FAIL per check |
| `briefs/sample-brief.json` | the sample brief (1080x1920, 30 fps, 6.0 s) |
| `briefs/wrong-brief.json` | a deliberately wrong brief, kept as a negative fixture |
| `samples/sample-motion-01.mp4` | the rendered sample |
| `proof/` | the logged runs: render, checker on both briefs, invalid-brief refusal |

## Run

Needs `ffmpeg` and `ffprobe` on PATH and [uv](https://docs.astral.sh/uv/). The scripts
declare their Python dependencies in PEP 723 headers, so there is nothing to install.

```
PYTHONUTF8=1 uv run motion-pipeline/render.py motion-pipeline/briefs/sample-brief.json -o out.mp4
PYTHONUTF8=1 uv run motion-pipeline/check.py motion-pipeline/briefs/sample-brief.json out.mp4
```

`render.py` exits 0 on success, 1 if the brief is invalid or a line does not fit the canvas,
and 2 if ffmpeg fails. `check.py` exits 0 when every check passes and 1 when any fails.

## What the template does

- A solid background colour fills the canvas.
- Up to 12 text lines, each with its own start, optional end, top `y`, size and colour.
  Each line fades in over `motion.fade_s` while rising `motion.rise_px`, then stays until its end.
  A line with `start_s` 0 is shown at once, so the first frame (the cover a player shows) is not blank.
- An optional narration file, delayed to `audio.start_s` and scaled by `audio.gain`.

Text is rasterised with Pillow and composited with ffmpeg. The build of ffmpeg on this
server has no `drawtext` filter, so the template does not use it.

## What the checker verifies

Container duration, codec, pixel format, size, frame rate, audio present if and only if the
brief asks for it, the background pixel colour, and for each line: its colour appears in its
band once the fade has finished and does not appear before its start.

It does not read the words. A line is matched by colour and position, not by OCR.
