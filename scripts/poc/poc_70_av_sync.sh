#!/usr/bin/env bash
# poc_70_av_sync.sh — PoC B commissioning runner.
#
# Synchronized video (libVLC vout) + dialogue (decoded PCM → unified
# mixer → ONE aplay stream) + independent SFX, per the PoC-B spec.
# Runs the deterministic mixer selftest first, then the AV scenario:
#   Santa video+dialogue → bells in → gain → duck → natural END,
#   --cycles N times on ONE open output.
#
# Video renders to the ACTIVE session display — run as the service
# user with the labwc session up and the Runtime STOPPED.
#
# Usage: sudo -u rick bash scripts/poc/poc_70_av_sync.sh
#   MM_CYCLES=5 MM_MASTER=0.6 for the acceptance run.
#   MM_FULLSCREEN=0 for a windowed test.
#   MM_AV_DELAY_US / MM_APLAY_BUFFER_US tune latency.

set -u
REPO="$(cd "$(dirname "$0")/../.." && pwd)"
PY="${MM_POC_PY:-}"
[ -z "$PY" ] && [ -x "$REPO/.venv-poc/bin/python" ] && \
  PY="$REPO/.venv-poc/bin/python"
[ -z "$PY" ] && PY="$REPO/runtime/venv/bin/python"
MEDIA="${MEDIA:-$HOME/magicmirror-data/media}"
VIDEO="${MM_VIDEO:-$MEDIA/SANTA-ASK-001-v01.mp4}"
SFX="${MM_SFX:-$MEDIA/BELLMisc-Cinematic_Santa_slei-Elevenlabs.mp3}"
DEV="${MM_AUDIO_DEVICE:-plughw:CARD=Device_1,DEV=0}"
CYCLES="${MM_CYCLES:-1}"
MASTER="${MM_MASTER:-0.4}"
MAX_S="${MM_MAX_S:-180}"

# --- session/display env for libVLC vout (same as commissioning) ---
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
  return 1
}
detect_env || echo "WARN: no display session env found — vout may fail"

export MM_AUDIO_DEVICE="$DEV"

echo "== PoC B — synchronized audiovisual playback =="
echo "   python: $PY ($("$PY" -V 2>&1))"
echo "   video:  $VIDEO"
echo "   sfx:    $SFX   dev: $DEV  cycles: $CYCLES  master: $MASTER"

# --- dependency + API compatibility preflight (before ANY test) ---
prefail=0
for f in "$VIDEO" "$SFX"; do
  [ -f "$f" ] || { echo "preflight FAIL: missing $f"; prefail=1; }
done
command -v aplay >/dev/null || \
  { echo "preflight FAIL: aplay missing"; prefail=1; }
"$PY" - <<'PY' || prefail=1
import sys
try:
    import vlc
except ImportError as e:
    print(f"preflight FAIL: {e} — install into the PoC venv: "
          f"pip install python-vlc")
    sys.exit(1)
try:
    mp = vlc.Instance("--quiet").media_player_new()
except Exception as e:
    print(f"preflight FAIL: vlc init: {e}"); sys.exit(1)
for fn in ("audio_set_callbacks", "audio_set_format",
           "audio_set_delay"):
    if not hasattr(mp, fn):
        print(f"preflight FAIL: MediaPlayer lacks {fn} — "
              f"python-vlc/libvlc too old")
        sys.exit(1)
print(f"preflight OK: python-vlc + libvlc "
      f"{vlc.libvlc_get_version().decode()}")
try:
    import numpy
    print(f"preflight: numpy {numpy.__version__}")
except ImportError:
    print("preflight WARN: no numpy — pure-python mixing (slower)")
PY
[ "$prefail" -ne 0 ] && { echo "preflight failed — aborting"; exit 1; }

echo "   mixer selftest (fake sink):"
"$PY" "$REPO/scripts/poc/mixer_poc.py" --selftest || {
  echo "selftest FAILED — aborting before hardware"; exit 1; }
echo "   vlc-source regression (fake clock, no hardware):"
"$PY" "$REPO/scripts/poc/av_poc.py" --avselftest || {
  echo "avselftest FAILED — aborting"; exit 1; }
echo "   vlc binding smoketest (real libvlc, --no-video):"
timeout -s TERM -k 10 30 \
  "$PY" "$REPO/scripts/poc/av_poc.py" --smoketest --video "$VIDEO" \
  || { echo "smoketest FAILED — aborting"; exit 1; }

echo; echo "----- audiovisual run -----"
timeout -s TERM -k 10 "$MAX_S" \
  "$PY" "$REPO/scripts/poc/av_poc.py" \
  --video "$VIDEO" --sfx "$SFX" --device "$DEV" \
  --cycles "$CYCLES" --master "$MASTER" --max-s "$MAX_S"
rc=$?
[ "$rc" -eq 124 ] && echo "hit external timeout ($MAX_S s)"
echo "== PoC B complete (rc=$rc) =="
exit "$rc"
