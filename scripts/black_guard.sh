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
# Data-dir contract (defect #006): MM_HOME/MM_MEDIA_DIR come from the
# unit's Environment= (substituted sudo-safe at install). If the media
# dir is unwritable the guard DEGRADES rather than dies — the black
# image falls back to /tmp (always writable by the service user) so the
# desktop stays concealed, and the failure is reported in the state
# file instead of an ffmpeg retry storm. Image creation retries are
# bounded: exponential backoff, capped at 5 min, logged on transitions.
#
# Live state: /tmp/mm-black-guard.json (tmpfs — must be writable even
# when the data dir is broken) → surfaced via SHDE/appliance_diag.
#
# Admin escape:   sudo systemctl stop magicmirror-black
# Suspend once:   touch /tmp/mm-black-suspend   (delete to resume)

set -u

_UNIT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
# shellcheck source=mm_paths.sh
. "$_UNIT_DIR/mm_paths.sh"

UNIT="${MM_BLACK_UNIT:-magicmirror-runtime}"
MM_HOME="$(mm_home)"
MM_MEDIA_DIR="$(mm_media_dir)"
HEARTBEAT="${MM_MEDIA_DIR}/.runtime-heartbeat"
IMAGE="${MM_BLACK_IMAGE:-${MM_MEDIA_DIR}/.black.png}"
IMAGE_FALLBACK="${MM_BLACK_IMAGE_FALLBACK:-/tmp/mm-black.png}"
STALE_S="${MM_BLACK_STALE_S:-45}"
POLL_S="${MM_BLACK_POLL_S:-2}"
START_GRACE_S=12        # unit active < this long = still starting up
SUSPEND_FILE=/tmp/mm-black-suspend
STATE_FILE="${MM_BLACK_STATE:-/tmp/mm-black-guard.json}"
IMG_BACKOFF_MAX=300     # image-retry backoff ceiling (s)

VLC_PID=""
miss=0
img_fails=0
img_next_try=0
img_warned=0
last_state=""
last_write=0
last_alive=0             # set every poll — reported in the state file

log() { echo "[black-guard] $*"; }

write_state() {
  # Cheap live-status export: state, image actually in use, last error.
  # Dedup keeps the journal quiet, but the timestamp IS the freshness
  # signal — refresh at least every 30s even when nothing changed
  # (defect #006 obs: 'starting' + stale timestamp looked operational).
  local state="$1" err="${2:-}" now
  now=$(date +%s 2>/dev/null || echo 0)
  if [ "$state|$err|$last_alive" = "$last_state" ] && \
     [ $((now - last_write)) -lt 30 ]; then
    return 0
  fi
  last_state="$state|$err|$last_alive"
  last_write=$now
  printf '{"state":"%s","unit":"%s","runtime_alive":%s,"image":"%s","mm_media_dir":"%s","guard_pid":%s,"image_failures":%s,"last_error":"%s","updated_at":%s}\n' \
    "$state" "$UNIT" \
    "$([ "$last_alive" = 1 ] && echo true || echo false)" \
    "$(current_image 2>/dev/null || echo "$IMAGE")" \
    "$MM_MEDIA_DIR" "$$" "$img_fails" \
    "${err//\"/}" "$now" > "$STATE_FILE.tmp" 2>/dev/null && \
    mv "$STATE_FILE.tmp" "$STATE_FILE" 2>/dev/null || true
}

current_image() {
  [ -f "$IMAGE" ] && { echo "$IMAGE"; return; }
  [ -f "$IMAGE_FALLBACK" ] && echo "$IMAGE_FALLBACK"
}

