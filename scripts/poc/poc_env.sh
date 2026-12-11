# Shared session environment + tty guard for the PoC battery (and any
# commissioning wrapper that maps a video surface).
#
#   . "$(dirname "$0")/poc_env.sh"     # from scripts/poc/
#
# Two production-commissioning failure classes this fixes:
#
# 1. "invalid XDG_RUNTIME_DIR" / silent video / wrapper timeouts under
#    `sudo -u rick bash ...` — sudo strips the caller's environment, so
#    libVLC's Wayland client had no session socket to find. The same
#    detect_session_env() as display_commission.sh/audio_isolation_test.sh
#    scans /run/user/*/ for a live wayland-* socket and falls back to X11.
#
# 2. Terminal-state corruption after playback tests (echo off, mangled
#    paste, concatenated commands — `stty sane` restored). Root cause:
#    ffmpeg children inherited the tty's stdin and ffmpeg's interactive
#    command reader leaves the line discipline in raw mode when it dies
#    uncleanly (timeout -k, wrapper abort). Guards: every long-running
#    child gets stdin=DEVNULL/-nostdin (see the scripts), wrappers run
#    the python harnesses with </dev/null, and tty_guard snapshots
#    `stty -g` at entry and restores on EVERY exit path.
#
# Usage:
#   detect_session_env      — populate WAYLAND_DISPLAY/XDG_RUNTIME_DIR/DISPLAY
#   tty_guard_start         — snapshot tty state (no-op when not a tty)
#   tty_guard_install       — arm the EXIT trap that restores it

detect_session_env() {
  [ -n "${WAYLAND_DISPLAY:-}" ] && [ -n "${XDG_RUNTIME_DIR:-}" ] && \
    return 0
  local d s
  for d in /run/user/*/; do
    for s in "$d"wayland-*; do
      if [ -S "$s" ]; then
        export XDG_RUNTIME_DIR="${d%/}"
        export WAYLAND_DISPLAY="$(basename "$s")"
        export DISPLAY="${DISPLAY:-:0}"
        return 0
      fi
    done
  done
  for s in /tmp/.X11-unix/X*; do
    [ -S "$s" ] && { export DISPLAY=":${s##*X}"; return 0; }
  done
  return 1
}

_POC_TTY_SAVED=""

tty_guard_start() {
  _POC_TTY_SAVED=""
  if [ -t 0 ] && command -v stty >/dev/null 2>&1; then
    _POC_TTY_SAVED="$(stty -g 2>/dev/null || true)"
  fi
}

# Restore on every exit path; preserve the real exit code through the trap.
tty_guard_install() {
  trap '_rc=$?; tty_guard_restore; exit $_rc' EXIT
}

tty_guard_restore() {
  if [ -n "$_POC_TTY_SAVED" ]; then
    stty "$_POC_TTY_SAVED" 2>/dev/null || stty sane 2>/dev/null || true
  else
    # No snapshot (non-tty or stty missing) — still leave a sane tty if
    # a rogue child broke one that appeared later.
    [ -t 0 ] && stty sane 2>/dev/null || true
  fi
}

# Verify the tty came back identical — prints a diagnostic if a child
# corrupted settings despite the guards (catch regressions early).
tty_guard_verify() {
  [ -t 0 ] || return 0
  [ -z "$_POC_TTY_SAVED" ] && return 0
  local now
  now="$(stty -g 2>/dev/null || true)"
  if [ -n "$now" ] && [ "$now" != "$_POC_TTY_SAVED" ]; then
    echo "   [WARN] tty settings changed during run — restored" >&2
    tty_guard_restore
    return 1
  fi
  return 0
}
