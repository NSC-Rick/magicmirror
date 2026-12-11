#!/usr/bin/env bash
# Magic Mirror network watchdog (v0.9) — OS-level, bounded Wi-Fi recovery.
#
# Runs under magicmirror-netwatch.service, independent of the Runtime.
# NetworkManager autoconnect gets the first shot; only a PROLONGED
# outage triggers escalating, bounded actions. Never reboots, never
# loops aggressively, never touches credentials.
#
#   Tier 0  NM autoconnect grace        (offline < GRACE_S — do nothing)
#   Tier 1  nmcli connection/device up  (T1_MAX tries, T1_COOLDOWN apart)
#   Tier 2  radio power-cycle           (wifi radio off/on, then Tier 1)
#   Tier 3  device reset                (disconnect + unmanage/manage
#                                        the WIFI DEVICE only, rare)
#
# Every action is scoped to the wifi device or the wifi radio — a
# healthy Ethernet link and any local experience running on it are
# never interrupted (Runtime doesn't need the network at all).
#
# State is persisted to $MM_HOME/netwatch.json each cycle so Runtime's
# SHDE can surface recovery attempts and the last good connection.
# Only the profile NAME is logged — never credentials.
set -u
[ -n "${BASH_VERSION:-}" ] || exec bash "$0" "$@"

_NW_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
# shellcheck source=mm_paths.sh — MM_HOME/MM_MEDIA_DIR contract
. "$_NW_DIR/mm_paths.sh"

MM_HOME="$(mm_home)"
MM_MEDIA_DIR="$(mm_media_dir)"
STATE_FILE="$MM_MEDIA_DIR/netwatch.json"
LOG_TAG="mm-netwatch"

# Tunables (override via environment or /etc/default/mm-netwatch)
POLL_S="${MM_NETWATCH_POLL_S:-15}"
GRACE_S="${MM_NETWATCH_GRACE_S:-60}"        # NM autoconnect window
T1_MAX="${MM_NETWATCH_T1_MAX:-3}"
T1_COOLDOWN_S="${MM_NETWATCH_T1_COOLDOWN_S:-90}"
T2_MAX="${MM_NETWATCH_T2_MAX:-2}"
T2_COOLDOWN_S="${MM_NETWATCH_T2_COOLDOWN_S:-300}"
T3_COOLDOWN_S="${MM_NETWATCH_T3_COOLDOWN_S:-900}"
T3_GAP_S="${MM_NETWATCH_T3_GAP_S:-1800}"    # min seconds between T3
[ -f /etc/default/mm-netwatch ] && . /etc/default/mm-netwatch

log() { logger -t "$LOG_TAG" -- "$*" 2>/dev/null || echo "$*"; }

now() { date +%s; }

offline_since=0
t1_used=0; t1_next=0
t2_used=0; t2_next=0
t3_next=0
last_state=""
last_ip=""
last_ssid=""
recoveries=0
escalations=0

write_state() {
  local state="$1" detail="$2"
  mkdir -p "$MM_MEDIA_DIR" 2>/dev/null
  python3 - "$STATE_FILE" "$state" "$detail" \
      "$offline_since" "$t1_used" "$t2_used" \
      "$last_ip" "$last_ssid" "$recoveries" "$escalations" \
      "${MM_WDEV:-}" "${MM_PROFILE:-}" <<'PY' 2>/dev/null || true
import json, sys, time
(path, state, detail, off_since, t1, t2, ip, ssid, rec, esc,
 wdev, profile) = sys.argv[1:]
try:
    d = json.loads(open(path).read())
except Exception:
    d = {}
hist = d.get("history") or []
if d.get("state") != state:
    hist.append({"at": time.time(), "from": d.get("state"),
                 "to": state})
    hist = hist[-40:]
d.update({"state": state, "detail": detail,
          "offline_since": float(off_since or 0),
          "t1_attempts": int(t1), "t2_attempts": int(t2),
          "last_ip": ip or None, "last_ssid": ssid or None,
          "recoveries": int(rec), "escalations": int(esc),
          "device": wdev or None, "profile": profile or None,
          "history": hist, "at": time.time()})
if state == "connected":
    d["last_connected_at"] = time.time()
    d["last_ip"] = ip or d.get("last_ip")
open(path, "w").write(json.dumps(d, indent=2))
PY
}

wifi_dev() {
  # first wifi-typed device reported by NM
  nmcli -t -f DEVICE,TYPE dev status 2>/dev/null | \
    awk -F: '$2=="wifi"{print $1; exit}'
}

wifi_state() {
  [ -n "${MM_WDEV:-}" ] || return 1
  nmcli -t -f GENERAL.STATE dev show "$MM_WDEV" 2>/dev/null | \
    cut -d: -f2 | tr -d ' '
}

