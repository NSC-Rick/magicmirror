"""Network resilience monitor — NetworkManager-aware connectivity state.

Polls `nmcli` (NetworkManager's CLI) on the SHDE collection cadence and
maintains a transition journal: when connectivity dropped, when it came
back, how long the outage lasted. Purely observational — NetworkManager
owns reconnection (connection.autoconnect + retries); this module never
competes with its loops.

The runtime is offline-capable by design: a Wi-Fi outage must never stop
playback, the Experience Director, audio or voice activation. This
module exists to *report* that resilience, not to create it.

Every nmcli call is bounded by a subprocess timeout; a missing nmcli or
a non-NM host reports `available: False` and `state: unknown` — never
raises, never blocks startup.
"""

import logging
import shutil
import subprocess
import time
from collections import deque

log = logging.getLogger("runtime.network")

_NM_TIMEOUT = 3.0
_HISTORY_LIMIT = 100


def _nmcli(args, timeout=_NM_TIMEOUT):
    """Run nmcli; returns stdout or None on any failure."""
    if not shutil.which("nmcli"):
        return None
    try:
        r = subprocess.run(["nmcli", "-t"] + args,
                           capture_output=True, text=True,
                           timeout=timeout)
        return r.stdout if r.returncode == 0 else None
    except Exception:
        return None


class NetworkMonitor:
    """Stateful connectivity sampler — one instance per RuntimeContext.

    `sample()` is cheap (3 nmcli calls, each <3 s timeout) and designed
    for the 10 s SHDE cadence. Transitions are computed across samples
    so the health provider can emit lost/restored journal events.
    """

    def __init__(self, now=None, runner=None):
        self._now = now or time.time
        self._run = runner or _nmcli          # testable
        self._available = shutil.which("nmcli") is not None \
            or runner is not None
        self._last = None                     # last sample dict
        self._connected = None                # last known bool/None
        self._lost_at = None                  # ts of current/last outage start
        self._restored_at = None
        self._last_offline_s = None           # duration of last outage
        self._drops = 0                       # connected->lost transitions
        self._transitions = 0                 # total state transitions
        self._history = deque(maxlen=_HISTORY_LIMIT)

    # -- sampling ---------------------------------------------------------------
    def sample(self):
        """One connectivity snapshot + updated transition state."""
        now = self._now()
        state = self._general_state()
        dev = self._primary_device()
        observable = state is not None or bool(dev)
        if state in ("connected", "connected_site"):
            connected = True
        elif state in ("disconnected", "asleep"):
            connected = False
        elif dev.get("ip"):
            connected = True              # device truth beats state gap
        elif not (self._available and observable):
            connected = None              # no observability — unknown
        else:
            connected = False             # observable, nothing connected
        snap = {
            "available": self._available and observable,
            "connected": connected,
            "state": state or ("connected" if connected else "unknown"),
            "device": dev.get("device"),
            "kind": dev.get("kind"),
            "ip": dev.get("ip"),
            "ssid": dev.get("ssid"),
            "signal_dbm": dev.get("signal_dbm"),
            "at": now,
        }
        self._transition(connected, snap, now)
        self._last = snap
        return snap

    def _transition(self, connected, snap, now):
        if self._connected is None:           # first sample — record, no event
            self._connected = connected
            if connected is False:
                self._lost_at = now
            return
        if connected is None:                 # unknown stays unknown
            return
        if connected == self._connected:
            return
        self._transitions += 1
        if connected:                         # recovered
            self._restored_at = now
            if self._lost_at is not None:
                self._last_offline_s = round(now - self._lost_at, 1)
            self._history.append(
                {"at": now, "from": "offline", "to": "online",
                 "offline_s": self._last_offline_s,
                 "ip": snap.get("ip")})
        else:                                 # dropped
            self._drops += 1
            self._lost_at = now
            self._history.append(
                {"at": now, "from": "online", "to": "offline",
                 "state": snap.get("state")})
        self._connected = connected

    # -- nmcli probes -------------------------------------------------------------
    def _general_state(self):
        """nmcli general → overall connectivity word."""
        out = self._run(["-f", "STATE,CONNECTIVITY", "general"])
        if not out:
            return None
        # 'connected:full' | 'connected (site only):limited' | 'disconnected:none'
        line = out.splitlines()[0] if out.splitlines() else ""
        head = line.split(":", 1)[0].strip()
        return {"connected": "connected",
                "connected (site only)": "connected_site",
                "connecting": "connecting",
                "disconnected": "disconnected",
                "asleep": "asleep"}.get(head, head or None)

    def _primary_device(self):
        """First connected wifi/ethernet device → {device, kind, ip, ssid,
        signal_dbm}."""
        dev = kind = None
        out = self._run(["-f", "DEVICE,TYPE,STATE", "dev"])
        for line in (out or "").splitlines():
            f = line.split(":")
            if len(f) >= 3 and f[2] == "connected":
                dev, kind = f[0], f[1]
                break
        if not dev:
            return {}
        ip = None
        out = self._run(["-f", "IP4.ADDRESS", "dev", "show", dev])
        for line in (out or "").splitlines():
            if line.startswith("IP4.ADDRESS"):
                ip = line.split(":", 1)[1].strip().split("/")[0]
                break
        ssid = signal = None
        if kind == "wifi":
            out = self._run(
                ["-f", "ACTIVE,SSID,SIGNAL", "dev", "wifi",
                 "list", "--rescan", "no"])
            for line in (out or "").splitlines():
                f = line.split(":", 2)
                if len(f) == 3 and f[0] == "*":
                    ssid = f[1] or None
                    try:
                        signal = int(f[2])
                    except ValueError:
                        signal = None
                    break
        return {"device": dev, "kind": kind, "ip": ip,
                "ssid": ssid, "signal_dbm": signal}

    # -- reporting -----------------------------------------------------------------
    def offline_seconds(self, now=None):
        """Current outage duration; last outage when back online."""
        now = self._now() if now is None else now
        if self._connected is False and self._lost_at is not None:
            return round(now - self._lost_at, 1)
        return self._last_offline_s

    def summary(self):
        """Full diagnostics dict for /api/v1/network/status + SHDE."""
        snap = self._last or self.sample()
        return {**snap,
                "connected": self._connected,
                "lost_at": self._lost_at,
                "restored_at": self._restored_at,
                "offline_s": self.offline_seconds(),
                "drops": self._drops,
                "transitions": self._transitions,
                "history": list(self._history)}
