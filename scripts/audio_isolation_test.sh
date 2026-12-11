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
#
# RATE pinning (rc.10): bare 'dmix:CARD=…,DEV=0' lets the FIRST
# client fix the slave rate; a different-rate second stream then
# fails to negotiate and drifts silent while reporting 'playing'
# (defect #005 rc.9 repro: 44.1k MP3 cue vs 48k video). Pin
# RATE=48000 — 'dmix:CARD=Device_1,DEV=0,RATE=48000' — so every
# client presents identical params and VLC resamples normally.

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

echo "== audio isolation test (rc.7 — instance-flag + dmix) =="
echo "user: $(id -un)   media: $MEDIA   dur: ${DUR}s"
echo "device: ${DEV:-<unset — system default>}"
echo "env: WAYLAND_DISPLAY=${WAYLAND_DISPLAY:-<none>} " \
  "XDG_RUNTIME_DIR=${XDG_RUNTIME_DIR:-<none>} DISPLAY=${DISPLAY:-<none>}"
[ -x "$VENV_PY" ] || { echo "ERROR: venv python missing: $VENV_PY" >&2; exit 1; }
[ -n "$MEDIA" ] && [ -f "$MEDIA" ] || \
  { echo "ERROR: media file required: $0 <file> [seconds]" >&2; exit 2; }

# Endpoint availability probe (mirrors runtime _probe_endpoint) —
# 1s of raw silence; a bad spec fails HERE, not mid-play.
if command -v aplay >/dev/null 2>&1 && [ -n "$DEV" ]; then
  if aplay -D "$DEV" -t raw -f S16_LE -r 48000 -c 2 -d 1 \
      /dev/zero >/dev/null 2>&1; then
    echo "endpoint probe: opened $DEV"
  else
    echo "endpoint probe: FAILED to open $DEV:"
    aplay -D "$DEV" -t raw -f S16_LE -r 48000 -c 2 -d 1 \
      /dev/zero 2>&1 | tail -3
  fi
fi

# MM_STREAMS=N runs N concurrent playback processes — the rc.8 dmix
# validation: with 'dmix:CARD=…' ALL streams must be audible /
# hold a PCM handle; with 'plughw:…' the second stream fails EBUSY.
run_one() {   # $1 = stream label, $2 = media file
  MM_AUDIO_DEVICE="$DEV" MM_NO_VIDEO="${MM_NO_VIDEO:-}" \
  "$VENV_PY" - "$2" "$DUR" "$1" <<'PY'
import sys, time, os
import vlc

path, dur, label = sys.argv[1], float(sys.argv[2]), sys.argv[3]
dev = os.environ.get("MM_AUDIO_DEVICE") or None

def pcm_fds():
    try:
        return [os.readlink(f"/proc/self/fd/{f}")
                for f in os.listdir("/proc/self/fd")
                if os.path.exists(f"/proc/self/fd/{f}") and
                os.readlink(f"/proc/self/fd/{f}").startswith(
                    "/dev/snd/pcmC") and
                os.readlink(f"/proc/self/fd/{f}").endswith("p")]
    except OSError:
        return []

print(f"[{label}] libvlc:", vlc.libvlc_get_version().decode())

# THE PROVEN CLI, in Python: aout + device AT INSTANCE CONSTRUCTION.
args = ["--no-video-title-show", "--verbose=1"]
if dev:
    args += ["--aout=alsa", f"--alsa-audio-device={dev}"]
if os.environ.get("MM_NO_VIDEO"):
    args.append("--no-video")
print(f"[{label}] instance args:", " ".join(args))
inst = vlc.Instance(*args)

p = inst.media_player_new()
p.audio_set_volume(82)
media = inst.media_new(path)
p.set_media(media)
print(f"[{label}] play()…")
p.play()
time.sleep(1.5)
print(f"[{label}] mid-play: state={p.get_state()} "
      f"tracks={p.audio_get_track_count()} "
      f"selected={p.audio_get_track()} "
      f"mute={p.audio_get_mute()} vol={p.audio_get_volume()} "
      f"pcm_fds={pcm_fds()}")
time.sleep(max(0.0, dur - 1.5))
print(f"[{label}] end: state={p.get_state()} "
      f"tracks={p.audio_get_track_count()} "
      f"selected={p.audio_get_track()} "
      f"mute={p.audio_get_mute()} vol={p.audio_get_volume()} "
      f"pcm_fds={pcm_fds()}")
p.set_pause(0)
p.stop()
print(f"[{label}] done — was audio audible?")
PY
}

STREAMS="${MM_STREAMS:-1}"
if [ "$STREAMS" -gt 1 ] 2>/dev/null; then
  # Per-stream media files — DIFFERENT content proves distinguishable
  # mixing (identical clips can't show the streams are independent).
  M1="${MM_MEDIA1:-$MEDIA}"
  M2="${MM_MEDIA2:-$MEDIA}"
  M3="${MM_MEDIA3:-$MEDIA}"
  M4="${MM_MEDIA4:-$MEDIA}"
  echo "== concurrent-streams validation: $STREAMS streams via " \
    "${DEV:-<default>} =="
  echo "   dmix:CARD=… must hold a PCM fd on EVERY stream;"
  echo "   plughw:… exclusive access fails EBUSY on stream 2+."
  echo "   use DIFFERENT files, ideally mixed rates (48k video +" \
    "44.1k MP3) to prove RATE=48000 resampling."
  echo "   media: s1=$M1 s2=$M2"
  for i in $(seq 1 "$STREAMS"); do
    case $i in
      1) f="$M1";; 2) f="$M2";; 3) f="$M3";; *) f="$M4";;
    esac
    run_one "s$i" "$f" &
  done
  wait
  echo "== concurrent run complete =="
  exit 0
fi
run_one "main" "$MEDIA"