wifi_ip() {
  [ -n "${MM_WDEV:-}" ] || return 1
  nmcli -t -f IP4.ADDRESS dev show "$MM_WDEV" 2>/dev/null | \
    head -1 | cut -d: -f2
}

wifi_ssid() {
  [ -n "${MM_WDEV:-}" ] || return 1
  nmcli -t -f GENERAL.CONNECTION dev show "$MM_WDEV" 2>/dev/null | \
    cut -d: -f2-
}

pick_profile() {
  # first autoconnect 802-11-wireless profile — credentials untouched
  nmcli -t -f NAME,TYPE,AUTOCONNECT connection show 2>/dev/null | \
    awk -F: '$2=="802-11-wireless" && $3=="yes"{print $1; exit}'
}

action_t1() {
  log "tier1: reconnect attempt ($1/$T1_MAX)"
  if [ -n "${MM_PROFILE:-}" ]; then
    nmcli connection up "$MM_PROFILE" >/dev/null 2>&1 || \
      nmcli device connect "$MM_WDEV" >/dev/null 2>&1
  else
    nmcli device connect "$MM_WDEV" >/dev/null 2>&1
  fi
}

action_t2() {
  log "tier2: radio power-cycle ($1/$T2_MAX)"
  nmcli radio wifi off >/dev/null 2>&1
  sleep 5
  nmcli radio wifi on >/dev/null 2>&1
  sleep 8
}

action_t3() {
  # Wifi-device reset — deliberately NOT `nmcli networking off/on`,
  # which would bounce a healthy Ethernet link for no benefit.
  log "tier3: wifi device reset ($MM_WDEV)"
  nmcli device disconnect "$MM_WDEV" >/dev/null 2>&1
  nmcli device set "$MM_WDEV" managed no >/dev/null 2>&1
  sleep 3
  nmcli device set "$MM_WDEV" managed yes >/dev/null 2>&1
  sleep 8
}

is_connected() {
  local st ip
  st=$(wifi_state)
  case "$st" in 100*|connected) ;; *) return 1;; esac
  ip=$(wifi_ip); [ -n "$ip" ] || return 1
  return 0
}

log "netwatch starting (poll ${POLL_S}s, grace ${GRACE_S}s)"
while true; do
  if ! command -v nmcli >/dev/null 2>&1; then
    write_state "unavailable" "nmcli missing — watchdog dormant"
    sleep "$POLL_S"; continue
  fi
  MM_WDEV="$(wifi_dev)"
  if [ -z "$MM_WDEV" ]; then
    write_state "no-device" "no wifi device enumerated"
    sleep "$POLL_S"; continue
  fi
  MM_PROFILE="$(pick_profile)"

  if is_connected; then
    last_ip="$(wifi_ip)"; last_ssid="$(wifi_ssid)"
    if [ "$last_state" != "connected" ]; then
      [ "$offline_since" -gt 0 ] && \
        recoveries=$((recoveries + 1)) && \
        log "recovered after $(( $(now) - offline_since ))s offline" \
            "(ip $last_ip)"
      offline_since=0
      t1_used=0; t2_used=0
      write_state "connected" "ip=$last_ip ssid=$last_ssid"
      last_state="connected"
    fi
    sleep "$POLL_S"; continue
  fi

  # ---- offline ----
  [ "$offline_since" -eq 0 ] && offline_since=$(now)
  down=$(( $(now) - offline_since ))
  state="$(wifi_state)"
  last_ssid="$(wifi_ssid)"

  if [ "$down" -lt "$GRACE_S" ]; then
    [ "$last_state" != "grace" ] && \
      log "offline (${state:-?}) — NM autoconnect grace ${down}s"
    write_state "grace" "offline ${down}s; NM autoconnect window"
    last_state="grace"
    sleep "$POLL_S"; continue
  fi

  write_state "recovering" "offline ${down}s; tier1=$t1_used tier2=$t2_used"
  last_state="recovering"
  ts=$(now)

  if [ "$t1_used" -lt "$T1_MAX" ] && [ "$ts" -ge "$t1_next" ]; then
    t1_used=$((t1_used + 1)); t1_next=$((ts + T1_COOLDOWN_S))
    escalations=$((escalations + 1))
    action_t1 "$t1_used"
  elif [ "$t1_used" -ge "$T1_MAX" ] && [ "$t2_used" -lt "$T2_MAX" ] && \
       [ "$ts" -ge "$t2_next" ]; then
    t2_used=$((t2_used + 1)); t2_next=$((ts + T2_COOLDOWN_S))
    t1_used=0
    escalations=$((escalations + 1))
    action_t2 "$t2_used"
  elif [ "$t2_used" -ge "$T2_MAX" ] && [ "$ts" -ge "$t3_next" ]; then
    t3_next=$((ts + T3_GAP_S))
    escalations=$((escalations + 1))
    action_t3
    t1_used=0; t2_used=0
  fi
  sleep "$POLL_S"
done
