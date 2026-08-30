---
title: cuesheet-assemble demo
note: every asset here is synthetic (solid colours + sine tones). See make-assets.sh.
---

# Demo cue sheet

Everything outside the `## TRACK A` heading is ignored by the parser, so a sheet can
carry as much prose, frontmatter and Track B commentary as its author wants.

The `AT` and `len` columns are **advisory**. Every duration is re-measured from the
file with ffprobe; hand-typed sheet numbers drift and are never trusted. The columns
stay because a human reads this table too.

This one sheet deliberately mixes all supported dialects — see the README's table.

## TRACK A - video + narration (in order)

| AT | element | len | note |
|---|---|---|---|
| **0:00.00** | [A] clip 01 - HOOK - clip [`01-hook.mp4`] play FULL | 4.00s | video-only source: exercises the silent bed |
| **0:04.00** | [A] still [`01-hook.png`] | 1.00s | holds while the rest of the beat's narration plays |
| **0:04.00** | [A] OVERLAY caption: LINE ONE - LINE TWO |  | drawn over the still hold, adds no time |
| **0:00.00** |     > [A] VO [`vo-01.mp3`] | 3.00s | narration by path |
| **0:03.00** |     > [A] VO [`vo-02.mp3`] | 2.00s | back-to-back from the measured length |
| **0:05.00** | [A] TITLE CARD - CUESHEET ASSEMBLE - A DEMO | 3.00s | hyphen dialect |
| **0:08.00** | [A] -- SECTION: STATS -- |  | marker, no timeline effect |
| **0:08.00** | [A] STATS - subject A [`card-stats.png`] | 2.50s | labelled-card dialect - OVERLAY: SUBJECT A - Score: 42 |
| **0:08.00** |     > [A] VO vo-03 |  | narration by ID, not path |
| **0:10.50** | [A] -- SECTION: MOTION -- |  | marker |
| **0:10.50** | [A] clip a - clip [`m-a.mp4`] play MOTION | 3.00s | motion-primary: no still-hold after |
| **0:13.50** | [A] clip b - clip [`m-b.mp4`] play MOTION chain | 3.00s | chain asserts the previous segment is a clip |
| **0:13.50** |     > [A] VO [`vo-04.mp3`] | 2.00s | narration rides the motion, ducking the clip audio |
| **0:16.50** | [A] clip c - clip [`m-c.mp4`] play SPEAKING chain | 3.00s | own audio IS the dialogue: never ducked, no VO may overlap |
| **0:19.50** | [A] clip d - reprise [`m-a.mp4`] |  | bare clip row, no play directive |
| **0:22.50** | [A] insert still [`freeze.png`] | 1.50s | deliberate freeze of an explicit length |
| **0:24.00** | [A] still [`01-hook.png`] |  | elastic hold, length decided below |
| **0:24.00** | [A] NO-AUDIO HOLD - a beat of silence | 2.00s | pushes the cursor; the open still simply runs longer |
| **0:26.00** | [A] END CARD — THAT IS THE WHOLE FORMAT | 3.00s | em-dash dialect |
| **0:29.00** | [A] THANKS FOR WATCHING card |  | trailing-word text card |
