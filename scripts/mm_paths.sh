# Magic Mirror — shared data-directory contract (v0.9.0-rc.3).
#
# THE problem this solves: scripts previously defaulted
# MM_HOME from ambient $HOME. Under `sudo` that is /root — the
# substituted service units then pointed every state file at
# /root/magicmirror-data, which the non-root service user cannot
# write (defect #006: black guard ffmpeg retries + /root mkdir).
#
# Contract (identical for Runtime, black guard, netwatch,
# commissioning and installers):
#
#   MM_USER       service account. Default: SUDO_USER, else USER.
#   MM_HOME       appliance data root. Default: <mm_user's passwd
#                 home>/magicmirror-data — resolved via getent, never
#                 ambient $HOME (sudo-safe). Set explicitly for
#                 relocated roots.
#   MM_MEDIA_DIR  runtime state/media dir. Default: $MM_HOME/media.
#                 Set explicitly for externally mounted storage —
#                 the media dir need NOT live under MM_HOME.
#
# Usage:  . "$(dirname "$0")/mm_paths.sh"   # from scripts/
#         . "$REPO_DIR/scripts/mm_paths.sh" # from deployment/

mm_user() {
  printf '%s' "${MM_USER:-${SUDO_USER:-${USER:-$(id -un)}}}"
}

_mm_home_of() {
  # passwd database first (correct under sudo), ~ expansion fallback
  local home
  home="$(getent passwd "$1" 2>/dev/null | cut -d: -f6)"
  [ -n "$home" ] && { printf '%s' "$home"; return 0; }
  eval "printf '%s' ~$1" 2>/dev/null || printf '%s' "$HOME"
}

mm_home() {
  printf '%s' "${MM_HOME:-$(_mm_home_of "$(mm_user)")/magicmirror-data}"
}

mm_media_dir() {
  printf '%s' "${MM_MEDIA_DIR:-$(mm_home)/media}"
}

# Writable-dir probe — run as the SERVICE user when invoked under sudo.
mm_dir_writable() {
  local dir="$1" u; u="$(mm_user)"
  if [ "$(id -u)" -eq 0 ] && [ "$u" != "root" ]; then
    su -s /bin/sh -c "[ -w \"$dir\" ]" "$u" 2>/dev/null
  else
    [ -w "$dir" ]
  fi
}
