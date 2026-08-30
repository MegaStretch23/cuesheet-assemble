# Video-only sources

`01-hook.mp4` carries no audio stream at all — a common state for footage exported
from an image-to-video generator. Assembling from *only* such clips means the
concatenated bed has no audio track for the narration filter graph to bind to.
This sheet is the regression case for that path.

## TRACK A

| AT | element | len | note |
|---|---|---|---|
| **0:00.00** | [A] clip 01 - clip [`01-hook.mp4`] play FULL | 4.00s | video-only source |
| **0:04.00** | [A] still [`01-hook.png`] |  | holds out the narration |
| **0:00.00** |     > [A] VO [`vo-01.mp3`] | 3.00s | must still be audible in the output |
| **0:03.00** |     > [A] VO [`vo-02.mp3`] | 2.00s | back to back |
