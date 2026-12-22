# cuesheet-assemble

Assemble a finished video from a **markdown cue sheet** and a folder of assets, using
nothing but `ffmpeg`, `ffprobe` and the Python standard library. You write a table —
one row per clip, still, card and narration line — and the tool lays it out on a
frame-exact timeline, holds stills for exactly as long as the narration under them
runs, ducks clip audio beneath voice-over, and concatenates the result. There is no
NLE project file, no timeline GUI, no JSON intermediate to hand-maintain: the sheet a
human already writes to plan the edit *is* the build script. Every row must match a
known shape or the run fails and names the offending line; every duration is
re-measured from the file, because hand-typed sheet numbers drift and the whole point
is that the same sheet plus the same assets always produces the same cut.

```
uv run cuesheet_assemble.py --demo
```

That one command needs no arguments and no setup beyond `ffmpeg` on PATH: it runs the
built-in test harness, plans the bundled synthetic example, verifies the plan's md5
against the recorded value, renders it, and renders the video-only regression case.
Exit 0 means all of it passed. Then, for your own sheet:

```
uv run cuesheet_assemble.py my-sheet.md --dry-run --assets ./footage --assets ./audio
uv run cuesheet_assemble.py my-sheet.md -o out.mp4 --assets ./footage --assets ./audio
```

