"""Runtime lifecycle diagnostics — uptime, restarts, termination reason,
readiness gate, appliance mode.

This is the appliance-mode subsystem record: whether the Runtime is
self-recovering as designed. Restart count + last-termination reason
come from the .lifecycle.json journal (persists across restarts);
system uptime comes from psutil; readiness is the ordered component-
init report. Always reports live data — it runs inside the Runtime.
"""
import time

import psutil

from shared import constants as C
from shared import diagnostics_contract as DC
from ..engine import DiagnosticProvider


class RuntimeLifecycleProvider(DiagnosticProvider):
    subsystem_type = "runtime_lifecycle"
    data_source = DC.SOURCE_LIVE

    def __init__(self, runtime):
        self.runtime = runtime
        self.subsystem_id = "runtime_lifecycle"
        self.display_name = "Runtime Lifecycle"
        self.device_id = runtime.config.device_id

    def collect(self):
        life = self.runtime.lifecycle.status()
        ready = self.runtime.readiness_report()
        hb_age = life.get("heartbeat_age_s")
        warnings = []
        faults = []
        lt = life.get("last_termination") or {}
        if lt.get("reason") and "unclean" in str(lt.get("reason")):
            warnings.append(
                f"previous run ended abnormally: {lt['reason']}")
            faults.append({"code": "unclean_shutdown",
                           "severity": "warning",
                           "message": f"last termination: "
                                      f"{lt['reason']}",
                           "details": {"at": lt.get("at")}})
        if hb_age is None or hb_age > 45:
            warnings.append("heartbeat file stale/missing")
        for comp in ready.get("failed") or []:
            warnings.append(f"component failed: {comp}")
            faults.append({"code": "component_failed",
                           "severity": "warning",
                           "message": f"startup component '{comp}' failed",
                           "details": {"component": comp}})

        health = DC.HEALTH_HEALTHY if ready.get("ready") \
            else DC.HEALTH_DEGRADED
        try:
            sys_uptime = round(time.time() - psutil.boot_time(), 1)
        except Exception:
            sys_uptime = None

        return {
            "info": {"version": C.VERSION,
                     "pid": life.get("pid"),
                     "appliance_mode": ready.get("appliance", {})
                            .get("mode")},
            "health": health,
            "integration_status": DC.INTEGRATION_COMMISSIONED,
            "software_version": C.VERSION,
            "metrics": {
                "runtime_uptime_s": DC.metric(life.get("uptime_s"), "s"),
                "system_uptime_s": DC.metric(sys_uptime, "s",
                                           supported=sys_uptime
                                           is not None),
                "restarts": DC.metric(life.get("restarts")),
                "heartbeat_age_s": DC.metric(
                    hb_age, "s", supported=hb_age is not None,
                    stale=hb_age is None or hb_age > 45),
            },
            "warnings": warnings,
            "fault_candidates": faults,
            "managed_fault_codes": ["unclean_shutdown",
                                    "component_failed"],
            "detail": {
                "started_at": life.get("started_at"),
                "restarts": life.get("restarts"),
                "last_termination": lt,
                "heartbeat_file": life.get("heartbeat_file"),
                "heartbeat_age_s": hb_age,
                "ready": ready.get("ready"),
                "components": ready.get("components"),
                "degraded_components": ready.get("degraded"),
                "failed_components": ready.get("failed"),
                "appliance": ready.get("appliance"),
                "history_tail": (life.get("history") or [])[-5:],
            },
            "capabilities": ["readiness", "lifecycle_journal",
                             "heartbeat", "restart_count"],
        }
