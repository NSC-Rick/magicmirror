"""Guest Interaction Engine diagnostics — capture path + session state.

Reports device availability, capture status, provider health, last
successful capture and config validity. Simulated provider is labelled
simulated; a physical provider that has never confirmed a capture is
reported UNCOMMISSIONED — mic commissioning is a physical step.
No raw audio ever reaches this surface (level statistics only).
"""
from shared import diagnostics_contract as DC
from ..engine import DiagnosticProvider


class InteractionHealthProvider(DiagnosticProvider):
    subsystem_type = "interaction"
    data_source = DC.SOURCE_LIVE

    def __init__(self, runtime):
        self.runtime = runtime
        self.engine = runtime.interaction
        self.subsystem_id = "interaction"
        self.display_name = "Guest Interaction Engine"
        self.device_id = runtime.config.device_id

    def collect(self):
        h = self.engine.health()
        p = self.engine.provider.status()
        simulated = bool(h.get("simulated"))
        last_capture = h.get("last_capture")
        errors = h.get("config_errors") or []
        connected = h.get("connected")
        capturing = bool(h.get("capturing"))
        err = h.get("last_error")

        if err or h.get("state") == "error":
            health = DC.HEALTH_FAULTED
        elif errors:
            health = DC.HEALTH_DEGRADED
        elif simulated:
            health = DC.HEALTH_HEALTHY
        elif not capturing or connected is False:
            health = DC.HEALTH_OFFLINE
        elif last_capture is None:
            health = DC.HEALTH_UNKNOWN
        else:
            health = DC.HEALTH_HEALTHY

        if simulated:
            integration = DC.INTEGRATION_PENDING
            self.data_source = DC.SOURCE_SIMULATED
        elif not capturing and not connected:
            integration = DC.INTEGRATION_NOT_CONFIGURED
            self.data_source = DC.SOURCE_UNAVAILABLE
        elif last_capture is None:
            integration = DC.INTEGRATION_UNCOMMISSIONED
            self.data_source = DC.SOURCE_LIVE
        else:
            integration = DC.INTEGRATION_COMMISSIONED
            self.data_source = DC.SOURCE_LIVE

        faults = []
        if err:
            faults.append({"code": "mic_capture_error",
                           "message": str(err)})
        for e in errors:
            faults.append({"code": "interaction_config",
                           "message": str(e)})

        return {
            "info": {"provider": h.get("provider"),
                     "device": h.get("device"),
                     "state": h.get("state")},
            "health": health,
            "integration_status": integration,
            "metrics": {
                "last_capture_age_s": DC.metric(
                    _age(last_capture), "s",
                    supported=last_capture is not None),
                "ambient_dbfs": DC.metric(p.get("ambient_dbfs"), "dBFS",
                                          supported=p.get("ambient_dbfs")
                                          is not None),
                "threshold_dbfs": DC.metric(p.get("threshold_dbfs"),
                                            "dBFS"),
                "sample_rate": DC.metric(p.get("sample_rate"), "Hz"),
            },
            "fault_candidates": faults,
            "managed_fault_codes": [],
            "detail": {
                "simulated": simulated,
                "capturing": capturing,
                "connected": connected,
                "calibrating": p.get("calibrating"),
                "devices": p.get("devices"),
                "last_event": h.get("last_event"),
            },
            "capabilities": ["devices", "capture_status",
                             "ambient_calibration", "level_dbfs"],
        }


def _age(ts):
    if not ts:
        return None
    import time
    return round(time.time() - ts, 1)
