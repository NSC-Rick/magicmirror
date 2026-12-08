"""Speech Recognition Engine diagnostics — provider/model/worker status.

Reports provider availability, model state, capture-feed health,
recognition counters and the active inhibition reason. A missing vosk
package or model degrades honestly — OFFLINE + not_configured — and
never affects video playback or other subsystems. Simulated provider
is labelled simulated end to end.
"""
import time

from shared import diagnostics_contract as DC
from ..engine import DiagnosticProvider


class SpeechHealthProvider(DiagnosticProvider):
    subsystem_type = "speech_recognition"
    data_source = DC.SOURCE_LIVE

    def __init__(self, runtime):
        self.runtime = runtime
        self.engine = runtime.speech
        self.subsystem_id = "speech"
        self.display_name = "Speech Recognition"
        self.device_id = runtime.config.device_id

    def collect(self):
        h = self.engine.health()
        simulated = bool(h.get("simulated"))
        enabled = h.get("enabled")
        available = h.get("provider_available")
        model_state = h.get("model_state")
        err = h.get("last_error")
        warnings = []

        if not enabled or h.get("mode") == "disabled":
            health = DC.HEALTH_UNKNOWN
            integration = DC.INTEGRATION_NOT_CONFIGURED
            self.data_source = DC.SOURCE_UNAVAILABLE
        elif simulated:
            health = DC.HEALTH_HEALTHY
            integration = DC.INTEGRATION_PENDING
            self.data_source = DC.SOURCE_SIMULATED
        elif not available or model_state == "unavailable":
            health = DC.HEALTH_OFFLINE
            integration = DC.INTEGRATION_NOT_CONFIGURED
            self.data_source = DC.SOURCE_UNAVAILABLE
        elif model_state in ("error",) or (err and h.get("finals") == 0):
            health = DC.HEALTH_FAULTED
            integration = DC.INTEGRATION_UNCOMMISSIONED
            self.data_source = DC.SOURCE_LIVE
        elif model_state in ("pending", "loading"):
            health = DC.HEALTH_DEGRADED
            integration = DC.INTEGRATION_UNCOMMISSIONED
            self.data_source = DC.SOURCE_LIVE
            warnings.append("recognition model still loading")
        else:
            health = DC.HEALTH_HEALTHY
            self.data_source = DC.SOURCE_LIVE
            if h.get("capturing") is False:
                health = DC.HEALTH_DEGRADED
                warnings.append("microphone stream not feeding "
                                "recognition")
            integration = (DC.INTEGRATION_COMMISSIONED
                           if (h.get("finals") or 0) > 0
                           else DC.INTEGRATION_UNCOMMISSIONED)
        if h.get("inhibited"):
            warnings.append(f"recognition inhibited: "
                            f"{h.get('inhibition_reason')}")

        faults = []
        if not available and enabled:
            faults.append({"code": "recognition_unavailable",
                           "severity": "warning",
                           "message": "vosk package not installed"})
        elif model_state == "error":
            faults.append({"code": "recognition_model",
                           "severity": "error",
                           "message": err or "model load failed"})
        for e in h.get("config_errors") or []:
            faults.append({"code": "speech_config",
                           "message": str(e)})

        return {
            "info": {"provider": h.get("provider"),
                     "model_path": h.get("model_path"),
                     "mode": h.get("mode")},
            "health": health,
            "integration_status": integration,
            "metrics": {
                "recognitions_total": DC.metric(h.get("finals")),
                "activations_total": DC.metric(h.get("activations")),
                "last_recognition_age_s": DC.metric(
                    _age(h.get("last_result_at")), "s",
                    supported=h.get("last_result_at") is not None),
                "latency_ms": DC.metric(h.get("last_latency_ms"), "ms",
                                        supported=h.get(
                                            "last_latency_ms")
                                        is not None),
                "queue_depth": DC.metric(h.get("queue_depth"),
                                         supported=h.get("queue_depth")
                                         is not None),
                "dropped_frames": DC.metric(h.get("dropped_frames"),
                                            supported=h.get(
                                                "dropped_frames")
                                            is not None),
            },
            "warnings": warnings,
            "fault_candidates": faults,
            "managed_fault_codes": [],
            "detail": {
                "simulated": simulated,
                "enabled": enabled,
                "mode": h.get("mode"),
                "model_state": model_state,
                "inhibited": h.get("inhibited"),
                "inhibition_reason": h.get("inhibition_reason"),
                "capturing": h.get("capturing"),
                "last_event": h.get("last_event"),
            },
            "capabilities": ["mode", "models", "activation_rules",
                             "test_match", "journal"],
        }


def _age(ts):
    return round(time.time() - ts, 1) if ts else None
