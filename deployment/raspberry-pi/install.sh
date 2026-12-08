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
MM_HOME="${MM_HOME:-$HOME/magicmirror-data}"
echo "=== Magic Mirror Runtime install ==="
echo "Repo:  $REPO_DIR"
echo "Data:  $MM_HOME"

# -- OS dependencies ---------------------------------------------------------
echo "Installing OS dependencies…"
sudo apt-get update
sudo apt-get install -y python3 python3-venv python3-pip vlc libvlc-dev \
  fonts-dejavu-core unclutter grim imagemagick ffmpeg || \
  sudo apt-get install -y python3 python3-venv python3-pip vlc libvlc-dev \
  fonts-dejavu-core unclutter grim || true
# grim = Wayland screenshot capture; imagemagick/ffmpeg = X11 fallbacks

# -- Python environment --------------------------------------------------------
echo "Creating virtual environment…"
python3 -m venv "$REPO_DIR/runtime/venv"
"$REPO_DIR/runtime/venv/bin/pip" install --upgrade pip
"$REPO_DIR/runtime/venv/bin/pip" install -r "$REPO_DIR/runtime/requirements.txt"
# Optional: python-vlc for best playback control (requires libvlc, above)
"$REPO_DIR/runtime/venv/bin/pip" install python-vlc || \
  echo "python-vlc install failed — cvlc subprocess backend will be used"

# -- Configuration ---------------------------------------------------------------
mkdir -p "$MM_HOME/media" "$MM_HOME/logs"
if [ ! -f "$REPO_DIR/runtime/config.yaml" ]; then
  TOKEN="$(head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n')"
  cat > "$REPO_DIR/runtime/config.yaml" <<EOF
device_id: $(hostname -s 2>/dev/null || echo mirror)-01
device_name: Magic Mirror
host: 0.0.0.0
port: 8080
api_token: "$TOKEN"
media_dir: $MM_HOME/media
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

# -- systemd autostart -----------------------------------------------------------
read -r -p "Install systemd service for autostart? [y/N] " yn
if [ "$yn" = "y" ] || [ "$yn" = "Y" ]; then
  SERVICE=/etc/systemd/system/magicmirror-runtime.service
  sed "s|__REPO__|$REPO_DIR|g; s|__USER__|$USER|g" \
    "$REPO_DIR/deployment/raspberry-pi/magicmirror-runtime.service" | \
    sudo tee "$SERVICE" > /dev/null
  sudo systemctl daemon-reload
  sudo systemctl enable --now magicmirror-runtime
  echo "Service installed and started (magicmirror-runtime)."
fi

echo
echo "=== Done ==="
echo "Test manually:    $REPO_DIR/runtime/venv/bin/python -m runtime.main"
echo "Check health:     curl -H 'Authorization: Bearer <token>' http://localhost:8080/api/v1/health"
echo "Audio test:       speaker-test -t sine -f 440 -c 2 -l 1"
echo "Display check:    ensure the desktop session is on :0 (X11) or set display_env for Wayland"
