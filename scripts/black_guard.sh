#!/usr/bin/env bash
# Magic Mirror — independent black-display guard (v0.9 appliance mode).
#
# Keeps a fallback fullscreen black surface over the desktop whenever
# the Runtime is NOT alive (dead process, failed unit, stale heartbeat).
# The Runtime's own black underlay only exists while the Runtime runs —
# this guard covers the gap the underlay can't.
#
# Liveness = systemd unit active AND (heartbeat file fresh OR unit just
# started within the startup grace window). The heartbeat
# (media/.runtime-heartbeat, touched every ~5 s by the Runtime) proves
# the process is actually running, not merely marked active.
#
# Windowing: while the Runtime is down, ONE cvlc fullscreen window holds
# black — nothing else competes for the display. The guard hides before
# the Runtime maps its own surfaces (heartbeat freshness runs behind
# media init) and requires two consecutive failures before showing, so
# routine restarts can't flicker the desktop.
#
# Admin escape:   sudo systemctl stop magicmirror-black
# Suspend once:   touch /tmp/mm-black-suspend   (delete to resume)

set -u

UNIT="${MM_BLACK_UNIT:-magicmirror-runtime}"
MM_HOME="${MM_HOME:-$HOME/magicmirror-data}"
HEARTBEAT="${MM_HOME}/media/.runtime-heartbeat"
IMAGE="${MM_BLACK_IMAGE:-${MM_HOME}/media/.black.png}"
STALE_S="${MM_BLACK_STALE_S:-45}"
POLL_S="${MM_BLACK_POLL_S:-2}"
START_GRACE_S=12        # unit active < this long = still starting up
SUSPEND_FILE=/tmp/mm-black-suspend

VLC_PID=""
miss=0

log() { echo "[black-guard] $*"; }

ensure_image() {
  [ -f "$IMAGE" ] && return 0
  mkdir -p "$(dirname "$IMAGE")"
  if command -v convert >/dev/null 2>&1; then
    convert -size 1920x1080 xc:black "$IMAGE" 2>/dev/null && return 0
  fi
  if command -v ffmpeg >/dev/null 2>&1; then
    ffmpeg -y -loglevel error -f lavfi -i color=c=black:s=1920x1080 \
      -frames:v 1 "$IMAGE" && return 0
  fi
  log "WARNING: cannot create black image at $IMAGE"
  return 1
}

show_black() {
  [ -n "$VLC_PID" ] && kill -0 "$VLC_PID" 2>/dev/null && return 0
  ensure_image || return 1
  command -v cvlc >/dev/null 2>&1 || { log "no cvlc — cannot guard"; return 1; }
  # image demux + loop: one persistent fullscreen black surface
  cvlc -q -I dummy --fullscreen --loop --no-video-title-show \
       --image-duration=-1 "$IMAGE" >/dev/null 2>&1 &
  VLC_PID=$!
  log "black surface UP (pid $VLC_PID) — runtime down"
}

hide_black() {
  if [ -n "$VLC_PID" ]; then
    kill "$VLC_PID" 2>/dev/null
    wait "$VLC_PID" 2>/dev/null
    VLC_PID=""
    log "black surface DOWN — runtime healthy"
  fi
}

unit_state() {
  systemctl show "$UNIT" -p ActiveState --value 2>/dev/null || echo "unknown"
}

unit_active_age() {
  # Seconds since the unit entered 'active' (monotonic clock).
  local mono now
  mono=$(systemctl show "$UNIT" -p ActiveEnterTimestampMonotonic \
         --value 2>/dev/null || echo 0)
  now=$(awk '{print int($1 * 1000000)}' /proc/uptime 2>/dev/null || echo 0)
  echo $(( (now - mono) / 1000000 ))
}

heartbeat_fresh() {
  [ -f "$HEARTBEAT" ] || return 1
  local mtime now
  mtime=$(stat -c %Y "$HEARTBEAT" 2>/dev/null || echo 0)
  now=$(date +%s)
  [ $((now - mtime)) -lt "$STALE_S" ]
}

runtime_alive() {
  [ "$(unit_state)" = "active" ] || return 1
  if heartbeat_fresh; then return 0; fi
  # heartbeat not written yet — allow the startup grace window
  local age
  age=$(unit_active_age)
  [ "$age" -ge 0 ] && [ "$age" -lt "$START_GRACE_S" ]
}

cleanup() { hide_black; exit 0; }
trap cleanup TERM INT

log "starting — watching $UNIT (stale>${STALE_S}s, poll ${POLL_S}s)"
while true; do
  if [ -f "$SUSPEND_FILE" ]; then
    hide_black
    miss=0
  elif runtime_alive; then
    if [ $miss -gt 0 ] || [ -n "$VLC_PID" ]; then
      hide_black
    fi
    miss=0
  else
    miss=$((miss + 1))
    if [ $miss -ge 2 ] && [ -z "$VLC_PID" ]; then
      show_black || true
    fi
  fi
  sleep "$POLL_S"
done
