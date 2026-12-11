#!/usr/bin/env bash
# Magic Mirror — audio isolation test (defect #005, rc.6).
#
# Minimal Python libVLC playback — a faithful port of the PROVEN CLI:
#   cvlc -I dummy --aout=alsa \
#        --alsa-audio-device='plughw:CARD=Device_1,DEV=0' \
#        --no-video --play-and-exit --verbose=1 <file>
#
# NO AudioEngine, Experience Director, warm-up, dual-player or
# executor. The device goes into vlc.Instance() at construction —
# exactly where the working CLI put it — NOT via the
# audio_output_device_set API that kept resetting to 'default'.
#
# Usage (on the Pi, as the service user — sudo -u rick if needed):
#   bash scripts/audio_isolation_test.sh <media-file> [seconds]
#   MM_AUDIO_DEVICE='plughw:CARD=Device_1,DEV=0' \
#     bash scripts/audio_isolation_test.sh ~/magicmirror-data/media/x.mp4
#
# MM_NO_VIDEO=1 adds --no-video (audio-only check, no display needed).
# Device defaults to the commissioned audio.output_device in
# runtime/config.yaml. Wayland/XDG env auto-detected as in
# display_commission.sh.

set -u
REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
VENV_PY="$REPO_DIR/runtime/venv/bin/python"
MEDIA="${1:-}"
DUR="${2:-10}"

# --- resolve device: explicit env > config.yaml > none ----------------
DEV="${MM_AUDIO_DEVICE:-}"
if [ -z "$DEV" ]; then
  DEV=$(sed -n 's/^ *output_device:[[:space:]]*//p' \
        "$REPO_DIR/runtime/config.yaml" 2>/dev/null | \
        head -1 | tr -d "\"'" | tr -d ' ')
fi

# --- Wayland/X11 session env (same auto-detect as commissioning) ------
detect_env() {
  [ -n "${WAYLAND_DISPLAY:-}" ] && [ -n "${XDG_RUNTIME_DIR:-}" ] && \
    return 0
  local d s
  for d in /run/user/*/; do
    for s in "$d"wayland-*; do
      if [ -S "$s" ]; then
        export XDG_RUNTIME_DIR="${d%/}"
        export WAYLAND_DISPLAY="$(basename "$s")"
        export DISPLAY=:0
        return 0
      fi
    done
  done
  for s in /tmp/.X11-unix/X*; do
    [ -S "$s" ] && { export DISPLAY=":${s##*X}"; return 0; }
  done
}
detect_env || true

echo "== audio isolation test (rc.6 — instance-flag pin) =="
echo "user: $(id -un)   media: $MEDIA   dur: ${DUR}s"
echo "device: ${DEV:-<unset — system default>}"
echo "env: WAYLAND_DISPLAY=${WAYLAND_DISPLAY:-<none>} " \
  "XDG_RUNTIME_DIR=${XDG_RUNTIME_DIR:-<none>} DISPLAY=${DISPLAY:-<none>}"
[ -x "$VENV_PY" ] || { echo "ERROR: venv python missing: $VENV_PY" >&2; exit 1; }
[ -n "$MEDIA" ] && [ -f "$MEDIA" ] || \
  { echo "ERROR: media file required: $0 <file> [seconds]" >&2; exit 2; }

MM_AUDIO_DEVICE="$DEV" MM_NO_VIDEO="${MM_NO_VIDEO:-}" \
"$VENV_PY" - "$MEDIA" "$DUR" <<'PY'
import sys, time, os
import vlc

path, dur = sys.argv[1], float(sys.argv[2])
dev = os.environ.get("MM_AUDIO_DEVICE") or None

print("libvlc:", vlc.libvlc_get_version().decode())

# THE PROVEN CLI, in Python: aout + device AT INSTANCE CONSTRUCTION.
args = ["--no-video-title-show", "--verbose=1"]
if dev:
    args += ["--aout=alsa", f"--alsa-audio-device={dev}"]
if os.environ.get("MM_NO_VIDEO"):
    args.append("--no-video")
print("instance args:", " ".join(args))
inst = vlc.Instance(*args)

p = inst.media_player_new()
p.audio_set_volume(82)
media = inst.media_new(path)
p.set_media(media)
print("play()…")
p.play()
time.sleep(1.5)
print(f"mid-play: state={p.get_state()} "
      f"tracks={p.audio_get_track_count()} "
      f"selected={p.audio_get_track()} "
      f"mute={p.audio_get_mute()} vol={p.audio_get_volume()}")
time.sleep(max(0.0, dur - 1.5))
print(f"end: state={p.get_state()} "
      f"tracks={p.audio_get_track_count()} "
      f"selected={p.audio_get_track()} "
      f"mute={p.audio_get_mute()} vol={p.audio_get_volume()}")
p.set_pause(0)
p.stop()
print("done — was audio audible?")
PY
