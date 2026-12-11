#!/usr/bin/env bash
# poc_71_av_predecode.sh — PoC B2 commissioning runner.
# Video-only libVLC (--no-audio) + ffmpeg-predecoded dialogue through
# the validated unified mixer. Gate order:
#   preflight → mixer selftest → preselftest → smoketest → AV run.
#
# Usage: sudo -u rick bash scripts/poc/poc_71_av_predecode.sh
#   MM_CYCLES=5 MM_MASTER=0.6 for endurance.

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
detect_env || echo "WARN: no display session env found"

export MM_AUDIO_DEVICE="$DEV"
export PYTHONUNBUFFERED=1           # smoketest died on buffered output
export PYTHONFAULTHANDLER=1         # native crash → traceback

echo "== PoC B2 — predecoded synchronized playback =="
echo "   python: $PY ($("$PY" -V 2>&1))"
echo "   video:  $VIDEO  sfx: $SFX"
echo "   dev: $DEV  cycles: $CYCLES  master: $MASTER"

prefail=0
for f in "$VIDEO" "$SFX"; do
  [ -f "$f" ] || { echo "preflight FAIL: missing $f"; prefail=1; }
done
for t in aplay ffmpeg ffprobe; do
  command -v "$t" >/dev/null || \
    { echo "preflight FAIL: $t missing"; prefail=1; }
done
"$PY" - <<'PY' || prefail=1
import sys
try:
    import vlc
    mp = vlc.Instance("--quiet").media_player_new()
    print(f"preflight OK: libvlc "
          f"{vlc.libvlc_get_version().decode()}")
except Exception as e:
    print(f"preflight FAIL: {e} — pip install python-vlc")
    sys.exit(1)
PY
[ "$prefail" -ne 0 ] && { echo "preflight failed"; exit 1; }

"$PY" -X faulthandler "$REPO/scripts/poc/mixer_poc.py" \
  --selftest || { echo "mixer selftest FAILED"; exit 1; }
"$PY" -X faulthandler "$REPO/scripts/poc/av_pre_poc.py" \
  --preselftest || { echo "preselftest FAILED"; exit 1; }
echo "   predecode smoketest (real ffmpeg + vlc --no-audio):"
_t0=$SECONDS
timeout -s TERM -k 10 30 \
  "$PY" -X faulthandler "$REPO/scripts/poc/av_pre_poc.py" \
  --smoketest --video "$VIDEO" --sfx "$SFX"
rc=$?
echo "   smoketest rc=$rc elapsed=$((SECONDS - _t0))s"
[ "$rc" -ne 0 ] && { echo "smoketest FAILED"; exit "$rc"; }

echo; echo "----- audiovisual run -----"
_t0=$SECONDS
timeout -s TERM -k 10 "$MAX_S" \
  "$PY" -X faulthandler "$REPO/scripts/poc/av_pre_poc.py" \
  --video "$VIDEO" --sfx "$SFX" --device "$DEV" \
  --cycles "$CYCLES" --master "$MASTER" --max-s "$MAX_S" \
  --video-vol "${MM_VIDEO_VOL:-1.0}" \
  --sfx-vol "${MM_SFX_VOL:-1.0}" \
  --av-sync-ms "${MM_AV_SYNC_MS:-0}"
rc=$?
echo "   av run rc=$rc elapsed=$((SECONDS - _t0))s"
[ "$rc" -eq 124 ] && echo "hit external timeout ($MAX_S s)"
echo "== PoC B2 complete (rc=$rc) =="
exit "$rc"
