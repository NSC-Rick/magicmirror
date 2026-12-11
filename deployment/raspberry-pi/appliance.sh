#!/usr/bin/env bash
# Magic Mirror — appliance mode control (v0.9).
#
# Reversible switching between:
#   appliance    — mirror owns itself: Runtime + black guard autostart,
#                  self-recovery, no keyboard/mouse/SSH needed
#   development  — commissioning: manual runtime run, desktop access,
#                  interactive debugging (no autostart, no guard)
#
# Usage (on the Pi):
#   sudo bash deployment/raspberry-pi/appliance.sh enable     # → appliance
#   sudo bash deployment/raspberry-pi/appliance.sh dev        # → development
#   bash deployment/raspberry-pi/appliance.sh status
#   bash deployment/raspberry-pi/appliance.sh restart|logs|journal
#
# Mode state is recorded to $MM_HOME/.appliance.json (read by the
# Runtime's diagnostics — the file documents intent; systemd
# enablement is the behavior).

set -euo pipefail

REPO_DIR="$(cd "$(dirname "$0")/../.." && pwd)"
MM_HOME="${MM_HOME:-$HOME/magicmirror-data}"
MODE_FILE="$MM_HOME/.appliance.json"
SUDO=""
[ "$(id -u)" -ne 0 ] && SUDO="sudo"

RUNTIME_SVC=magicmirror-runtime
BLACK_SVC=magicmirror-black
NETWATCH_SVC=magicmirror-netwatch
RUNTIME_UNIT=/etc/systemd/system/$RUNTIME_SVC.service
BLACK_UNIT=/etc/systemd/system/$BLACK_SVC.service
NETWATCH_UNIT=/etc/systemd/system/$NETWATCH_SVC.service

write_mode() {
  mkdir -p "$MM_HOME"
  python3 - "$MODE_FILE" "$1" <<'PY' 2>/dev/null || true
import json, sys, time
path, mode = sys.argv[1], sys.argv[2]
try:
    d = json.loads(open(path).read())
except Exception:
    d = {}
d.update({"mode": mode, "updated_at": time.time(),
          "updated_by": "appliance.sh"})
open(path, "w").write(json.dumps(d, indent=2))
PY
}

install_units() {
  local restart_sec="${MM_RESTART_SEC:-5}"
  sed "s|__REPO__|$REPO_DIR|g; s|__USER__|${SUDO_USER:-$USER}|g; s|__MM_HOME__|$MM_HOME|g" \
    "$REPO_DIR/deployment/raspberry-pi/$RUNTIME_SVC.service" | \
    $SUDO tee "$RUNTIME_UNIT" > /dev/null
  sed "s|__REPO__|$REPO_DIR|g; s|__USER__|${SUDO_USER:-$USER}|g; s|__MM_HOME__|$MM_HOME|g" \
    "$REPO_DIR/deployment/raspberry-pi/$BLACK_SVC.service" | \
    $SUDO tee "$BLACK_UNIT" > /dev/null
  sed "s|__REPO__|$REPO_DIR|g; s|__MM_HOME__|$MM_HOME|g" \
    "$REPO_DIR/deployment/raspberry-pi/$NETWATCH_SVC.service" | \
    $SUDO tee "$NETWATCH_UNIT" > /dev/null
  $SUDO systemctl daemon-reload
}

cmd_enable() {
  echo "Enabling appliance mode…"
  install_units
  $SUDO systemctl enable --now "$BLACK_SVC"
  $SUDO systemctl enable --now "$NETWATCH_SVC"
  $SUDO systemctl enable --now "$RUNTIME_SVC"
  write_mode appliance
  echo "Appliance mode ON — runtime + guard + network watchdog enabled."
  echo "  Runtime autostarts and self-recovers; the black guard hides"
  echo "  the desktop during any gap; the watchdog bounds Wi-Fi recovery."
}

cmd_dev() {
  echo "Switching to development mode…"
  $SUDO systemctl disable --now "$BLACK_SVC" 2>/dev/null || true
  $SUDO systemctl disable --now "$RUNTIME_SVC" 2>/dev/null || true
  $SUDO systemctl disable --now "$NETWATCH_SVC" 2>/dev/null || true
  rm -f /tmp/mm-black-suspend
  write_mode development
  echo "Development mode — autostart off, guard off, desktop free."
  echo "  Run the runtime manually:  $REPO_DIR/deployment/raspberry-pi/run.sh"
}

cmd_status() {
  echo "=== Appliance status ==="
  if [ -f "$MODE_FILE" ]; then cat "$MODE_FILE"; echo
  else echo "mode: development (no $MODE_FILE)"; fi
  echo
  for u in "$RUNTIME_SVC" "$BLACK_SVC" "$NETWATCH_SVC"; do
    printf "%-26s enabled=%-10s active=%s\n" "$u" \
      "$(systemctl is-enabled "$u" 2>/dev/null || echo '?')" \
      "$(systemctl is-active "$u" 2>/dev/null || echo '?')"
  done
  echo
  HB="$MM_HOME/media/.runtime-heartbeat"
  if [ -f "$HB" ]; then
    age=$(( $(date +%s) - $(stat -c %Y "$HB") ))
    echo "heartbeat: ${age}s ago  ($HB)"
  else
    echo "heartbeat: MISSING ($HB)"
  fi
  if [ -f "$MM_HOME/media/.lifecycle.json" ]; then
    python3 - "$MM_HOME/media/.lifecycle.json" <<'PY' 2>/dev/null || true
import json, sys
d = json.load(open(sys.argv[1]))
print(f"restarts: {d.get('restarts', 0)}")
lt = d.get('last_termination') or {}
print(f"last termination: {lt.get('reason') or 'first boot'}")
for h in (d.get('history') or [])[-3:]:
    print(f"  boot {h.get('started_at_iso')}  pid {h.get('pid')}  "
          f"end: {h.get('end_reason', 'unclean')}")
PY
  fi
  echo
  if command -v nmcli >/dev/null 2>&1; then
    echo "network: $(nmcli -t -f STATE general | tr -d ' ')  " \
         "$(nmcli -t -f DEVICE,STATE dev 2>/dev/null | awk -F: '$2=="connected"{printf "%s ",$1}')"
  fi
}

cmd_restart() {
  $SUDO systemctl restart "$RUNTIME_SVC"
  echo "restart requested — recovery target < 30 s"
}

cmd_logs() {
  journalctl -u "$RUNTIME_SVC" -u "$BLACK_SVC" -u "$NETWATCH_SVC" \
    -n "${2:-80}" --no-pager
}

cmd_diag() {
  bash "$REPO_DIR/scripts/appliance_diag.sh"
}

case "${1:-status}" in
  enable|on|appliance) cmd_enable ;;
  disable|off|dev|development) cmd_dev ;;
  status) cmd_status ;;
  restart) cmd_restart ;;
  logs|journal) cmd_logs "$@" ;;
  diag) cmd_diag ;;
  reset-failed) $SUDO systemctl reset-failed "$RUNTIME_SVC" \
    "$BLACK_SVC" "$NETWATCH_SVC" ;;
  *)
    echo "usage: $0 {enable|dev|status|restart|logs|diag|reset-failed}" >&2
    exit 2 ;;
esac
