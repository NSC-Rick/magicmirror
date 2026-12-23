#!/usr/bin/env bash
# Magic Mirror — portable operator connectivity (Christmas readiness).
#
# Explicit portable mode: a persistent WPA2-PSK access point hosted by
# wlan0 via NetworkManager — no external network, no internet, no
# router. The operator console stays at its existing address:
#
#     http://192.168.50.1:8080/remote
#
# Profile 'mm-portable' is created ONCE and preserved; 'enable' flips
# it to autoconnect with the highest priority so portable mode
# survives shutdowns and power cycles until 'disable' restores the
# recorded home profile. Home Wi-Fi credentials are never touched.
#
#   portable_mode.sh status    — current mode, profile, recovery info
#   portable_mode.sh create    — create the profile (asks passphrase)
#   portable_mode.sh enable    — activate + persist portable mode
#   portable_mode.sh disable   — deactivate + return to home profile
#   portable_mode.sh forget    — delete the portable profile
#
# The passphrase is stored only inside the root-owned NM profile —
# never logged, never written to the repo or state files. Provide it
# interactively or via MM_PORTABLE_PSK (8..63 chars).
set -u
[ -n "${BASH_VERSION:-}" ] || exec bash "$0" "$@"

_PM_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
# shellcheck source=mm_paths.sh — MM_HOME/MM_MEDIA_DIR contract
. "$_PM_DIR/mm_paths.sh"

MM_MEDIA_DIR="$(mm_media_dir)"
STATE_FILE="$MM_MEDIA_DIR/portable.json"
PROFILE="mm-portable"
SSID="MagicMirror"
IP="192.168.50.1"
CIDR="192.168.50.1/24"
CHANNEL="6"
LOG_TAG="mm-portable"

log() { logger -t "$LOG_TAG" -- "$*" 2>/dev/null || true; echo "$*"; }
die() { echo "portable-mode: $*" >&2; exit 1; }

need_nmcli() {
  command -v nmcli >/dev/null 2>&1 || \
    die "nmcli not found — NetworkManager is required"
}

wifi_dev() {
  nmcli -t -f DEVICE,TYPE dev status 2>/dev/null | \
    awk -F: '$2=="wifi"{print $1; exit}'
}

active_wifi_profile() {
  local dev; dev="$(wifi_dev)"
  [ -n "$dev" ] || return 1
  nmcli -t -f NAME,DEVICE connection show --active 2>/dev/null | \
    awk -F: -v d="$dev" '$2==d{print $1; exit}'
}

profile_exists() {
  nmcli -t -f NAME connection show 2>/dev/null | \
    grep -qx "$PROFILE"
}

_autoconnect() { # <profile> -> yes|no
  nmcli -g connection.autoconnect connection show "$1" 2>/dev/null
}

write_state() {
  local mode="$1" home="$2"
  mkdir -p "$MM_MEDIA_DIR" 2>/dev/null
  python3 - "$STATE_FILE" "$mode" "$home" <<'PY' 2>/dev/null || true
import json, sys, time
path, mode, home = sys.argv[1:]
d = {}
try:
    d = json.loads(open(path).read())
except Exception:
    pass
d.update({"mode": mode, "home_profile": home or d.get("home_profile"),
          "at": time.time()})
open(path, "w").write(json.dumps(d, indent=2))
PY
}

saved_home() {
  python3 - "$STATE_FILE" <<'PY' 2>/dev/null
import json, sys
try:
    print(json.loads(open(sys.argv[1]).read()).get("home_profile") or "")
except Exception:
    pass
PY
}

# ---------------------------------------------------------------------------

cmd_status() {
  need_nmcli
  local dev active
  dev="$(wifi_dev)"; active="$(active_wifi_profile || true)"
  echo "wifi device:      ${dev:-none}"
  echo "active profile:   ${active:-none}"
  echo "portable profile: $(profile_exists && echo present || echo absent)"
  if profile_exists; then
    echo "  autoconnect:    $(_autoconnect "$PROFILE")"
    echo "  priority:       $(nmcli -g connection.autoconnect-priority \
                         connection show "$PROFILE" 2>/dev/null)"
  fi
  echo "saved home:       $(saved_home || echo 'none recorded')"
  if [ "$active" = "$PROFILE" ]; then
    echo "mode:             PORTABLE"
    echo "console:          http://$IP:8080/remote"
  else
    echo "mode:             home/normal"
  fi
  [ -f "$MM_MEDIA_DIR/netwatch.json" ] && \
    echo "netwatch:         $(python3 -c \
      'import json,sys; d=json.load(open(sys.argv[1])); \
       print(d.get("state"), d.get("detail",""))' \
      "$MM_MEDIA_DIR/netwatch.json" 2>/dev/null)"
}

