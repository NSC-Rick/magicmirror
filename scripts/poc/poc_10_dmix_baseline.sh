#!/usr/bin/env bash
# poc_10_dmix_baseline.sh — CONTROL: the current rc.10 architecture.
# Two concurrent libVLC streams on the pinned dmix endpoint:
#   s1 = video clip (embedded dialogue, ~48k)
#   s2 = MP3 SFX (44.1k Elevenlabs)
# Expected: reproduces the reported failure (s2 silent / clocks
# drift / RESULT FAIL) — confirms the repro is stable before
# alternatives are scored.
#
# Usage: sudo -u rick bash scripts/poc/poc_10_dmix_baseline.sh

set -u
REPO="$(cd "$(dirname "$0")/../.." && pwd)"
PY="$REPO/runtime/venv/bin/python"
MEDIA="${MEDIA:-$HOME/magicmirror-data/media}"
VIDEO="${MM_VIDEO:-$MEDIA/SANTA-ASK-001-v01.mp4}"
SFX="${MM_SFX:-$MEDIA/BELLMisc-Cinematic_Santa_slei-Elevenlabs.mp3}"
DEV="${MM_AUDIO_DEVICE:-dmix:CARD=Device_1,DEV=0,RATE=48000}"
DUR="${MM_DUR:-8}"

[ -f "$VIDEO" ] || { echo "missing VIDEO: $VIDEO"; exit 2; }
[ -f "$SFX" ]   || { echo "missing SFX: $SFX"; exit 2; }

echo "== poc_10 dmix baseline (current architecture) =="
echo "   device: $DEV   dur: ${DUR}s   vol: ${MM_VOL:-25}%"

MM_NO_VIDEO=1 "$PY" "$REPO/scripts/poc/poc_lib.py" \
  "$SFX" "$DUR" "s2-sfx" \
  --aout=alsa "--alsa-audio-device=$DEV" &
sleep 0.4
"$PY" "$REPO/scripts/poc/poc_lib.py" \
  "$VIDEO" "$DUR" "s1-video" \
  --aout=alsa "--alsa-audio-device=$DEV" --no-video &
wait
echo "== poc_10 done — were BOTH audible and distinguishable? =="
