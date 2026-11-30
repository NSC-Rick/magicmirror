#!/usr/bin/env bash
# Manual launch of the Magic Mirror Runtime (for testing before autostart).
REPO_DIR="$(cd "$(dirname "$0")/../.." && pwd)"
cd "$REPO_DIR"
exec "$REPO_DIR/runtime/venv/bin/python" -m runtime.main