Requires Python 3.11+ (run it with [uv](https://docs.astral.sh/uv/), which reads the
PEP 723 header — there are no dependencies to install) and `ffmpeg`/`ffprobe` on PATH.
The ffmpeg build must include the `drawtext` filter (`ffmpeg -filters` lists it). Some
static builds leave it out; a sheet that draws text then stops before rendering and says so.

## The sheet

Everything outside a `## TRACK A` heading is ignored, so the sheet can carry
frontmatter, prose, notes to yourself and a second commentary track. Inside it, a
four-column table:

| AT | element | len | note |
|---|---|---|---|
| **0:00.00** | [A] clip 01 - HOOK - clip [`01-hook.mp4`] play FULL | 4.00s | video-only source |
| **0:04.00** | [A] still [`01-hook.png`] | 1.00s | holds while the beat's narration plays |
| **0:00.00** |     > [A] VO [`vo-01.mp3`] | 3.00s | narration |

`AT` and `len` are **advisory**: they exist because a person reads this table too. The
tool re-probes every file and uses the measured duration. The one exception is
`insert`, which is a deliberate freeze of a stated length and therefore *must* declare
one.

### Dialect table

Real cue sheets written by hand over months do not agree with each other. Rather than
force a rewrite of old sheets, the parser accepts every shape that has occurred:

| Row shape | Kind | Timeline effect |
|---|---|---|
| `[A] clip … [`x.mp4`] play FULL` | clip | plays full; a following `still` holds out the rest of the beat's narration |
| `[A] clip … [`x.mp4`]` (no directive) | clip | same as `play FULL` |
| `[A] clip … [`x.mp4`] play MOTION` | motion | plays full, timeline advances, **no** still-hold after |
| `… play MOTION chain` | motion | same, and asserts the previous segment is a clip (cut-on-action butt-join; error if it is not) |
| `… play SPEAKING` | speaking | the clip's own audio **is** the dialogue: never ducked, and any narration cue overlapping its span is a parse error naming both rows |
| `[A] still [`x.png`]` | still | elastic hold with a slow ~105% zoom; its length is whatever the narration needs |
| `[A] card [`x.png`]` | card | elastic like `still`, plus `OVERLAY:` text from the note column |
| `[A] LABEL - text [`x.png`]` | card | labelled-card dialect: a human label between `[A]` and the file |
| `[A] insert still\|card [`x.png`]` + len | insert | deliberate freeze of an **explicit** duration (len required) |
| `[A] TITLE CARD - TEXT` / `END CARD - TEXT` | textcard | fixed-length black card; `—` and `–` accepted as well as `-` |
| `[A] SOME TEXT card` | textcard | trailing-word dialect. Deliberately matched last; it is the broadest pattern |
| `[A] OVERLAY caption: TEXT` | caption | drawn over the currently-open still/card, adds no time |
| `[A] -- ANYTHING --` | marker | none; recorded as a review note |
| `[A] NO-AUDIO HOLD` + len | hold | silence beat: appends no segment, pushes the narration cursor, so the open still simply runs longer |
| `> [A] VO [`x.mp3`]` | vo | narration cue, laid back-to-back from the measured length |
| `> [A] VO some-id` | vo | narration by **ID**: resolved as `some-id.mp3` against the search path |

Text is split on ` - ` into lines, so `TITLE CARD - ONE - TWO` is a two-line card.

### Asset resolution

`--assets DIR` is repeatable and **ordered**; after those, the sheet's own directory
and then its `assets/` subdirectory are searched. First hit wins, the order never
changes between runs, and lookup is deliberately non-recursive — a resolver that
walks a tree starts resolving differently the day someone drops a file into it. A file
the sheet names and the search path does not contain is a hard failure naming the row,
never a skipped segment.

## The md5 determinism story

This tool grew by accretion: a parser written against one sheet, then widened to
swallow three older ones with different row shapes. The obvious risk in that kind of
change is not a crash — it is a *silent re-cut*, where an old sheet still parses but
now lands a still two frames later than it used to, and nobody notices until they are
watching the export.

So the plan has a fingerprint. `--plan-md5` prints one hash of the entire computed
timeline: every segment's kind, start frame, frame count, asset basename and overlay
text, plus every narration cue's start, duration and file. It is deliberately
location-independent (basenames only) and float-rounded, so the same sheet and assets
hash identically from any checkout on any machine.

Narration length is part of that hash, so it is measured as decoded samples divided by
the sample rate, not read from the file header. The header length of an MP3 differs
between ffprobe versions (some include about 30 ms of encoder padding, some do not),
which made `--demo` fail its own fingerprint on ffmpeg 6.1.1 and 7.0.2. Checked on
2026-12-22: the bundled example hashes to the recorded value on ffmpeg 6.1.1 and 7.0.2,
and `--demo` passes end to end on 6.1.1 (Ubuntu). If your sheets were fingerprinted with
an ffprobe that reported the padded length, their hash changes once with this version.

```
uv run cuesheet_assemble.py old-sheet.md --plan-md5 --assets ./footage
```

Record that before touching the parser. Change the parser. Run it again. If the hash
moved, you re-cut a sheet you promised not to touch. In the tool's own history, six
new dialect patterns were **appended, never inserted** — every original pattern still
matches first — and the reference sheet's plan hashed byte-identically before and
after, re-verified across every subsequent change. That check is the reason the
widening was safe to ship, and `--demo` runs the same check against the bundled
example on every run.

## Limits

**Voice-over length drift is not solved, and this is the big one.** The tool trusts the
*files*: a narration cue occupies exactly as many seconds as its mp3 actually contains,
and the stills above it stretch to match. What it cannot know is whether that mp3 is
the take you meant. In the project this was extracted from, one episode's sheet was
written against narration that was later re-recorded, and five of its cues ended up
with durations that disagreed with the sheet — two of them catastrophically: files
lasting 2.00 seconds where the sheet expected 6.83 and 16.30, roughly 19 seconds of a
24-second shortfall. Every one of those rows resolved, probed and assembled without a
single error. The tool would have happily shipped an episode with most of one
character's dialogue missing, on time, at the correct frame rate. **A truncated,
re-recorded or wrong-take audio file is invisible to this tool.** Compare the sheet's
declared `len` against the probed duration yourself before you trust an export; a
`--dry-run` plan next to the sheet makes the disagreement obvious to a human, which is
currently the only detector there is.

Other ceilings, honestly:

- **Vertical 1080×1920 at 24fps, hard-coded** (`W, H, FPS` at the top of the file).
  Sources are scaled and centre-cropped to fill. Change the constants if you need
  something else; there is no per-sheet override.
- **Hard cuts only.** No crossfades, no transitions, no speed ramps. The only motion
  applied to a still is a fixed slow ~105% zoom.
- **No music or sound-effect bed.** Clip audio and narration are the entire mix. The
  sheets this grew from named an editor's built-in library assets that do not exist as
  files, so music was never in scope.
- **Ducking is a single global level** (`BED_VOLUME = 0.5`), applied to clip audio
  whenever a `SPEAKING` clip is not on screen. No per-cue levels, no sidechain.
- **The `AT` column is never validated against the computed timeline.** A sheet whose
  timestamps have drifted far from reality parses and builds happily; only the printed
  plan reveals it.
- **Text rendering is `drawtext` with a bold system font**, centred, white on a black
  outline. No fonts are bundled; the first of a few well-known paths that exists is
  used unless you pass `--font`. Long lines are not wrapped — split them with ` - `.
- **Segments are re-encoded individually** (libx264, crf 20, preset medium, 4 at a
  time) and then concatenated with stream copy. Assembly cost scales with runtime, and
  every source is re-encoded even if it already matched the target format.
- **A caption row is attached to whatever still or card is open**, not to its own `AT`.
  If your sheet's captions are meant to be independently timed, they are not.

## Example

`example/` holds a sheet exercising every dialect in the table above and ~148 KB of
synthetic assets: solid-colour video, single-colour PNGs and sine-tone "narration",
all generated by `example/make-assets.sh`. Nothing there is real footage. One clip is
deliberately **video-only** — a common state for footage out of an image-to-video
generator — which is what the second half of `--demo` regression-tests: when nothing in
the concatenated bed has an audio stream, the narration filter graph is given a
synthesized silent bed instead, and that bed *must* be duration-bounded, because
`anullsrc` is infinite and `amix duration=first` would otherwise take its length from
it and never terminate.

## Motion-design pipeline (sample)

[`motion-pipeline/`](motion-pipeline/README.md) is a separate, sample-stage tool in this
repo: a JSON brief goes in, a headless renderer writes one MP4, and a checker reads the
MP4 back and compares it with the brief. The sample brief renders
[`samples/sample-motion-01.mp4`](motion-pipeline/samples/sample-motion-01.mp4)
(1080x1920, 30 fps, 6.0 s). The cue-sheet assembler above is unchanged by it.

## License

MIT — see [LICENSE](LICENSE).
