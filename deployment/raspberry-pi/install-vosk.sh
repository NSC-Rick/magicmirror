#!/usr/bin/env bash
# Magic Mirror — Vosk speech recognition provisioning (v0.8)
#
# Installs the `vosk` Python package into the runtime venv and provisions
# a small offline English model. Runs AFTER install.sh has created the
# runtime/venv. Voice activation works fully offline afterwards — this
# script is the ONLY step that needs internet (model download).
#
# Usage:
#   bash deployment/raspberry-pi/install-vosk.sh                # package + model
#   bash deployment/raspberry-pi/install-vosk.sh --no-model     # package only
#   MM_VOSK_MODEL=vosk-model-en-us-0.22 bash .../install-vosk.sh # larger model
#
# The runtime runs fine without this — speech simply reports
# "provider: simulated / vosk not installed" in diagnostics.

set -euo pipefail

REPO_DIR="$(cd "$(dirname "$0")/../.." && pwd)"
# shellcheck source=../../scripts/mm_paths.sh — data-dir contract
. "$REPO_DIR/scripts/mm_paths.sh"
MM_HOME="$(mm_home)"
MODELS_DIR="$MM_HOME/models"
VENV="$REPO_DIR/runtime/venv"
PIP="$VENV/bin/pip"
PYTHON="$VENV/bin/python"
MODEL_NAME="${MM_VOSK_MODEL:-vosk-model-small-en-us-0.15}"
MODEL_URL="https://alphacephei.com/vosk/models/${MODEL_NAME}.zip"
FETCH_MODEL=1
[ "${1:-}" = "--no-model" ] && FETCH_MODEL=0

echo "=== Magic Mirror — Vosk speech provisioning ==="
echo "Repo:   $REPO_DIR"
echo "Models: $MODELS_DIR"
echo "Model:  $MODEL_NAME  ($FETCH_MODEL → download|skip)"

# -- dependency ---------------------------------------------------------------
if [ ! -x "$PIP" ]; then
  echo "ERROR: runtime venv not found at $VENV — run install.sh first."
  exit 1
fi

if "$PYTHON" -c "import vosk" 2>/dev/null; then
  echo "vosk already installed: $("$PYTHON" -c 'import vosk; print(getattr(vosk, "__file__", "ok"))')"
else
  echo "Installing vosk package…"
  "$PIP" install "vosk>=0.3.45,<1.0"
fi

# -- model ---------------------------------------------------------------------
if [ "$FETCH_MODEL" = "1" ]; then
  mkdir -p "$MODELS_DIR"
  DEST="$MODELS_DIR/$MODEL_NAME"
  if [ -d "$DEST" ]; then
    echo "Model already present at $DEST — skipping download."
  else
    echo "Downloading $MODEL_URL"
    TMPZIP="$(mktemp --suffix=.zip)"
    curl -fL --retry 3 -o "$TMPZIP" "$MODEL_URL"
    echo "Extracting…"
    unzip -q -o "$TMPZIP" -d "$MODELS_DIR"
    rm -f "$TMPZIP"
  fi

  # Verify: a valid model dir must contain kaldi graph/model markers.
  if [ -f "$DEST/conf/model.conf" ] || [ -f "$DEST/am/final.mdl" ] || \
     [ -d "$DEST/graph" ]; then
    echo "Model verified: $DEST"
  else
    echo "WARNING: $DEST does not look like a Vosk model directory."
    echo "         Expected conf/model.conf or am/final.mdl or graph/."
  fi

  # Point the runtime at the models dir if config.yaml exists.
  CFG="$REPO_DIR/runtime/config.yaml"
  if [ -f "$CFG" ] && ! grep -q "models_dir" "$CFG"; then
    cat >> "$CFG" <<EOF

# Speech recognition (v0.8) — added by install-vosk.sh
speech:
  enabled: true
  provider: auto
  mode: armed
  models_dir: $MODELS_DIR
EOF
    echo "Added speech.models_dir to runtime/config.yaml"
  elif [ ! -f "$CFG" ]; then
    echo "NOTE: no config.yaml yet — install.sh's generated config"
    echo "      already carries a speech block for $MODELS_DIR."
  fi
fi

# -- smoke test ------------------------------------------------------------------
echo "Import smoke test…"
"$PYTHON" -c "
import vosk, json
m = vosk.Model('$MODELS_DIR/$MODEL_NAME') if $FETCH_MODEL else None
print('vosk import OK; model load:', 'OK' if m else 'skipped')
SetLogLevel = None  # quiet; suppress chattiness via SetLogLevel(-1) in prod
"

echo
echo "=== Done ==="
echo "Restart the runtime to pick up the provider:"
echo "  sudo systemctl restart magicmirror-runtime"
echo "Verify:"
echo "  $PYTHON -m scripts.speech_diag --devices   # list capture devices"
echo "  $PYTHON -m scripts.speech_diag --seconds 15"
echo "  curl -H 'Authorization: Bearer <token>' \\"
echo "    http://localhost:8080/api/v1/speech/status"
