#!/usr/bin/env bash
# poc_30_pulse_pinned.sh — architecture C: libVLC --aout=pulse +
# EXPLICIT sink pin (the deterministic-routing variant of B).
# The commissioned USB speaker is pinned as the server sink BEFORE
# playback; every client then routes through it — the server mixes.
#
# MM_SINK overrides sink selection; default = first sink whose name
# mentions the USB card (alsa_output.usb-5a47_5858 / Device_1) or the
# literal sink index/name you pass.
#
# Usage: sudo -u rick bash scripts/poc/poc_30_pulse_pinned.sh

set -u
REPO="$(cd "$(dirname "$0")/../.." && pwd)"
PY="$REPO/runtime/venv/bin/python"
MEDIA="${MEDIA:-$HOME/magicmirror-data/media}"
VIDEO="${MM_VIDEO:-$MEDIA/SANTA-ASK-001-v01.mp4}"
SFX="${MM_SFX:-$MEDIA/BELLMisc-Cinematic_Santa_slei-Elevenlabs.mp3}"
DUR="${MM_DUR:-8}"

export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
export PULSE_RUNTIME_PATH="${PULSE_RUNTIME_PATH:-$XDG_RUNTIME_DIR/pulse}"

command -v pactl >/dev/null || { echo "pactl missing"; exit 2; }
SINK="${MM_SINK:-}"
if [ -z "$SINK" ]; then
  SINK=$(pactl list short sinks | grep -Ei '5a47|Device_1|usb' \
         | awk '{print $2}' | head -1)
  [ -z "$SINK" ] && SINK=$(pactl list short sinks | head -1 \
                           | awk '{print $2}')
fi
echo "== poc_30 aout=pulse, pinned sink =="
echo "   sinks:"; pactl list short sinks | sed 's/^/     /'
echo "   pinning default sink → $SINK"
pactl set-default-sink "$SINK" && pactl info | grep 'Default Sink'

MM_NO_VIDEO=1 "$PY" "$REPO/scripts/poc/poc_lib.py" \
  "$SFX" "$DUR" "s1-sfx" --aout=pulse &
sleep 0.4
"$PY" "$REPO/scripts/poc/poc_lib.py" \
  "$VIDEO" "$DUR" "v1-video" --aout=pulse --no-video &
wait
echo "== poc_30 done — both audible on the pinned USB sink? =="