cmd_create() {
  need_nmcli
  local dev psk
  dev="$(wifi_dev)"
  [ -n "$dev" ] || die "no wifi device enumerated"
  if profile_exists; then
    echo "profile '$PROFILE' already exists — updating parameters"
  else
    sudo nmcli connection add type wifi ifname "$dev" \
      con-name "$PROFILE" autoconnect no ssid "$SSID" || \
      die "profile creation failed"
  fi
  sudo nmcli connection modify "$PROFILE" \
    802-11-wireless.mode ap 802-11-wireless.band bg \
    802-11-wireless.channel "$CHANNEL" \
    wifi-sec.key-mgmt wpa-psk wifi-sec.proto rsn \
    ipv4.method shared ipv4.addresses "$CIDR" \
    ipv6.method disabled || die "profile modify failed"
  psk="${MM_PORTABLE_PSK:-}"
  if [ -z "$psk" ]; then
    read -r -s -p "Wi-Fi passphrase for '$SSID' (8-63 chars): " psk
    echo
  fi
  [ "${#psk}" -ge 8 ] && [ "${#psk}" -le 63 ] || \
    die "passphrase must be 8-63 characters"
  sudo nmcli connection modify "$PROFILE" wifi-sec.psk "$psk" || \
    die "failed to store passphrase"
  log "profile '$PROFILE' ready (ssid $SSID, $CIDR, channel $CHANNEL)"
  echo "next: $0 enable"
}

cmd_enable() {
  need_nmcli
  profile_exists || die "run '$0 create' first"
  local home
  home="$(active_wifi_profile || true)"
  if [ "$home" != "$PROFILE" ] && [ -n "$home" ]; then
    write_state "arming" "$home"
    log "recorded home profile '$home' for restore"
  else
    home="$(saved_home)"
  fi
  # portable wins every boot until disabled — that's the persistence
  # contract; the home profile keeps its own autoconnect untouched
  sudo nmcli connection modify "$PROFILE" \
    connection.autoconnect yes \
    connection.autoconnect-priority 100 || die "autoconnect set failed"
  write_state "enabled" "${home:-}"
  log "activating AP — wireless SSH sessions on this link will drop"
  echo "activating '$PROFILE' — wireless sessions drop in a few seconds"
  if ! sudo nmcli connection up "$PROFILE"; then
    # never leave the radio dead — put the recorded home profile back
    [ -n "$home" ] && [ "$home" != "$PROFILE" ] && \
      sudo nmcli connection up "$home" >/dev/null 2>&1 || true
    die "AP activation failed — home profile restored; radio wedge? \
'nmcli radio wifi off/on' then retry"
  fi
  echo "portable mode active — console: http://$IP:8080/remote"
  echo "netwatch sees the AP as connected and stays dormant."
}

cmd_disable() {
  need_nmcli
  profile_exists || die "profile '$PROFILE' does not exist"
  local home
  home="$(saved_home)"
  sudo nmcli connection modify "$PROFILE" \
    connection.autoconnect no || die "autoconnect clear failed"
  write_state "disabled" "${home:-}"
  if [ -z "$home" ]; then
    log "no recorded home profile — AP off; connect manually"
    sudo nmcli connection down "$PROFILE" >/dev/null 2>&1 || true
    echo "portable mode off — no saved home profile to restore"
    return 0
  fi
  echo "restoring home profile '$home' — sessions may drop"
  if ! sudo nmcli connection up "$home"; then
    # never strand the operator — keep the AP alive on restore failure
    sudo nmcli connection modify "$PROFILE" \
      connection.autoconnect yes \
      connection.autoconnect-priority 100 >/dev/null 2>&1 || true
    sudo nmcli connection up "$PROFILE" >/dev/null 2>&1 || true
    write_state "enabled" "$home"
    die "home restore failed — portable mode KEPT ACTIVE; check home \
credentials/range and retry"
  fi
  echo "home network restored"
}

cmd_forget() {
  need_nmcli
  profile_exists || die "profile '$PROFILE' does not exist"
  [ "$(active_wifi_profile || true)" = "$PROFILE" ] && \
    die "portable mode is ACTIVE — run '$0 disable' first"
  sudo nmcli connection delete "$PROFILE" || die "delete failed"
  write_state "forgotten" "$(saved_home)"
  log "profile '$PROFILE' removed"
}

case "${1:-status}" in
  status)   cmd_status ;;
  create)   cmd_create ;;
  enable|on|portable) cmd_enable ;;
  disable|off|home)   cmd_disable ;;
  forget)   cmd_forget ;;
  *) echo "usage: $0 {status|create|enable|disable|forget}" >&2; exit 2 ;;
esac
