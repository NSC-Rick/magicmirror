#!/usr/bin/env bash
# poc_50_endurance.sh — the exact defect #005 repro pattern, repeated:
#   cycle: video WITH a concurrent SFX cue, then a SECOND video.
# Mirrors the 'simple test' experience: cue must be audible AND the
# following video must retain audio. N cycles, no restarts.
#
# MM_ROUTE controls the audio route under test:
#   auto  (default) = no --aout flag  → server path
#   pulse           = --aout=pulse
#   dmix            = --aout=alsa --alsa-audio-device=$MM_AUDIO_DEVICE
#
# Usage: sudo -u rick MM_ROUTE=auto MM_CYCLES=3 \
#          bash scripts/poc/poc_50_endurance.sh

set -u
REPO="$(cd "$(dirname "$0")/../.." && pwd)"
PY="$REPO/runtime/venv/bin/python"
MEDIA="${MEDIA:-$HOME/magicmirror-data/media}"
V1="${MM_VIDEO:-$MEDIA/SANTA-ASK-001-v01.mp4}"
V2="${MM_VIDEO2:-$MEDIA/SANTA-LAUGH-001-v01.mp4}"
SFX="${MM_SFX:-$MEDIA/BELLMisc-Cinematic_Santa_slei-Elevenlabs.mp3}"
DUR="${MM_DUR:-6}"
CYCLES="${MM_CYCLES:-3}"
ROUTE="${MM_ROUTE:-auto}"

export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
export PULSE_RUNTIME_PATH="${PULSE_RUNTIME_PATH:-$XDG_RUNTIME_DIR/pulse}"

case "$ROUTE" in
  auto)  AOUT_ARGS="" ;;
  pulse) AOUT_ARGS="--aout=pulse" ;;
  dmix)  AOUT_ARGS="--aout=alsa --alsa-audio-device=${MM_AUDIO_DEVICE:-dmix:CARD=Device_1,DEV=0,RATE=48000}" ;;
  *) echo "unknown MM_ROUTE=$ROUTE"; exit 2 ;;
esac

echo "== poc_50 endurance — $CYCLES cycles on route=$ROUTE =="
pass=0; fail=0
for c in $(seq 1 "$CYCLES"); do
  echo "--- cycle $c: video1 + SFX cue, then video2 ---"
  MM_NO_VIDEO=1 "$PY" "$REPO/scripts/poc/poc_lib.py" \
    "$SFX" "$DUR" "c${c}-sfx" $AOUT_ARGS &
  sleep 0.4
  "$PY" "$REPO/scripts/poc/poc_lib.py" \
    "$V1" "$DUR" "c${c}-v1" --no-video $AOUT_ARGS
  r1=$?
  "$PY" "$REPO/scripts/poc/poc_lib.py" \
    "$V2" "$DUR" "c${c}-v2" --no-video $AOUT_ARGS
  r2=$?
  if [ "$r1" -eq 0 ] && [ "$r2" -eq 0 ]; then
    pass=$((pass + 1)); echo "cycle $c: PASS"
  else
    fail=$((fail + 1)); echo "cycle $c: FAIL"
  fi
done
echo "RESULT endurance route=$ROUTE: $pass PASS / $fail FAIL" \
  "of $CYCLES cycles"
[ "$fail" -eq 0 ]