ensure_image() {
  # Bounded retry with exponential backoff — a persistent failure is
  # reported once per transition, then re-attempted at most every
  # IMG_BACKOFF_MAX seconds (defect #006: no ffmpeg retry storm).
  [ -f "$IMAGE" ] || [ -f "$IMAGE_FALLBACK" ] && return 0
  local now; now=$(date +%s)
  [ "$now" -lt "$img_next_try" ] && return 1
  if mkdir -p "$MM_MEDIA_DIR" 2>/dev/null && \
     [ -w "$MM_MEDIA_DIR" ] && \
     create_black_png "$IMAGE"; then
    img_fails=0; img_next_try=0; img_warned=0
    return 0
  fi
  # data dir unavailable → /tmp fallback keeps the guard functional
  if create_black_png "$IMAGE_FALLBACK"; then
    img_fails=0; img_next_try=0
    if [ "$img_warned" -eq 0 ]; then
      img_warned=1
      log "WARNING: $MM_MEDIA_DIR unavailable — black image at " \
        "$IMAGE_FALLBACK (degraded; check data dir permissions)"
      write_state "degraded" "media dir unwritable: $MM_MEDIA_DIR"
    fi
    return 0
  fi
  img_fails=$((img_fails + 1))
  local delay=$((POLL_S * (1 << (img_fails > 8 ? 8 : img_fails))))
  [ "$delay" -gt "$IMG_BACKOFF_MAX" ] && delay=$IMG_BACKOFF_MAX
  img_next_try=$((now + delay))
  if [ "$img_warned" -eq 0 ]; then
    img_warned=1
    log "WARNING: cannot create black image ($IMAGE or " \
      "$IMAGE_FALLBACK) — retrying in ${delay}s"
    write_state "degraded" "cannot create black image"
  fi
  return 1
}

create_black_png() {
  local out="$1"
  if command -v convert >/dev/null 2>&1; then
    convert -size 1920x1080 xc:black "$out" 2>/dev/null && return 0
  fi
  if command -v ffmpeg >/dev/null 2>&1; then
    ffmpeg -nostdin -y -loglevel error -f lavfi -i \
      color=c=black:s=1920x1080 \
      -frames:v 1 "$out" 2>/dev/null && return 0
  fi
  # last resort: 1×1 black PNG, no tools needed
  printf '\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00'\
'\x00\x01\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc'\
'\x60\x60\x60\x00\x00\x00\x04\x00\x01\xf6\x178U\x00\x00\x00\x00IEND'\
'\xaeB\x60\x82' > "$out" 2>/dev/null
}

show_black() {
  [ -n "$VLC_PID" ] && kill -0 "$VLC_PID" 2>/dev/null && return 0
  local img
  ensure_image || return 1
  img="$(current_image)"
  command -v cvlc >/dev/null 2>&1 || {
    if [ "$img_warned" -lt 2 ]; then
      img_warned=2
      log "no cvlc — cannot guard"
      write_state "degraded" "cvlc missing"
    fi
    return 1
  }
  # image demux + loop: one persistent fullscreen black surface
  cvlc -q -I dummy --fullscreen --loop --no-video-title-show \
       --image-duration=-1 "$img" >/dev/null 2>&1 &
  VLC_PID=$!
  log "black surface UP (pid $VLC_PID, image $img) — runtime down"
  write_state "guarding"
}

hide_black() {
  if [ -n "$VLC_PID" ]; then
    kill "$VLC_PID" 2>/dev/null
    wait "$VLC_PID" 2>/dev/null
    VLC_PID=""
    log "black surface DOWN — runtime healthy"
    write_state "idle"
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

main() {
  trap cleanup TERM INT
  log "starting — watching $UNIT (stale>${STALE_S}s, poll ${POLL_S}s)"
  write_state "starting"
  while true; do
    if [ -f "$SUSPEND_FILE" ]; then
      last_alive=0
      hide_black
      miss=0
      write_state "suspended"
    elif runtime_alive; then
      last_alive=1
      if [ $miss -gt 0 ] || [ -n "$VLC_PID" ]; then
        hide_black
      fi
      miss=0
      # refresh every poll — 'starting' must not linger when the
      # runtime is healthy (state dedup bounds the writes).
      write_state "idle"
    else
      last_alive=0
      miss=$((miss + 1))
      if [ $miss -ge 2 ] && [ -z "$VLC_PID" ]; then
        show_black || true
      fi
    fi
    sleep "$POLL_S"
  done
}

# Functions are testable via `source` — the daemon loop only runs when
# the script itself is executed.
[ "${BASH_SOURCE[0]:-$0}" = "$0" ] && main "$@"
