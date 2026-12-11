"""Display readiness & geometry diagnostics — detects drift and recovers.

Re-probes the compositor on the SHDE cadence and compares effective
geometry to the media engine's adopted size. On drift (monitor replaced,
rotation changed, session settled late) it triggers the existing
`refresh_display()` path — geometry is re-read and re-applied without
touching commissioned calibration (.display.json stays authoritative).
A disconnected/undetected display degrades honestly — never fakes dims.
"""
from shared import diagnostics_contract as DC
from ..engine import DiagnosticProvider
from ... import diagnostics


class DisplayHealthProvider(DiagnosticProvider):
    subsystem_type = "display"
    data_source = DC.SOURCE_LIVE

    def __init__(self, runtime):
        self.runtime = runtime
        self.subsystem_id = "display"
        self.display_name = "Display"
        self.device_id = runtime.config.device_id
        self._recoveries = 0
        self._last_mismatch_key = None

    def collect(self):
        probed = diagnostics.probe_display(
            getattr(self.runtime.config, "display_env", None))
        size = self.runtime.media.display_size or {}
        cfg = self.runtime.media.display_cfg or {}
        warnings = []
        events = []

        connected = bool(probed.get("width") and probed.get("height"))
        if not connected:
            health = DC.HEALTH_DEGRADED
            reason = "no display geometry detected"
            warnings.append("display probe returned no geometry — "
                            "HDMI/EDID may be unavailable")
        else:
            cur = (size.get("w"), size.get("h"))
            new = (probed["width"], probed["height"])
            if cur != new and any(cur):
                # geometry drift — recover via the existing refresh path;
                # persisted display_cfg (scale/offsets) is untouched
                self.runtime.media.refresh_display()
                self._recoveries += 1
                events.append(DC.diag_event(
                    "sensor_recovery", self.subsystem_id,
                    severity="warning",
                    message="display geometry changed — media engine "
                            "re-adopted dimensions",
                    details={"was": f"{cur[0]}x{cur[1]}",
                             "now": f"{new[0]}x{new[1]}",
                             "source": probed.get("source")}))
                warnings.append(
                    f"display geometry changed {cur[0]}x{cur[1]} → "
                    f"{new[0]}x{new[1]} — recovered")
            health = DC.HEALTH_HEALTHY
            reason = None

        # Intended-vs-actual: boot-time compositor commissioning.
        # A commissioned rotation that still mismatches (apply failed
        # or no display tool) degrades honestly once per state change.
        d_os = getattr(self.runtime, "display_os", None) or {}
        mm = d_os.get("mismatches") or []
        intended = d_os.get("intended") or {}
        if mm:
            key = ",".join(f"{m['field']}={m['actual']}" for m in mm)
            desc = "; ".join(
                f"{m['field']} want={m['expected']} got={m['actual']}"
                for m in mm)
            warnings.append(
                f"compositor mismatch vs commissioned: {desc}")
            health = DC.HEALTH_DEGRADED
            if reason is None:
                reason = f"compositor mismatch: {desc}"
            if key != self._last_mismatch_key:
                events.append(DC.diag_event(
                    "configuration_error", self.subsystem_id,
                    severity="warning",
                    fault_code="display_commission_mismatch",
                    message="actual display differs from commissioned "
                            "state",
                    details={"mismatches": mm,
                             "intended": intended,
                             "applied": d_os.get("applied")}))
            self._last_mismatch_key = key
        else:
            self._last_mismatch_key = None

        if not self.runtime.media.backend:
            warnings.append("media backend not initialized")
            health = DC.HEALTH_DEGRADED

        return {
            "info": {"backend": self.runtime.media.backend.name,
                     "output": probed.get("output"),
                     "session_type": probed.get("session_type"),
                     "probe_source": probed.get("source")},
            "health": health,
            "integration_status": (DC.INTEGRATION_COMMISSIONED
                                   if size.get("w") else
                                   DC.INTEGRATION_UNCOMMISSIONED),
            "reason": reason,
            "metrics": {
                "width_px": DC.metric((self.runtime.media.display_size
                                       or {}).get("w"), "px"),
                "height_px": DC.metric((self.runtime.media.display_size
                                        or {}).get("h"), "px"),
                "scale_pct": DC.metric(cfg.get("scale_percent"), "%",
                                       supported=cfg.get(
                                           "scale_percent") is not None),
                "refresh_hz": DC.metric(probed.get("refresh_hz"), "Hz",
                                        supported=probed.get(
                                            "refresh_hz") is not None),
                "geometry_recoveries": DC.metric(self._recoveries),
            },
            "warnings": warnings,
            "events": events,
            "managed_fault_codes": [],
            "detail": {
                "detected": probed,
                "commissioned": intended or None,
                "mismatches": mm,
                "applied": d_os.get("applied"),
                "verified": d_os.get("verified"),
                "adopted_size": size,
                "scaling_mode": cfg.get("scaling_mode"),
                "fullscreen": cfg.get("fullscreen"),
                "surface_released": self.runtime.media._surface_released,
                "playback": self.runtime.media.tracker.status,
            },
            "capabilities": ["geometry_probe", "drift_recovery",
                             "readiness"],
        }
