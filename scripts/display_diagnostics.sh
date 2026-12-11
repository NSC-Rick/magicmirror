#!/usr/bin/env bash
# Magic Mirror — standalone display-geometry diagnostic (Pi 5).
#
# Proves, on the physical hardware, which positioning mechanism actually
# works — independent of Studio and the runtime service. Run it on the Pi:
#
#   bash scripts/display_diagnostics.sh
#
# It runs a sequence of timed fullscreen playback tests. Watch the mirror:
# each test says where content SHOULD appear. Afterwards it writes a log
# to /tmp/mm_display_diag.log — send that back for analysis.
#
# Tests:
#   A baseline  — plain fullscreen playback (should be centered)
#   B filter    — VLC crop/croppadd canvas (content should sit ~200px LOWER)
#   C filter+sw — same, with software decode forced
#   D baked     — ffmpeg pre-rendered canvas (content should sit ~200px LOWER)
#   E verbose   — same as B, logs VLC's filter-chain verdict to the log
#
# If B/C fail but D works -> VLC's video-filter chain is being dropped on
# this hardware: set positioning_mode = bake. If D also fails, the problem
# is the vout/fullscreen path itself, not geometry.

set -u
LOG=/tmp/mm_display_diag.log
CLIP=${1:-/tmp/mm_diag_clip.mp4}
BAKED=/tmp/mm_diag_baked.mp4
DUR=8   # seconds per test

out() { echo "$*" | tee -a "$LOG"; }

out "=== Magic Mirror display diagnostic — $(date) ==="
out ""

out "--- environment ---"
(cvlc --version 2>&1 | head -2) | tee -a "$LOG"
out ""
out "-- session: XDG_SESSION_TYPE=${XDG_SESSION_TYPE:-?} WAYLAND_DISPLAY=${WAYLAND_DISPLAY:-?} DISPLAY=${DISPLAY:-?}"
out "-- display geometry (wlr-randr):"
(wlr-randr 2>/dev/null | head -8) | tee -a "$LOG" || true
out "-- croppadd/crop modules present:"
(cvlc --list 2>/dev/null | grep -iE "croppadd|crop" || echo "  (none found — filter path CANNOT work)") | tee -a "$LOG"
out ""

out "--- runtime evidence (what v0.6.3 actually did) ---"
out "-- journal: offsets/geometry/filter lines (last 300 lines of service log):"
(journalctl -u magicmirror-runtime -n 300 --no-pager 2>/dev/null \
   | grep -iE "offset|geometry|filter|bake|canvas" | tail -25) | tee -a "$LOG" \
  || out "  (journal unavailable)"
out ""
out "-- /api/v1/display/status backend_geometry:"
(curl -s --max-time 5 http://localhost:8080/api/v1/display/status \
   | python3 -c 'import sys,json; d=json.load(sys.stdin); print(json.dumps(d.get("backend_geometry") or d.get("geometry") or d, indent=2))' \
   2>/dev/null) | tee -a "$LOG" || out "  (runtime API not reachable)"
out ""

out "--- building test assets ---"
if [ ! -f "$CLIP" ]; then
  out "generating 720x1280 test clip -> $CLIP"
  ffmpeg -nostdin -y -loglevel error -f lavfi \
         -i "testsrc2=size=720x1280:rate=30" \
         -f lavfi -i "sine=frequency=440:duration=$DUR" -t "$DUR" \
         -c:v libx264 -pix_fmt yuv420p -c:a aac "$CLIP" </dev/null || {
    out "FATAL: ffmpeg cannot build test clip"; exit 1; }
fi
out "clip: $CLIP ($(ffprobe -v quiet -print_format json -show_streams -select_streams v:0 "$CLIP" | python3 -c 'import sys,json;s=json.load(sys.stdin)["streams"][0];print(s["width"],"x",s["height"])' 2>/dev/null || echo '?'))"

# D asset baked NOW: 1080x1920 canvas, content shifted down 200px.
out "baking positioned canvas -> $BAKED"
ffmpeg -nostdin -y -loglevel error -f lavfi \
       -i "color=c=black:s=1080x1920:r=30" \
       -i "$CLIP" \
       -filter_complex "[1:v]scale=1080:1700[fg];[0:v][fg]overlay=0:200:shortest=1[out]" \
       -map "[out]" -map "1:a?" -c:v libx264 -preset ultrafast -crf 20 \
       -pix_fmt yuv420p -c:a aac "$BAKED" </dev/null || {
  out "FATAL: ffmpeg bake failed"; exit 1; }
out ""

run_test() {
  out ">>> TEST $1 — $2"
  out "    expect: $3"
  out "    cmd: $4"
  read -r -p "    press ENTER to run (${DUR}s)..."
  # shellcheck disable=SC2086
  timeout "$DUR" $4 >/dev/null 2>&1 </dev/null
  read -r -p "    did content appear where expected? [y/n] " ans
  out "    RESULT: ${ans:-?}"
  out ""
}

# Filter spec mirroring the runtime: +y down. 200 display px at f=1.5 =>
# ~133 video px; canvas = 720x1280 => crop bottom 133, pad top 133.
FILTER='crop{cropbottom=133}:croppadd{paddtop=133}'

run_test A "baseline (no filter)" \
  "content centered on the portrait display" \
  "cvlc --fullscreen --loop --play-and-exit $CLIP"

run_test B "VLC video-filter canvas" \
  "content shifted ~200px DOWN, black band on top" \
  "cvlc --fullscreen --loop --play-and-exit --video-filter='$FILTER' $CLIP"

run_test C "VLC filter + software decode" \
  "same as B — isolates hardware-decode bypass" \
  "cvlc --fullscreen --loop --play-and-exit --codec=avcodec --avcodec-hw=none --video-filter='$FILTER' $CLIP"

run_test D "ffmpeg baked canvas" \
  "content shifted ~200px DOWN, black band on top" \
  "cvlc --fullscreen --loop --play-and-exit $BAKED"

out ">>> TEST E — verbose filter-chain verdict"
read -r -p "    press ENTER to run (6s capture)..."
timeout 6 cvlc -vv --fullscreen --video-filter="$FILTER" "$CLIP" \
  >/tmp/mm_vv.log 2>&1 </dev/null
grep -iE "filter|crop|padd|vout|decoder" /tmp/mm_vv.log | tail -30 | tee -a "$LOG"
out "    (full verbose log: /tmp/mm_vv.log)"
out ""

out "=== diagnostic complete ==="
out "Log: $LOG   Verbose: /tmp/mm_vv.log"
out "Interpretation: B/C fail + D passes => positioning_mode=bake."
out "D also fails => vout/fullscreen path is the problem, not geometry."
