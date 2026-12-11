#!/usr/bin/env bash
# Magic Mirror — audio isolation test (defect #005, rc.5).
#
# Minimal libVLC playback — NO AudioEngine, Experience Director,
# warm-up, dual-player or executor. Distinguishes an underlying
# libVLC/ALSA problem from an application lifecycle defect.
#
# Usage (on the Pi, as the service user — sudo -u rick if needed):
#   bash scripts/audio_isolation_test.sh <media-file> [seconds]
#   MM_AUDIO_DEVICE='plughw:CARD=Device_1,DEV=0' \
#     bash scripts/audio_isolation_test.sh ~/magicmirror-data/media/santa.mp4
#
# Device defaults to the commissioned audio.output_device in
# runtime/config.yaml. Wayland/XDG env is auto-detected like
# display_commission.sh. Reports: device list, track count, selected
# track, mute, volume, aout errors — the full init chain.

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

echo "== audio isolation test =="
echo "user: $(id -un)   media: $MEDIA   dur: ${DUR}s"
echo "device: ${DEV:-<unset — system default>}"
echo "env: WAYLAND_DISPLAY=${WAYLAND_DISPLAY:-<none>} " \
  "XDG_RUNTIME_DIR=${XDG_RUNTIME_DIR:-<none>} DISPLAY=${DISPLAY:-<none>}"
[ -x "$VENV_PY" ] || { echo "ERROR: venv python missing: $VENV_PY" >&2; exit 1; }
[ -n "$MEDIA" ] && [ -f "$MEDIA" ] || \
  { echo "ERROR: media file required: $0 <file> [seconds]" >&2; exit 2; }

MM_AUDIO_DEVICE="$DEV" "$VENV_PY" - "$MEDIA" "$DUR" <<'PY'
import sys, time, os
import vlc

path, dur = sys.argv[1], float(sys.argv[2])
dev = os.environ.get("MM_AUDIO_DEVICE") or None

def enum_devices(inst):
    try:
        e = vlc.libvlc_audio_output_device_list_get(inst, "alsa")
        out = []
        while e:
            out.append((e.contents.device.decode()
                        if e.contents.device else "?",
                        e.contents.description.decode()
                        if e.contents.description else "?"))
            e = e.contents.next
        return out
    except Exception as ex:
        return [("?", f"enum failed: {ex}")]

# SAME instance flags as the production media path + --verbose=1
args = ["--no-video-title-show", "--verbose=1"]
if dev:
    args.append("--aout=alsa")
inst = vlc.Instance(*args)
print(f"[1] instance created (aout={'alsa' if dev else 'auto'})")
print("[2] alsa devices visible to libvlc:")
for devid, desc in enum_devices(inst):
    mark = "  <-- REQUESTED" if dev and devid == dev else ""
    print(f"      {devid!r}: {desc}{mark}")
if dev and not any(d == dev for d, _ in enum_devices(inst)):
    print("    WARNING: requested device NOT in libvlc's device list "
          "— aout will likely reject it")

p = inst.media_player_new()
p.audio_set_volume(82)
if dev:
    try:
        p.audio_output_set("alsa")
        print("[3] aout module 'alsa' selected on player")
    except Exception as ex:
        print(f"[3] audio_output_set failed: {ex}")
    try:
        rc = p.audio_output_device_set("alsa", dev)
        print(f"[4] pre-play device pin rc={rc}")
    except Exception as ex:
        print(f"[4] pre-play device pin failed: {ex}")

media = inst.media_new(path)
if dev:
    media.add_option("aout=alsa")
    media.add_option(f"alsa-audio-device={dev}")
p.set_media(media)
print("[5] play() starting…")
p.play()
time.sleep(1.5)
print(f"[6] mid-play: state={p.get_state()} "
      f"tracks={p.audio_get_track_count()} "
      f"selected={p.audio_get_track()} "
      f"mute={p.audio_get_mute()} vol={p.audio_get_volume()}")
if dev:
    rc = p.audio_output_device_set("alsa", dev)
    print(f"[7] live-aout device pin rc={rc}")
time.sleep(max(0.0, dur - 1.5))
print(f"[8] end: state={p.get_state()} "
      f"tracks={p.audio_get_track_count()} "
      f"selected={p.audio_get_track()} "
      f"mute={p.audio_get_mute()} vol={p.audio_get_volume()}")
p.set_pause(0)
p.stop()
print("done — was audio audible?")
PY
