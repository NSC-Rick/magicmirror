#!/usr/bin/env bash
# Magic Mirror — consolidated diagnostic export (v0.9 §10).
# One command, one text bundle: everything needed to troubleshoot the
# appliance without stringing together manual Linux commands.
#   bash scripts/appliance_diag.sh            → prints + writes file
#   MM_HOME=/path bash scripts/appliance_diag.sh
set -u

REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
# shellcheck source=mm_paths.sh — MM_HOME/MM_MEDIA_DIR contract
. "$REPO_DIR/scripts/mm_paths.sh"

MM_HOME="$(mm_home)"
MM_MEDIA_DIR="$(mm_media_dir)"
OUT="${MM_DIAG_OUT:-$MM_HOME/diag-$(date +%Y%m%d-%H%M%S).txt}"
API_PORT="${MM_API_PORT:-8080}"

sec() { printf '\n===== %s =====\n' "$*"; }
try() { printf -- '--- %s\n' "$*"; "$@" 2>&1 || echo "(unavailable)"; }

# Redact anything credential-shaped before it hits disk or stdout —
# journals/config snippets must never leak tokens or PSKs into a file
# that gets emailed for support.
redact() {
  sed -E \
    -e 's/(api_token["'"'"':= ]+)[^,"'"'"' ]+/\1REDACTED/gi' \
    -e 's/(Authorization:[[:space:]]*Bearer[[:space:]]+)[A-Za-z0-9._~+-]+/\1REDACTED/gi' \
    -e 's/((psk|password|passwd|secret|token)[="'"'"': ]+)[^,"'"'"' ]+/\1REDACTED/gi' \
    -e 's/(802-11-wireless-security\.psk:?[[:space:]]*)\S+/\1REDACTED/gi'
}

{
  sec "appliance"
  date; hostnamectl 2>/dev/null | head -4
  echo "uptime: $(uptime -p 2>/dev/null || uptime)"
  echo "boot id: $(cat /proc/sys/kernel/random/boot_id 2>/dev/null)"
  echo "repo: $REPO_DIR"
  echo "mm_home: $MM_HOME  media_dir: $MM_MEDIA_DIR"
  echo "mm_user: $(mm_user)  invoked_as: ${SUDO_USER:-$USER}"
  # contract audit — every unit's baked-in paths must agree:
  for u in magicmirror-runtime magicmirror-black magicmirror-netwatch; do
    echo "--- $u Environment:"
    systemctl show "$u" -p Environment --value 2>/dev/null | \
      tr ' ' '\n' | grep -E 'MM_|^$' || echo "(unit not installed)"
  done

  sec "systemd units"
  for u in magicmirror-runtime magicmirror-black magicmirror-netwatch; do
    printf '%-26s enabled=%s active=%s\n' "$u" \
      "$(systemctl is-enabled "$u" 2>/dev/null || echo '?')" \
      "$(systemctl is-active "$u" 2>/dev/null || echo '?')"
  done

  sec "lifecycle + heartbeat"
  [ -f "$MM_MEDIA_DIR/.lifecycle.json" ] && \
    cat "$MM_MEDIA_DIR/.lifecycle.json" || echo "no lifecycle journal"
  HB="$MM_MEDIA_DIR/.runtime-heartbeat"
  [ -f "$HB" ] && \
    echo "heartbeat age: $(( $(date +%s) - $(stat -c %Y "$HB") ))s" \
      || echo "heartbeat: MISSING"

  sec "runtime API (local)"
  TOKEN=$(python3 - "$REPO_DIR/runtime/config.yaml" <<'PY' 2>/dev/null
import re, sys
try:
    m = re.search(r"^\s*api_token:\s*[\"']?([^\"'\n]+)",
                  open(sys.argv[1]).read(), re.M)
    print(m.group(1).strip() if m else "")
except OSError:
    print("")
PY
)
  if [ -n "$TOKEN" ]; then
    for ep in system/readiness system/lifecycle network/status \
             status audio/status health/subsystems/audio; do
      try curl -sS -m 5 -H "Authorization: Bearer $TOKEN" \
        "http://127.0.0.1:$API_PORT/api/v1/$ep"
      echo
    done
  else
    echo "no api_token in config.yaml — API sections skipped"
  fi

  sec "black guard"
  [ -f /tmp/mm-black-guard.json ] && \
    cat /tmp/mm-black-guard.json || \
    echo "no guard state file (guard not running?)"

  sec "display"
  [ -f "$MM_MEDIA_DIR/.display-os.json" ] && \
    echo ".display-os.json:" && cat "$MM_MEDIA_DIR/.display-os.json"
  [ -f "$MM_MEDIA_DIR/.display.json" ] && \
    echo ".display.json (media transforms):" && \
    cat "$MM_MEDIA_DIR/.display.json"
  try bash "$REPO_DIR/scripts/display_commission.sh" status

  sec "audio"
  try aplay -l
  try pactl list short sinks
  # who actually holds a PCM device — the smoking gun for 'silent':
  try fuser -v /dev/snd/pcm*
  echo "--- /proc/asound pcm status:"
  for f in /proc/asound/card*/pcm*/sub0/status; do
    [ -e "$f" ] && echo "$f:" && grep -E 'state|owner_pid' "$f" | head -3
  done
  grep -E 'output_device|device_wait' "$REPO_DIR/runtime/config.yaml" \
    2>/dev/null || echo "(no output_device in config.yaml)"
  [ -f "$MM_MEDIA_DIR/.audio.json" ] && cat "$MM_MEDIA_DIR/.audio.json"

  sec "microphone"
  try arecord -l
  [ -f "$MM_MEDIA_DIR/.interaction.json" ] && \
    cat "$MM_MEDIA_DIR/.interaction.json"

  sec "network"
  try nmcli -t -f DEVICE,TYPE,STATE,CONNECTION dev status
  try nmcli dev show
  [ -f "$MM_MEDIA_DIR/netwatch.json" ] && \
    cat "$MM_MEDIA_DIR/netwatch.json"

  sec "experiences"
  [ -f "$MM_MEDIA_DIR/.experiences.json" ] && \
    python3 - "$MM_MEDIA_DIR/.experiences.json" <<'PY' 2>/dev/null
import json, sys
try:
    d = json.loads(open(sys.argv[1]).read())
    for k, v in d.items():
        sc = len((v or {}).get("scenes") or [])
        print(f"  {k}: {sc} scenes")
except Exception as e:
    print(f"  unreadable: {e}")
PY

  sec "health.db recent faults"
  if command -v sqlite3 >/dev/null && \
     [ -f "$MM_MEDIA_DIR/health.db" ]; then
    sqlite3 "$MM_MEDIA_DIR/health.db" \
      "SELECT datetime(at,'unixepoch'),code,severity,message \
       FROM events ORDER BY at DESC LIMIT 25;" 2>/dev/null || \
      echo "(events table query failed)"
  else
    echo "sqlite3 or health.db unavailable"
  fi

  sec "journals (last 120 lines/unit)"
  for u in magicmirror-runtime magicmirror-black magicmirror-netwatch; do
    echo "--- $u"
    journalctl -u "$u" -n 120 --no-pager 2>/dev/null | tail -60
  done
} | redact | tee "$OUT"

echo
echo "diag written to $OUT"
