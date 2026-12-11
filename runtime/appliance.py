"""Appliance mode state — the persistent operational-mode flag.

Two modes:

- ``development`` — manual commissioning: run the Runtime by hand, debug
  interactively, keep the desktop accessible. systemd autostart disabled.
- ``appliance``   — the mirror owns itself: Runtime autostarts under the
  systemd supervisor, the independent black-display guard covers gaps,
  recovery is automatic. No keyboard/mouse/SSH needed.

The mode file ``<media_dir>/.appliance.json`` is authoritative *state*
(diagnostics read it); the systemd unit enablement is authoritative
*behavior*. `appliance.sh` writes both together — switching is
documented and reversible. The Runtime reads the file for status
reporting only; it never changes its own supervision — "do not assume
Studio can remotely recover an offline or terminated Runtime".
"""

import json
import time
from pathlib import Path

MODES = ("development", "appliance")
_FILE = ".appliance.json"


def mode_file(media_dir):
    return Path(media_dir) / _FILE


def read_mode(media_dir, default="development"):
    """Current appliance mode — 'development' when the file is absent
    or unreadable (fresh installs are development until the appliance
    script is run deliberately)."""
    try:
        d = json.loads(mode_file(media_dir).read_text())
        m = d.get("mode")
        return m if m in MODES else default
    except (OSError, ValueError):
        return default


def write_mode(media_dir, mode, by="operator", note=""):
    """Persist the mode — called by appliance.sh / commissioning
    tooling, not by the Runtime itself."""
    if mode not in MODES:
        raise ValueError(f"mode must be one of {MODES}")
    state = {"mode": mode, "updated_at": time.time(),
             "updated_by": by, "note": note}
    f = mode_file(media_dir)
    try:
        f.write_text(json.dumps(state, indent=2))
    except OSError:
        pass
    return state


_GUARD_STATE = Path("/tmp/mm-black-guard.json")


def black_guard_state():
    """Live black-guard state (rc.3) — written by black_guard.sh to
    tmpfs so it stays readable even when the data dir is broken.
    Freshness matters more than persistence: >60s old = stale."""
    try:
        d = json.loads(_GUARD_STATE.read_text())
    except (OSError, ValueError):
        return None
    d["stale"] = (time.time() - (d.get("updated_at") or 0)) > 60
    return d


def status(media_dir):
    """Full appliance-state dict for diagnostics."""
    f = mode_file(media_dir)
    try:
        state = json.loads(f.read_text())
    except (OSError, ValueError):
        state = {}
    return {"mode": state.get("mode", "development"),
            "file": str(f),
            "updated_at": state.get("updated_at"),
            "updated_by": state.get("updated_by"),
            "note": state.get("note"),
            "black_guard": black_guard_state()}
