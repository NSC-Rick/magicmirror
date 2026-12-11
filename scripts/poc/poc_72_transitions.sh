#!/usr/bin/env bash
# PoC C — seamless AV transition commissioning runner (isolated).
# preflight -> mixer selftest -> transselftest -> 1 A->B cycle.
#   sudo -u rick bash scripts/poc/poc_72_transitions.sh
#   sudo -u rick env MM_CYCLES=5 MM_MASTER=0.6 \
#     bash scripts/poc/poc_72_transitions.sh
# Env: MM_VIDEO_A MM_VIDEO_B MM_AMBIENCE MM_SFX MM_AUDIO_DEVICE
#      MM_AV_SYNC_MS MM_LEAD_MS MM_CYCLES MM_MASTER MM_MAX_S
#      MM_VA_VOL MM_VB_VOL MM_AMB_VOL MM_SFX_VOL MM_POC_PY
set -uo pipefail
cd "$(dirname "$0")/../.." && REPO="$PWD"
# shellcheck source=../mm_paths.sh
. "$REPO/scripts/mm_paths.sh"
# shellcheck source=poc_env.sh
. "$REPO/scripts/poc/poc_env.sh"
tty_guard_start
tty_guard_install
detect_session_env || \
  echo "WARN: no display session env found — vout may fail"

FIX="${MM_FIXTURE_DIR:-$(mm_home)/commissioning}"
pick() {  # $1=explicit env override  $2=fixture name  $3=fallback
  [ -n "$1" ] && { printf '%s' "$1"; return; }
  [ -f "$FIX/$2" ] && { printf '%s' "$FIX/$2"; return; }
  [ -f "/tmp/$2" ] && { printf '%s' "/tmp/$2"; return; }
  printf '%s' "$3"
}
VIDEO_A="$(pick "${MM_VIDEO_A:-}" mm-santa-a.mp4 /tmp/mm-santa-a.mp4)"
VIDEO_B="$(pick "${MM_VIDEO_B:-}" mm-santa-b.mp4 /tmp/mm-santa-b.mp4)"
AMBIENCE="$(pick "${MM_AMBIENCE:-${MM_SFX:-}}" mm-ambience-test.wav \
             /tmp/mm-ambience-test.wav)"
SFX="$(pick "${MM_SFX:-}" mm-bells-test.wav /tmp/mm-bells-test.wav)"
DEV="${MM_AUDIO_DEVICE:-plughw:CARD=Device_1,DEV=0}"
CYCLES="${MM_CYCLES:-1}"
MASTER="${MM_MASTER:-0.4}"
MAX_S="${MM_MAX_S:-300}"
COMP="${MM_AV_SYNC_MS:-250}"
LEAD="${MM_LEAD_MS:-$COMP}"
VA_VOL="${MM_VA_VOL:-1.0}"
VB_VOL="${MM_VB_VOL:-1.0}"
AMB_VOL="${MM_AMB_VOL:-0.5}"
SFX_VOL="${MM_SFX_VOL:-1.0}"
PY="${MM_POC_PY:-$REPO/.venv-poc/bin/python}"
[ -x "$PY" ] || PY="$REPO/studio/venv/bin/python"
[ -x "$PY" ] || PY="python3"

export MM_AUDIO_DEVICE="$DEV"
export PYTHONUNBUFFERED=1
export PYTHONFAULTHANDLER=1

echo "== PoC C: seamless AV transitions =="
echo "   py=$PY  dev=$DEV"
echo "   A=$VIDEO_A  B=$VIDEO_B"
echo "   amb=$AMBIENCE  sfx=$SFX"
echo "   cycles=$CYCLES master=$MASTER comp=${COMP}ms lead=${LEAD}ms"
echo "   display: WAYLAND=${WAYLAND_DISPLAY:-unset} " \
     "DISPLAY=${DISPLAY:-unset} XDG=${XDG_RUNTIME_DIR:-unset}"
echo "   audio pw-cat: $(command -v pw-cat || echo none)  " \
     "aplay: $(command -v aplay || echo MISSING)"

echo; echo "----- preflight -----"
fail=0
for f in "$VIDEO_A" "$VIDEO_B" "$AMBIENCE" "$SFX"; do
  [ -f "$f" ] && echo "   [OK] $f" || { echo "   [FAIL] $f"; fail=1; }
done
for tool in ffmpeg ffprobe aplay; do
  command -v "$tool" >/dev/null && echo "   [OK] $tool" \
    || { echo "   [FAIL] $tool"; fail=1; }
done
"$PY" -c "import vlc" 2>/dev/null && echo "   [OK] python-vlc" \
  || { echo "   [FAIL] python-vlc — install into .venv-poc:"; \
       echo "        .venv-poc/bin/pip install python-vlc"; fail=1; }
"$PY" - <<'EOF' && echo "   [OK] vlc API (MLP path)" \
  || { echo "   [FAIL] vlc API"; fail=1; }
import vlc
i = vlc.Instance("--no-video-title-show", "--quiet", "--no-audio")
mlp = i.media_list_player_new()
mp = mlp.get_media_player()
for m in ("play", "stop", "set_media_list", "get_media_player"):
    assert hasattr(mlp, m), m
for m in ("set_pause", "get_state", "get_time", "get_media"):
    assert hasattr(mp, m), m
ml = i.media_list_new()
assert hasattr(ml, "add_media") and hasattr(ml, "index_of_item")
EOF
[ "$fail" -ne 0 ] && { echo "preflight FAILED"; exit 2; }

echo; echo "----- mixer selftest -----"
"$PY" -X faulthandler "$REPO/scripts/poc/mixer_poc.py" \
  --selftest </dev/null || { echo "mixer selftest FAILED"; exit 1; }
echo; echo "----- transition sequencer selftest -----"
"$PY" -X faulthandler "$REPO/scripts/poc/av_trans_poc.py" \
  --transselftest </dev/null || { echo "transselftest FAILED"; exit 1; }

echo; echo "----- transition run -----"
_t0=$SECONDS
timeout -s TERM -k 10 "$MAX_S" \
  "$PY" -X faulthandler "$REPO/scripts/poc/av_trans_poc.py" \
  --video-a "$VIDEO_A" --video-b "$VIDEO_B" \
  --ambience "$AMBIENCE" --sfx "$SFX" --device "$DEV" \
  --cycles "$CYCLES" --master "$MASTER" --max-s "$MAX_S" \
  --va-vol "$VA_VOL" --vb-vol "$VB_VOL" \
  --amb-vol "$AMB_VOL" --sfx-vol "$SFX_VOL" \
  --av-sync-ms "$COMP" --lead-ms "$LEAD" </dev/null
rc=$?
echo "   trans run rc=$rc elapsed=$((SECONDS - _t0))s"
[ "$rc" -eq 124 ] && echo "hit external timeout ($MAX_S s)"
echo "== PoC C complete (rc=$rc) =="
exit "$rc"
