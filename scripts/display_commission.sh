#!/usr/bin/env bash
# Magic Mirror — compositor display commissioning (v0.9).
#
# Authoritative record: $MM_MEDIA_DIR/.display-os.json
#   {output, transform, rotation_degrees, native_width, native_height}
# Runtime media transforms (.display.json: scaling_mode, scale_percent,
# offsets) are a SEPARATE layer — this script never touches them.
#
#   apply    — set the compositor transform now (wlr-randr / xrandr)
#   verify   — probe actual vs commissioned; exit 0 on match
#   persist  — probe current state, write .display-os.json AND register
#              a managed wlr-randr line in the compositor autostart so
#              reboots restore it before Runtime launches
#   status   — show commissioned vs actual
#
#   persist --rotation 90|270|0  — commission a specific rotation
#
# Wayland env: WAYLAND_DISPLAY / XDG_RUNTIME_DIR come from the caller
# (systemd unit already carries them; interactive use inherits them).
set -u
[ -n "${BASH_VERSION:-}" ] || exec bash "$0" "$@"

_DC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
# shellcheck source=mm_paths.sh — MM_HOME/MM_MEDIA_DIR contract
. "$_DC_DIR/mm_paths.sh"

MM_HOME="$(mm_home)"
MM_MEDIA_DIR="$(mm_media_dir)"
OS_FILE="$MM_MEDIA_DIR/.display-os.json"
MARK="# magicmirror-display"

log() { echo "mm-display: $*"; }

