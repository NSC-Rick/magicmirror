#!/usr/bin/env bash
# poc_00_env.sh — audio-server inventory for the PoC battery.
# Run AS THE SERVICE USER:  sudo -u rick bash scripts/poc/poc_00_env.sh
# Prints everything needed to choose the architecture under test —
# nothing is modified.

set -u
echo "== identity =="
id -un; echo "uid=$(id -u)  XDG_RUNTIME_DIR=${XDG_RUNTIME_DIR:-<unset>}"

echo "== session/runtime dirs (audio-server sockets live here) =="
ls -l /run/user/*/pipewire-0 /run/user/*/pulse/native \
  /run/user/*/bus 2>/dev/null || echo "  none found"

echo "== audio server processes =="
pgrep -a -f 'pipewire|wireplumber|pulseaudio' || echo "  none running"

echo "== tool availability =="
for t in pactl pw-cli pw-play paplay aplay speaker-test ffplay mpv \
         cvlc python3; do
  printf "  %-14s %s\n" "$t" "$(command -v "$t" 2>/dev/null || echo MISSING)"
done

echo "== ALSA cards + PCM candidates =="
aplay -l 2>/dev/null || true
aplay -L 2>/dev/null | grep -E '^(pulse|pipewire|default|dmix|plughw|sysdefault)' || true

echo "== pipewire-pulse reachability (the key question) =="
if command -v pactl >/dev/null 2>&1; then
  for rt in "${XDG_RUNTIME_DIR:-}" /run/user/1000 /run/user/"$(id -u)"; do
    [ -n "$rt" ] || continue
    out=$(XDG_RUNTIME_DIR="$rt" PULSE_RUNTIME_PATH="$rt/pulse" \
          pactl info 2>&1 | grep -E 'Server Name|Server String' | tr '\n' ' ')
    if [ -n "$out" ]; then
      echo "  SERVER: $out   (XDG_RUNTIME_DIR=$rt)"
    else
      echo "  SERVER: unreachable via $rt"
    fi
  done
else
  echo "  pactl missing — cannot probe server"
fi

echo "== sinks (pulse server view) =="
rt="${XDG_RUNTIME_DIR:-/run/user/1000}"
XDG_RUNTIME_DIR="$rt" PULSE_RUNTIME_PATH="$rt/pulse" \
  pactl list short sinks 2>/dev/null || echo "  (server unreachable)"

echo "== VLC audio output modules =="
REPO="$(cd "$(dirname "$0")/../.." && pwd)"
"$REPO/runtime/venv/bin/python" - <<'PY' 2>/dev/null || \
  echo "  venv python missing"
import vlc
inst = vlc.Instance()
try:
    e = vlc.libvlc_audio_output_list_get(inst)
    while e:
        print("  aout:", e.contents.psz_name.decode())
        e = e.contents.next
except Exception as ex:
    print("  aout list failed:", ex)
PY

echo "== env probe complete =="
