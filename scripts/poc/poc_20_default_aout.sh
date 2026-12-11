#!/usr/bin/env bash
# poc_20_default_aout.sh — architecture B: libVLC AUTO aout.
# NO --aout flag, NO device pin — the pre-v0.9 path. libVLC picks the
# best output module; with a reachable pipewire-pulse server that's
# 'pulse' → the SERVER mixes/resamples every stream.
#
# Three concurrent clients, different sources:
#   v1 = libVLC video (dialogue)
#   s1 = libVLC MP3 SFX
#   s2 = paplay SFX (pulse-native client — proves non-VLC clients mix)
#
# Usage: sudo -u rick bash scripts/poc/poc_20_default_aout.sh

set -u
REPO="$(cd "$(dirname "$0")/../.." && pwd)"
PY="$REPO/runtime/venv/bin/python"
MEDIA="${MEDIA:-$HOME/magicmirror-data/media}"
VIDEO="${MM_VIDEO:-$MEDIA/SANTA-ASK-001-v01.mp4}"
SFX="${MM_SFX:-$MEDIA/BELLMisc-Cinematic_Santa_slei-Elevenlabs.mp3}"
SFX2="${MM_SFX2:-$SFX}"
DUR="${MM_DUR:-8}"

# Reach the user-session audio server exactly like the runtime unit.
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
export PULSE_RUNTIME_PATH="${PULSE_RUNTIME_PATH:-$XDG_RUNTIME_DIR/pulse}"

echo "== poc_20 libVLC auto-aout via audio server =="
echo "   XDG_RUNTIME_DIR=$XDG_RUNTIME_DIR"
command -v pactl >/dev/null && pactl info 2>/dev/null | \
  grep -E 'Server Name|Default Sink' || \
  echo "   WARNING: pactl info failed — server unreachable?"

MM_NO_VIDEO=1 "$PY" "$REPO/scripts/poc/poc_lib.py" \
  "$SFX" "$DUR" "s1-sfx-vlc" &
sleep 0.3
if command -v paplay >/dev/null && [ -f "$SFX2" ]; then
  MM_VOL= paplay --volume=16000 "$SFX2" &
  echo "   (s2 = paplay stream launched)"
fi
sleep 0.3
"$PY" "$REPO/scripts/poc/poc_lib.py" \
  "$VIDEO" "$DUR" "v1-video" --no-video &
wait
echo "== poc_20 done — all streams audible/distinguishable? =="
