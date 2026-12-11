#!/usr/bin/env bash
# Magic Mirror Runtime — Raspberry Pi installer
# Tested target: fresh Raspberry Pi OS with Desktop.
#
# Usage:
#   git clone <repo> ~/magicmirror && cd ~/magicmirror
#   bash deployment/raspberry-pi/install.sh
#
# The script does NOT configure WiFi, hostname or autostart without review —
# see docs/raspberry-pi-setup.md for the full commissioning checklist.

set -euo pipefail

REPO_DIR="$(cd "$(dirname "$0")/../.." && pwd)"
# shellcheck source=../../scripts/mm_paths.sh — MM_HOME/MM_MEDIA_DIR
# contract: service-user passwd home, never ambient $HOME under sudo.
. "$REPO_DIR/scripts/mm_paths.sh"

MM_USER="$(mm_user)"
MM_HOME="$(mm_home)"
MM_MEDIA_DIR="$(mm_media_dir)"
echo "=== Magic Mirror Runtime install ==="
echo "Repo:  $REPO_DIR"
echo "Data:  $MM_HOME  (user $MM_USER, media $MM_MEDIA_DIR)"

# Appliance scripts must be executable — the systemd units call them.
chmod +x "$REPO_DIR"/scripts/*.sh \
  "$REPO_DIR"/deployment/raspberry-pi/*.sh 2>/dev/null || true

# -- Backup existing installation state (safe migration) -------------------------
# Idempotent install: commissioned settings live in $MM_HOME/*.json and
# runtime/config.yaml. Snapshot everything we might touch BEFORE making
# changes; nothing is ever overwritten with defaults.
mkdir -p "$MM_MEDIA_DIR" "$MM_HOME/logs"
# Dirs must be writable by the SERVICE user — if the installer ran
# under sudo they'd otherwise be root-owned (defect #006).
if [ "$(id -u)" -eq 0 ] && [ "$MM_USER" != "root" ]; then
  chown -R "$MM_USER:$MM_USER" "$MM_HOME" 2>/dev/null || true
fi
mm_dir_writable "$MM_MEDIA_DIR" || {
  echo "ERROR: $MM_MEDIA_DIR is not writable by $MM_USER." >&2
  echo "  Check mount status/ownership, then re-run." >&2
  exit 1
}
BACKUP_DIR="$MM_HOME/backups/install-$(date +%Y%m%d-%H%M%S)"
backed_up=0
for f in "$REPO_DIR/runtime/config.yaml" \
         "$MM_MEDIA_DIR/.display-os.json" "$MM_MEDIA_DIR/netwatch.json" \
         "$MM_MEDIA_DIR/.appliance.json" \
         "$MM_MEDIA_DIR/.display.json" "$MM_MEDIA_DIR/.audio.json" \
         "$MM_MEDIA_DIR/.interaction.json" \
         "$MM_MEDIA_DIR/.speech.json" \
         "$MM_MEDIA_DIR/.experiences.json" \
         "$MM_MEDIA_DIR/.lifecycle.json" \
         "$MM_MEDIA_DIR/.media-recovery.json"; do
  if [ -f "$f" ]; then
    mkdir -p "$BACKUP_DIR"
    cp -p "$f" "$BACKUP_DIR/$(basename "$(dirname "$f")")-$(basename "$f")"
    backed_up=1
  fi
done
[ "$backed_up" -eq 1 ] && \
  echo "Backed up existing configuration to $BACKUP_DIR"

# -- OS dependencies ---------------------------------------------------------
echo "Installing OS dependencies…"
sudo apt-get update
sudo apt-get install -y python3 python3-venv python3-pip vlc libvlc-dev \
  fonts-dejavu-core unclutter grim imagemagick ffmpeg alsa-utils || \
  sudo apt-get install -y python3 python3-venv python3-pip vlc libvlc-dev \
  fonts-dejavu-core unclutter grim alsa-utils || true
# grim = Wayland screenshot capture; imagemagick/ffmpeg = X11 fallbacks
# ffmpeg/ffprobe + aplay (alsa-utils) = unified-mixer decoder + the
# single-owner ALSA output stream — mandatory production audio deps.

# -- Python environment --------------------------------------------------------
echo "Creating virtual environment…"
python3 -m venv "$REPO_DIR/runtime/venv"
"$REPO_DIR/runtime/venv/bin/pip" install --upgrade pip
"$REPO_DIR/runtime/venv/bin/pip" install -r "$REPO_DIR/runtime/requirements.txt"
# Optional: python-vlc for best playback control (requires libvlc, above)
"$REPO_DIR/runtime/venv/bin/pip" install python-vlc || \
  echo "python-vlc install failed — cvlc subprocess backend will be used"

# -- Configuration ---------------------------------------------------------------
if [ ! -f "$REPO_DIR/runtime/config.yaml" ]; then
  TOKEN="$(head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n')"
  cat > "$REPO_DIR/runtime/config.yaml" <<EOF
device_id: $(hostname -s 2>/dev/null || echo mirror)-01
device_name: Magic Mirror
host: 0.0.0.0
port: 8080
api_token: "$TOKEN"
media_dir: $MM_MEDIA_DIR
orientation: landscape
player: auto
volume: 60
fullscreen: true
display_env:
  DISPLAY: ":0"
  WAYLAND_DISPLAY: "wayland-0"
  XDG_RUNTIME_DIR: "/run/user/1000"
display:
  scaling_mode: fit
  scale_percent: 100
  offset_x: 0
  offset_y: 0
  fullscreen: true
  hide_cursor: true
  background_color: "#000000"
  transition: direct_cut
esp32:
  transport: simulated    # simulated | none  (mqtt when firmware lands)
audio:
  backend: auto           # auto (unified mixer) | simulated (dev only)
  # output_device: "plughw:CARD=Device,DEV=0"   # stable id — commission
    # via scripts/audio_commission.sh; NEVER a bare hw:N (transient)
  device_wait_s: 10       # USB enumeration grace at boot
  av_sync_ms: 250         # lip-sync compensation — video leads audio;
    # 250 ms was physically commissioned on this Pi (PoC B2/C). Per-
    # hardware: recalibrate via POST /audio/av_sync or Audio Lab.
media:
  # transition_lead_ms: 250  # queued-transition early-arm; unset =
    # inherits av_sync_ms (the commissioned value).
interaction:
  provider: auto          # auto | arecord | simulated
  # device: "plughw:CARD=mic,DEV=0"  # stable id — survives USB reorder
lifecycle:
  single_instance: true
network:
  enabled: true
speech:
  enabled: true
  provider: auto          # auto | vosk | simulated
  mode: armed             # disabled | monitor | armed | interaction | suspended
  models_dir: $MM_HOME/models
screenshot_enabled: true
log_file: $MM_HOME/logs/runtime.log
max_upload_mb: 512
state_timeouts:
  IDLE:
    seconds: 300
    to: DEPARTING
EOF
  echo "Wrote runtime/config.yaml"
  echo ">>> DEVICE API TOKEN: $TOKEN"
  echo ">>> Enter this token in Studio > Device Manager for this device."
else
  echo "config.yaml already exists — not overwriting."
fi

# -- Speech recognition (optional, v0.8) ------------------------------------------
read -r -p "Provision Vosk offline speech recognition now? [y/N] " yn
if [ "$yn" = "y" ] || [ "$yn" = "Y" ]; then
  bash "$REPO_DIR/deployment/raspberry-pi/install-vosk.sh" || \
    echo "Vosk provisioning failed — speech will report simulated/unavailable."
else
  echo "Skipping Vosk — run deployment/raspberry-pi/install-vosk.sh later to"
  echo "enable offline voice activation (simulated provider in the meantime)."
fi

# -- systemd autostart + appliance supervision -----------------------------------
# Installs THREE services: the supervised runtime (restart on failure,
# crash-loop cap, journald), the independent black-display guard
# (covers the desktop during any runtime gap) and the network watchdog
# (bounded, escalating Wi-Fi recovery — never reboots). Enable =
# appliance mode; see appliance.sh for development/appliance switching.
read -r -p "Install appliance supervision (autostart + self-recovery + netwatch)? [y/N] " yn
if [ "$yn" = "y" ] || [ "$yn" = "Y" ]; then
  bash "$REPO_DIR/deployment/raspberry-pi/appliance.sh" enable
else
  echo "Skipped — install later with:"
  echo "  bash $REPO_DIR/deployment/raspberry-pi/appliance.sh enable"
fi

# -- Commissioning pointers (physical, one-time) ---------------------------------
# Display rotation, audio output and mic selection are hardware-facts —
# they cannot be guessed here. Run these once on the Pi's desktop:
echo
echo "Post-install commissioning (one-time, on the Pi):"
echo "  Display:   bash $REPO_DIR/scripts/display_commission.sh persist \\"
echo "               --rotation 90        # or 270 — commissioned direction"
echo "  Audio out: aplay -l   # then set in Studio (stable CARD= ids)"
echo "  Mic:       arecord -l # then set in Studio (stable CARD= ids)"
echo "  Verify:    bash $REPO_DIR/scripts/appliance_diag.sh"

echo
echo "=== Done ==="
echo "Test manually:    $REPO_DIR/runtime/venv/bin/python -m runtime.main"
echo "Check health:     curl -H 'Authorization: Bearer <token>' http://localhost:8080/api/v1/health"
echo "Readiness:        curl -H 'Authorization: Bearer <token>' http://localhost:8080/api/v1/system/readiness"
echo "Appliance:        bash $REPO_DIR/deployment/raspberry-pi/appliance.sh {enable|dev|status}"
echo "Audio test:       speaker-test -t sine -f 440 -c 2 -l 1"
echo "Display check:    ensure the desktop session is on :0 (X11) or set display_env for Wayland"
