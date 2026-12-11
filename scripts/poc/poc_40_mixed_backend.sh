#!/usr/bin/env bash
# poc_40_mixed_backend.sh — architecture D: libVLC video + a
# DIFFERENT playback library for SFX. Proves whether a non-VLC SFX
# path can coexist with the video pipeline on each audio route.
#
# For each reachable audio route (server, then dmix), plays:
#   v1 = libVLC video (auto/pulse aout)  +  s1 = alt-backend SFX
# Alt backends tried in order: paplay, pw-play, ffplay, mpg123, aplay.
#
# Usage: sudo -u rick bash scripts/poc/poc_40_mixed_backend.sh

set -u
REPO="$(cd "$(dirname "$0")/../.." && pwd)"
PY="$REPO/runtime/venv/bin/python"
MEDIA="${MEDIA:-$HOME/magicmirror-data/media}"
VIDEO="${MM_VIDEO:-$MEDIA/SANTA-ASK-001-v01.mp4}"
SFX="${MM_SFX:-$MEDIA/BELLMisc-Cinematic_Santa_slei-Elevenlabs.mp3}"
DUR="${MM_DUR:-8}"

export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
export PULSE_RUNTIME_PATH="${PULSE_RUNTIME_PATH:-$XDG_RUNTIME_DIR/pulse}"

sfx_player() {   # echo the command line for the first available player
  if command -v paplay >/dev/null; then echo "paplay --volume=16000"
  elif command -v pw-play >/dev/null; then echo "pw-play --volume=0.4"
  elif command -v ffplay >/dev/null; then
    echo "ffplay -nodisp -autoexit -loglevel error -volume 25"
  elif command -v mpg123 >/dev/null; then echo "mpg123 -q"
  else echo ""; fi
}

ALT=$(sfx_player)
[ -n "$ALT" ] || { echo "no alt SFX backend found"; exit 2; }
echo "== poc_40 mixed backend =="
echo "   SFX backend: $ALT"
echo "   video: libVLC auto-aout (server path)"

MM_NO_VIDEO=1 setsid $ALT "$SFX" >/dev/null 2>&1 &
sleep 0.4
"$PY" "$REPO/scripts/poc/poc_lib.py" \
  "$VIDEO" "$DUR" "v1-video" --no-video
wait
echo "== poc_40 done — video dialogue + $ALT SFX both audible? =="