# --- Wayland session discovery ----------------------------------------
# The systemd unit already exports WAYLAND_DISPLAY + XDG_RUNTIME_DIR;
# SSH sessions don't. Auto-detect the graphical session's socket so
# commissioning works from SSH without hand-set env (defect #002).
detect_session_env() {
  [ -n "${WAYLAND_DISPLAY:-}" ] && [ -n "${XDG_RUNTIME_DIR:-}" ] && \
    return 0
  local d s
  for d in /run/user/*/; do
    for s in "$d"wayland-*; do
      if [ -S "$s" ]; then
        export XDG_RUNTIME_DIR="${d%/}"
        export WAYLAND_DISPLAY="$(basename "$s")"
        return 0
      fi
    done
  done
  # X11 fallback
  for s in /tmp/.X11-unix/X*; do
    if [ -S "$s" ]; then
      export DISPLAY=":${s##*X}"
      return 0
    fi
  done
  return 1
}
detect_session_env || true

wlr() { command -v wlr-randr >/dev/null 2>&1 && echo wlr-randr; }
xr()  { command -v xrandr    >/dev/null 2>&1 && echo xrandr; }

first_wlr_output() {
  wlr-randr 2>/dev/null | awk '
    /^[A-Za-z]/ {name=$1}
    /Enabled: yes/ {print name; exit}'
}

first_xr_output() {
  xrandr --query 2>/dev/null | awk '/ connected/{print $1; exit}'
}

probe_json() {
  python3 - <<'PY' 2>/dev/null
import json, os, re, shutil, subprocess
env = dict(os.environ)
out = {}
if shutil.which("wlr-randr"):
    try:
        txt = subprocess.run(["wlr-randr"], env=env, capture_output=True,
                             text=True, timeout=5).stdout
        name = None
        for line in txt.splitlines():
            s = line.strip()
            if re.match(r"^[A-Za-z][\w.-]*$", s) and not s.startswith(
                    ("Enabled", "Modes", "Position", "Transform",
                     "Scale", "Adaptive", "px")):
                name = s
            elif name and s.startswith("Transform:"):
                out["transform"] = s.split(":", 1)[1].strip()
            elif name and s.startswith("Scale:"):
                out["scale"] = s.split(":", 1)[1].strip()
            elif name and "px," in s and "Hz" in s:
                m = re.search(r"(\d+)x(\d+)\s*px,\s*([\d.]+)\s*Hz\s*(.*)",
                              s)
                if m and ("preferred" in m.group(4)
                          or "current" in m.group(4)):
                    out.setdefault("native_width", int(m.group(1)))
                    out.setdefault("native_height", int(m.group(2)))
        if name:
            out["output"] = name
    except Exception:
        pass
if not out and shutil.which("xrandr"):
    try:
        txt = subprocess.run(["xrandr", "--query"], env=env,
                             capture_output=True, text=True,
                             timeout=5).stdout
        m = re.search(r"^(\S+)\s+connected\s+(?:primary\s+)?"
                      r"(\d+)x(\d+)\+\d+\+\d+"
                      r"(?:\s+(left|right|inverted|normal))?",
                      txt, re.M)
        if m:
            rot = m.group(4) or "normal"
            out.update(output=m.group(1), transform=rot)
        m2 = re.search(r"^\s+(\d+)x(\d+)\s+[\d.]+\*", txt, re.M)
        if m2:
            out.update(native_width=int(m2.group(1)),
                       native_height=int(m2.group(2)))
    except Exception:
        pass
DEG = {"normal": 0, "0": 0, "90": 90, "180": 180, "270": 270,
       "left": 90, "inverted": 180, "right": 270}
if "transform" in out:
    out["rotation_degrees"] = DEG.get(str(out["transform"]).lower())
print(json.dumps(out))
PY
}

read_os() {
  python3 - "$OS_FILE" <<'PY' 2>/dev/null
import json, sys
try:
    print(open(sys.argv[1]).read())
except OSError:
    print("{}")
PY
}

field() {  # field <key> <json-on-stdin>
  python3 -c 'import json,sys; d=json.load(sys.stdin); \
print(d.get(sys.argv[1]) or "")' "$1" 2>/dev/null
}

cmd_apply() {
  local commissioned rot out tool
  commissioned="$(read_os)"
  rot="$(echo "$commissioned" | field rotation_degrees)"
  [ -z "$rot" ] && rot="$(echo "$commissioned" | field transform)"
  if [ -z "$rot" ]; then
    log "no commissioned rotation in $OS_FILE — nothing to apply"
    return 0
  fi
  out="$(echo "$commissioned" | field output)"
  if [ -n "$(wlr)" ]; then
    [ -z "$out" ] && out="$(first_wlr_output)"
    [ -z "$out" ] && { log "no enabled output"; return 1; }
    wlr-randr --output "$out" --transform "$rot" && \
      log "applied wlr-randr $out → transform $rot"
  elif [ -n "$(xr)" ]; then
    [ -z "$out" ] && out="$(first_xr_output)"
    local xrot
    case "$rot" in
      90|left) xrot=left;; 270|right) xrot=right;;
      180|inverted) xrot=inverted;; *) xrot=normal;;
    esac
    xrandr --output "$out" --rotate "$xrot" && \
      log "applied xrandr $out → $xrot"
  else
    log "no wlr-randr/xrandr — cannot apply"; return 1
  fi
}

cmd_verify() {
  local commissioned crot arot
  commissioned="$(read_os)"
  crot="$(echo "$commissioned" | field rotation_degrees)"
  arot="$(probe_json | field rotation_degrees)"
  if [ -z "$crot" ]; then
    log "uncommissioned (no rotation in $OS_FILE)"; return 0
  fi
  if [ "$arot" = "$crot" ]; then
    log "verified: rotation $arot matches commissioned"; return 0
  fi
  log "MISMATCH: commissioned $crot, actual ${arot:-unknown}"
  return 1
}

cmd_persist() {
  local rotation="" actual
  while [ $# -gt 0 ]; do
    case "$1" in
      --rotation) rotation="$2"; shift 2;;
      *) shift;;
    esac
  done
  actual="$(probe_json)"
  if [ -z "$rotation" ]; then
    rotation="$(echo "$actual" | field rotation_degrees)"
  fi
  [ -z "$rotation" ] && { log "cannot detect rotation — nothing persisted"; return 1; }
  local out nw nh sc
  out="$(echo "$actual" | field output)"
  nw="$(echo "$actual" | field native_width)"
  nh="$(echo "$actual" | field native_height)"
  sc="$(echo "$actual" | field scale)"
  mkdir -p "$MM_MEDIA_DIR"
  python3 - "$OS_FILE" "$rotation" "$out" "$nw" "$nh" "$sc" <<'PY'
import json, sys, time
path, rot, out, nw, nh, sc = sys.argv[1:]
d = {"rotation_degrees": int(rot), "transform": str(rot),
     "output": out or None,
     "native_width": int(nw) if nw else None,
     "native_height": int(nh) if nh else None,
     "scale": float(sc) if sc else None,
     "updated_at": time.time(), "updated_by": "display_commission.sh"}
open(path, "w").write(json.dumps(d, indent=2))
PY
  log "commissioned: rotation=$rotation output=${out:-?} " \
      "native=${nw:-?}x${nh:-?} scale=${sc:-1.0} → $OS_FILE"
  # Register compositor autostart so an OS reboot restores it.
  local autostart="$HOME/.config/labwc/autostart"
  mkdir -p "$(dirname "$autostart")"
  if ! grep -qF "$MARK" "$autostart" 2>/dev/null; then
    echo "wlr-randr --output ${out:-HDMI-A-1} --transform $rotation &  $MARK" \
      >> "$autostart"
    log "labwc autostart: $MARK"
  else
    sed -i "s|^wlr-randr .*$MARK|wlr-randr --output ${out:-HDMI-A-1} --transform $rotation \&  $MARK|" \
      "$autostart"
    log "labwc autostart updated: $MARK"
  fi
}

cmd_status() {
  log "commissioned: $(read_os)"
  log "actual:       $(probe_json)"
}

case "${1:-status}" in
  apply) cmd_apply ;;
  verify) cmd_verify ;;
  persist) shift; cmd_persist "$@" ;;
  status) cmd_status ;;
  *) echo "usage: $0 {apply|verify|persist [--rotation N]|status}" >&2; exit 2;;
esac
