#!/bin/sh
# Regenerates the synthetic demo assets. They are committed, so you never need to
# run this -- it is here so you can see that nothing in example/assets is real
# footage: solid-colour video, flat-tone audio, single-colour PNGs.
set -e
cd "$(dirname "$0")/assets"

mkv() { # name colour seconds  -> video+audio clip
  ffmpeg -y -v error \
    -f lavfi -i "color=c=$2:s=540x960:r=24:d=$3" \
    -f lavfi -i "sine=frequency=${4:-220}:sample_rate=48000:duration=$3" \
    -c:v libx264 -preset veryfast -crf 34 -pix_fmt yuv420p \
    -c:a aac -b:a 48k -ar 48000 -ac 2 -shortest "$1"
}
mkv_silent() { # name colour seconds -> VIDEO-ONLY clip (exercises the silent bed)
  ffmpeg -y -v error -f lavfi -i "color=c=$2:s=540x960:r=24:d=$3" \
    -c:v libx264 -preset veryfast -crf 34 -pix_fmt yuv420p "$1"
}
mkpng() { ffmpeg -y -v error -f lavfi -i "color=c=$2:s=540x960" -frames:v 1 "$1"; }
mkmp3() { ffmpeg -y -v error -f lavfi \
  -i "sine=frequency=$3:sample_rate=44100:duration=$2" -b:a 32k "$1"; }

mkv_silent 01-hook.mp4  0x1b2a3c 4
mkv        m-a.mp4      0x3c2a1b 3 330
mkv        m-b.mp4      0x2a3c1b 3 392
mkv        m-c.mp4      0x3c1b2a 3 262

mkpng 01-hook.png   0x24384f
mkpng card-stats.png 0x4f3824
mkpng freeze.png    0x384f24

mkmp3 vo-01.mp3 3.0 180
mkmp3 vo-02.mp3 2.0 200
mkmp3 vo-03.mp3 2.5 240
mkmp3 vo-04.mp3 2.0 300
