"""Media executor recovery bookkeeping (v0.9.0-rc.2).

A libvlc executor deadlock is unrecoverable in-process — the Runtime
self-terminates and systemd restarts it. Without bookkeeping that
becomes a crash-loop: this file persists each fatal stall and decides,
on the next boot, whether to hold escalation.

<media_dir>/.media-recovery.json:
  {stalls: [{at, cmd}...],            # bounded — last 20
   warm_disabled: bool}               # once a stall lands in a warm_*
                                      # command, boot warm-up is the
                                      # proven trigger — stay off

evaluate() gates two protections:
  - warm_disable: skip the warm-up cycle that deadlocked
  - hold: >= max_n stalls inside window_s → readiness reports a
    recovery hold (operator attention) instead of looping forever.
    A healthy run naturally ages stalls out of the window.
"""

import json
import time
from pathlib import Path

RECOVERY_FILE = ".media-recovery.json"
_KEEP = 20


def load(media_dir):
    try:
        d = json.loads((Path(media_dir) / RECOVERY_FILE).read_text())
        return d if isinstance(d, dict) else {"stalls": []}
    except (OSError, ValueError):
        return {"stalls": []}


def save(media_dir, rec):
    try:
        (Path(media_dir) / RECOVERY_FILE).write_text(
            json.dumps(rec, indent=2))
        return True
    except OSError:
        return False


def record_stall(media_dir, cmd, now=None):
    """Append a fatal-stall record; returns the updated record."""
    now = now if now is not None else time.time()
    rec = load(media_dir)
    stalls = rec.get("stalls") or []
    stalls.append({"at": now, "cmd": str(cmd)})
    rec["stalls"] = stalls[-_KEEP:]
    # A stall inside a warm_* command proves the warm-up trigger —
    # disable it permanently (operator may delete the file to
    # re-enable once hardware/audio commissioning is corrected).
    if str(cmd).startswith("warm"):
        rec["warm_disabled"] = True
    save(media_dir, rec)
    return rec


def evaluate(rec, window_s=3600.0, max_n=3, now=None):
    """Decide recovery policy for THIS boot from the stall history.

    {recent_stalls, hold, warm_disable, stalls}
    """
    now = now if now is not None else time.time()
    stalls = [s for s in (rec.get("stalls") or [])
              if isinstance(s, dict) and s.get("at")]
    recent = [s for s in stalls if now - s["at"] <= window_s]
    return {"recent_stalls": len(recent),
            "hold": len(recent) >= max_n,
            "warm_disable": bool(rec.get("warm_disabled")),
            "stalls": stalls}
