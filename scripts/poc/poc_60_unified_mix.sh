#!/usr/bin/env bash
# poc_60_unified_mix.sh — PoC A commissioning runner.
#
# Runs the SAME real-time mixing scenario through each candidate
# single-stream output backend, 5 cycles each:
#   1. direct ALSA   (plughw:CARD=Device_1,DEV=0 — proven audible)
#   2. native pipewire (pw-cat/pacat — proven audible)
#
# Scenario per cycle (one open output stream throughout):
#   Santa dialogue → bells cue in → bells gain adjust → duck step →
#   bells out → second dialogue clip — output never reopens.
#
# Requires: aplay + (pw-cat|pacat) + ffmpeg; run as service user with
# the runtime STOPPED so the mixer is the only client.
#
# Usage: sudo -u rick bash scripts/poc/poc_60_unified_mix.sh [alsa|pipewire|both]

set -u
REPO="$(cd "$(dirname "$0")/../.." && pwd)"
# shellcheck source=../mm_paths.sh
. "$REPO/scripts/mm_paths.sh"
# shellcheck source=poc_env.sh
. "$REPO/scripts/poc/poc_env.sh"
tty_guard_start
tty_guard_install
# Interpreter selection: MM_POC_PY override → isolated .venv-poc →
# runtime venv. PoC deps (numpy/audioop-lts) live in .venv-poc only —
# production dependencies are never touched.
PY="${MM_POC_PY:-}"
[ -z "$PY" ] && [ -x "$REPO/.venv-poc/bin/python" ] && \
  PY="$REPO/.venv-poc/bin/python"
[ -z "$PY" ] && PY="$REPO/runtime/venv/bin/python"
MEDIA="${MEDIA:-$(mm_media_dir)}"
# Fixtures: persistent commissioning dir first (survives reboot —
# generate via scripts/poc/gen_fixtures.sh), legacy /tmp fallback.
FIX="${MM_FIXTURE_DIR:-$(mm_home)/commissioning}"
pick() {  # $1=explicit env override  $2=fixture name  $3=media fallback
  [ -n "$1" ] && { printf '%s' "$1"; return; }
  [ -f "$FIX/$2" ] && { printf '%s' "$FIX/$2"; return; }
  [ -f "/tmp/$2" ] && { printf '%s' "/tmp/$2"; return; }
  printf '%s' "$3"
}
V1="$(pick "${MM_VIDEO:-}" mm-dialogue-test.wav \
     "$MEDIA/SANTA-ASK-001-v01.mp4")"
V2="$(pick "${MM_VIDEO2:-}" mm-dialogue-test.wav \
     "$MEDIA/SANTA-LAUGH-001-v01.mp4")"
SFX="$(pick "${MM_SFX:-}" mm-bells-test.wav \
     "$MEDIA/BELLMisc-Cinematic_Santa_slei-Elevenlabs.mp3")"
DEV="${MM_AUDIO_DEVICE:-plughw:CARD=Device_1,DEV=0}"
CYCLES="${MM_CYCLES:-1}"          # conservative first commissioning run
MASTER="${MM_MASTER:-0.25}"       # conservative volume
MAX_S="${MM_MAX_S:-120}"          # external hard bound
WHICH="${1:-both}"

export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"

echo "== PoC A — unified real-time mixer =="
echo "   python: $PY ($("$PY" -V 2>&1))"
echo "   deterministic regression (fake sink, no hardware):"
"$PY" "$REPO/scripts/poc/mixer_poc.py" --selftest </dev/null || {
  echo "selftest FAILED — fix before hardware run"; exit 1; }
echo "   v1=$V1"
echo "   v2=$V2"
echo "   sfx=$SFX  dev=$DEV  cycles=$CYCLES master=$MASTER"
echo "   LISTEN: bells must be AUDIBLE over Santa, ducked, removable;"
echo "   second clip must start with no gap/reopen."

rc_all=0
run() {
  echo; echo "----- backend: $1 -----"
  # External watchdog: TERM at MAX_S, KILL 10s later — the PoC can
  # never outlive its bound even if the mixer wedges on a device.
  timeout -s TERM -k 10 "$MAX_S" \
    "$PY" "$REPO/scripts/poc/mixer_poc.py" \
    --backend "$1" --device "$DEV" \
    --video1 "$V1" --video2 "$V2" --sfx "$SFX" \
    --cycles "$CYCLES" --master "$MASTER" --max-s "$MAX_S" \
    </dev/null
  rc=$?
  [ "$rc" -eq 124 ] && echo "   $1: hit external timeout ($MAX_S s)"
  [ "$rc" -ne 0 ] && rc_all=$rc
}

case "$WHICH" in
  alsa) run alsa ;;
  pipewire) run pipewire ;;
  both) run alsa; run pipewire ;;
  *) echo "usage: $0 [alsa|pipewire|both]"; exit 2 ;;
esac

echo; echo "== PoC A complete (rc=$rc_all) =="
exit "$rc_all"
