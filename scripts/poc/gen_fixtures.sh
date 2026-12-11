#!/usr/bin/env bash
# Generate the PoC battery's media fixtures into a PERSISTENT location
# ($MM_HOME/commissioning via the mm_paths.sh data-dir contract).
#
# The accepted physical commissioning ran fixtures from /tmp — tmpfs
# contents do not survive reboot, so post-reboot commissioning cycles
# silently ran with missing media. These files are now reproducible:
# deterministic synthesized assets, regenerated on demand.
#
#   bash scripts/poc/gen_fixtures.sh            # create missing only
#   MM_FORCE=1 bash scripts/poc/gen_fixtures.sh # regenerate all
#
# Produces (48 kHz stereo s16 audio — the mixer's native format):
#   mm-dialogue-test.wav  speech-band tone bed, ~6s (dialogue stand-in)
#   mm-bells-test.wav     bell chimes, ~4s (SFX stand-in)
#   mm-ambience-test.wav  quiet noise bed, ~12s, loopable (ambience)
#   mm-santa-a.mp4        8s 720x1280 portrait clip, color A + tone A
#   mm-santa-b.mp4        8s 720x1280 portrait clip, color B + tone B
#
# Audio-bearing mp4s are REQUIRED for B2/C — they exercise the
# predecoded-embedded-audio path end to end.
set -euo pipefail
cd "$(dirname "$0")/../.." && REPO="$PWD"
# shellcheck source=../mm_paths.sh
. "$REPO/scripts/mm_paths.sh"

DIR="${MM_FIXTURE_DIR:-$(mm_home)/commissioning}"
mkdir -p "$DIR"
PY="${MM_POC_PY:-$REPO/.venv-poc/bin/python}"
[ -x "$PY" ] || PY="$REPO/studio/venv/bin/python"
[ -x "$PY" ] || PY="$(command -v python3 || command -v python || true)"
[ -n "$PY" ] || { echo "ERROR: no python found for fixture synthesis" >&2; exit 2; }

command -v ffmpeg >/dev/null 2>&1 || \
  { echo "ERROR: ffmpeg required" >&2; exit 2; }

echo "== fixture generation → $DIR =="

# --- WAVs: deterministic synthesis, stdlib wave only -------------------
mk_wav() {  # $1=path  $2=kind
  local out="$1" kind="$2"
  if [ -f "$out" ] && [ -z "${MM_FORCE:-}" ]; then
    echo "   [keep] $out"; return 0
  fi
  "$PY" - "$out" "$kind" <<'EOF'
import math, struct, sys, wave
path, kind = sys.argv[1], sys.argv[2]
R, CH, SW = 48000, 2, 2
def frames(dur_s, fn):
    n = int(R * dur_s)
    out = bytearray()
    for i in range(n):
        t = i / R
        v = int(max(-1.0, min(1.0, fn(t, i))) * 32767 * 0.6)
        out += struct.pack("<hh", v, v)
    return bytes(out)
if kind == "dialogue":
    # syllable-ish amplitude modulation over a speech-band tone bed
    def f(t, i):
        env = 0.5 + 0.5 * math.sin(2 * math.pi * 3.1 * t)
        return env * (0.6 * math.sin(2 * math.pi * 220 * t)
                      + 0.3 * math.sin(2 * math.pi * 440 * t))
    data = frames(6.0, f)
elif kind == "bells":
    # decaying chime strikes
    strikes = [0.0, 0.8, 1.6, 2.4, 3.2]
    freqs = [880, 990, 1108, 1320, 990]
    def f(t, i):
        v = 0.0
        for s0, fq in zip(strikes, freqs):
            if t >= s0:
                v += math.exp(-3.0 * (t - s0)) * math.sin(2 * math.pi * fq * t)
        return v
    data = frames(4.0, f)
elif kind == "ambience":
    # smooth low-level bed (deterministic pseudo-noise, no random seed)
    def f(t, i):
        return (0.18 * math.sin(2 * math.pi * 96 * t)
                + 0.10 * math.sin(2 * math.pi * 53 * t)
                + 0.06 * math.sin(2 * math.pi * 287 * t))
    data = frames(12.0, f)
else:
    raise SystemExit(f"unknown kind {kind}")
w = wave.open(path, "wb")
w.setnchannels(CH); w.setsampwidth(SW); w.setframerate(R)
w.writeframes(data); w.close()
print(f"   [gen ] {path} ({kind})")
EOF
}

mk_wav "$DIR/mm-dialogue-test.wav" dialogue
mk_wav "$DIR/mm-bells-test.wav" bells
mk_wav "$DIR/mm-ambience-test.wav" ambience

# --- MP4 clips: testsrc2 video + sine audio track ------------------------
mk_mp4() {  # $1=path  $2=color  $3=tone-freq
  local out="$1" color="$2" fq="$3"
  if [ -f "$out" ] && [ -z "${MM_FORCE:-}" ]; then
    echo "   [keep] $out"; return 0
  fi
  # -nostdin: never inherit the caller's tty (ffmpeg's interactive
  # command reader is the tty-corruption vector).
  ffmpeg -nostdin -hide_banner -loglevel error -y \
    -f lavfi -i "testsrc2=size=720x1280:rate=25:duration=8,format=yuv420p,drawbox=c=${color}:w=720:h=120:t=fill" \
    -f lavfi -i "sine=frequency=${fq}:duration=8,aresample=48000,pan=stereo|c0=c0|c1=c0" \
    -c:v libx264 -preset veryfast -crf 28 \
    -c:a aac -b:a 96k -shortest "$out" \
    && echo "   [gen ] $out"
}

mk_mp4 "$DIR/mm-santa-a.mp4" "0x402040" 330
mk_mp4 "$DIR/mm-santa-b.mp4" "0x203040" 392

echo "== fixtures ready =="
ls -la "$DIR"
