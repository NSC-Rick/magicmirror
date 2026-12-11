"""Network resilience diagnostics — NetworkManager connectivity state.

The Runtime is offline-capable by design: Wi-Fi loss must never stop
playback, the Director, audio or voice activation. This provider makes
that resilience *observable*: connection state, IP, Wi-Fi signal,
outage duration, drop/restore transitions (emitted as SHDE journal
events). NetworkManager owns reconnection — this only watches.
"""
import time

from shared import diagnostics_contract as DC
from ..engine import DiagnosticProvider


class NetworkHealthProvider(DiagnosticProvider):
    subsystem_type = "network"
    data_source = DC.SOURCE_LIVE

    def __init__(self, runtime):
        self.runtime = runtime
        self.monitor = runtime.network
        self.subsystem_id = "network"
        self.display_name = "Network"
        self.device_id = runtime.config.device_id
        self._seen_transitions = 0

    def collect(self):
        if self.monitor is None or not self.monitor._available:
            self.data_source = DC.SOURCE_UNAVAILABLE
            return {"info": {"manager": "networkmanager"},
                    "health": DC.HEALTH_UNKNOWN,
                    "integration_status":
                        DC.INTEGRATION_NOT_CONFIGURED,
                    "metrics": {},
                    "detail": {"note": "nmcli unavailable or monitoring "
                                       "disabled — connectivity not "
                                       "observable"}}
        self.data_source = DC.SOURCE_LIVE
        self.monitor.sample()            # fresh observation this cycle
        s = self.monitor.summary()
        connected = s.get("connected")
        state = s.get("state") or "unknown"

        if connected is True:
            health = DC.HEALTH_HEALTHY
            integration = DC.INTEGRATION_COMMISSIONED
            reason = None
        elif connected is False:
            health = DC.HEALTH_OFFLINE
            integration = DC.INTEGRATION_COMMISSIONED
            reason = f"network offline ({state}) — local operation " \
                     "unaffected"
        else:
            health = DC.HEALTH_UNKNOWN
            integration = DC.INTEGRATION_UNCOMMISSIONED
            reason = "connectivity state undetermined"

        warnings = []
        if state == "connected_site":
            health = DC.HEALTH_DEGRADED
            reason = "limited connectivity (site-only)"
            warnings.append("no internet route — site-only connectivity")
        if state == "connecting":
            health = DC.HEALTH_DEGRADED
            reason = "reconnecting"
            warnings.append("NetworkManager reconnecting")
        sig = s.get("signal_dbm")
        if sig is not None and sig < 25:
            warnings.append(f"weak wifi signal ({sig}%)")

        # OS-level watchdog state (magicmirror-netwatch) — recovery
        # attempts are OS-owned; Runtime only surfaces them.
        from pathlib import Path
        import json as _json
        watch = None
        try:
            watch = _json.loads(
                (Path(self.runtime.config.media_dir)
                 / "netwatch.json").read_text())
        except (OSError, ValueError, AttributeError):
            watch = None
        if watch and watch.get("escalations"):
            warnings.append(
                f"network watchdog escalated: "
                f"{watch.get('last_action') or 'recovery in progress'}")
        if watch and watch.get("state") == "recovering" and \
                health == DC.HEALTH_HEALTHY:
            health = DC.HEALTH_DEGRADED
            reason = "watchdog recovering connectivity"

        # Transition journal → SHDE events since last collect.
        events = []
        hist = s.get("history") or []
        for t in hist[self._seen_transitions:]:
            if t.get("to") == "offline":
                events.append(DC.diag_event(
                    "device_disconnected", self.subsystem_id,
                    severity="warning", fault_code="network_offline",
                    message="network connectivity lost",
                    details={"state": t.get("state")}))
            elif t.get("to") == "online":
                events.append(DC.diag_event(
                    "device_recovered", self.subsystem_id,
                    severity="info", fault_code="network_offline",
                    message="network connectivity restored",
                    details={"offline_s": t.get("offline_s"),
                             "ip": t.get("ip")}))
        self._seen_transitions = len(hist)

        return {
            "info": {"device": s.get("device"),
                     "kind": s.get("kind"),
                     "ssid": s.get("ssid"),
                     "ip": s.get("ip"),
                     "manager": "networkmanager"},
            "health": health,
            "integration_status": integration,
            "reason": reason,
            "metrics": {
                "signal_dbm": DC.metric(sig, "%",
                                        supported=sig is not None),
                "offline_s": DC.metric(s.get("offline_s"), "s",
                                       supported=s.get("offline_s")
                                       is not None),
                "drops": DC.metric(s.get("drops")),
                "transitions": DC.metric(s.get("transitions")),
            },
            "warnings": warnings,
            "events": events,
            "fault_candidates": [{
                "code": "network_offline",
                "severity": "warning",
                "message": "network unreachable — Studio control and "
                           "remote services unavailable; local "
                           "experiences unaffected"}]
            if connected is False else [],
            "managed_fault_codes": ["network_offline"],
            "detail": {
                "connected": connected,
                "state": state,
                "lost_at": s.get("lost_at"),
                "restored_at": s.get("restored_at"),
                "offline_s": s.get("offline_s"),
                "device": s.get("device"),
                "kind": s.get("kind"),
                "ip": s.get("ip"),
                "ssid": s.get("ssid"),
                "signal_dbm": sig,
                "history": hist[-10:],
                "watchdog": watch,
            },
            "capabilities": ["status", "offline_tracking",
                             "transition_journal", "os_watchdog"],
        }
