"""Runtime host self-diagnostics — wraps diagnostics.collect().

Real measured data only (cpu/mem/temp/storage from psutil//proc); the
provider is registered under subsystem_id 'runtime_host' so the System
Health Center card shows live host telemetry rather than a placeholder.

Also reports SUBSYSTEM LIVENESS: the director tick, audio pump and
media event-drain each stamp a progress heartbeat. A wedged worker
(the commissioned lock-inversion symptom: HTTP fine, lifecycle alive,
subsystems frozen) surfaces here as a stalled-progress warning.
"""
import time

from shared import constants as C
from shared import diagnostics_contract as DC
from ..engine import DiagnosticProvider

_STALL_S = 2.0   # heartbeat cadence is 50–100ms; >2s = wedged


class RuntimeHostProvider(DiagnosticProvider):
    subsystem_type = "runtime_host"
    data_source = DC.SOURCE_LIVE

    def __init__(self, runtime):
        self.runtime = runtime
        self.subsystem_id = "runtime_host"
        self.display_name = "Raspberry Pi Runtime"
        self.device_id = runtime.config.device_id
        self.simulated = getattr(runtime, "simulated", False)
        if self.simulated:
            self.data_source = DC.SOURCE_SIMULATED

    def _liveness(self):
        """Subsystem progress heartbeats — thread alive but heartbeat
        stale means the worker is wedged inside a call (lock inversion,
        blocking callback), which a mere HTTP 200 never detects."""
        now = time.monotonic()
        live, warnings = {}, []

        def _probe(name, thread, stamp, backlog=None):
            if not stamp:
                live[name] = {"alive": bool(
                    thread and thread.is_alive())}
                return
            age = max(0.0, now - stamp)
            ent = {"alive": bool(thread and thread.is_alive()),
                   "age_s": round(age, 3)}
            if backlog is not None:
                ent["backlog"] = backlog
            live[name] = ent
            if thread is not None and thread.is_alive() and \
                    age > _STALL_S and (backlog is None or backlog > 0):
                warnings.append(
                    f"{name} thread alive but progress stalled "
                    f"{age:.1f}s ago"
                    + (f" ({backlog} queued events unprocessed)"
                       if backlog else "")
                    + " — cross-subsystem lock inversion suspected")

        director = getattr(self.runtime, "director", None)
        audio = getattr(self.runtime, "audio", None)
        media = getattr(self.runtime, "media", None)
        mb = getattr(media, "backend", None) if media else None
        _probe("director_tick", getattr(director, "_thread", None),
               getattr(director, "_last_tick", 0.0),
               getattr(director, "_inbox", None).qsize()
               if getattr(director, "_inbox", None) is not None else None)
        _probe("audio_pump", getattr(audio, "_thread", None),
               getattr(audio, "_last_pump", 0.0))
        _probe("media_drain", getattr(mb, "_evt_thread", None),
               getattr(mb, "_last_drain", 0.0),
               mb._evt_q.qsize()
               if getattr(mb, "_evt_q", None) is not None else None)
        return live, warnings

    def collect(self):
        d = self.runtime.diag()
        liveness, warnings = self._liveness()
        health = (DC.HEALTH_MAINTENANCE
                  if getattr(self.runtime, "maintenance", False)
                  else DC.HEALTH_HEALTHY)
        if warnings:
            health = DC.HEALTH_DEGRADED
        return {
            "warnings": warnings,
            "info": {"uptime_s": d.get("uptime_sec"),
                     "software_version": C.VERSION},
            "health": health,
            "integration_status": DC.INTEGRATION_COMMISSIONED,
            "metrics": {
                "cpu_percent": DC.metric(d.get("cpu_percent"), "%",
                                         supported=d.get("cpu_percent")
                                         is not None),
                "memory_percent": DC.metric(d.get("memory_percent"), "%",
                                            supported=d.get(
                                                "memory_percent")
                                            is not None),
                "cpu_temp_c": DC.metric(d.get("cpu_temp_c"), "C",
                                        supported=d.get("cpu_temp_c")
                                        is not None),
                "storage_free_mb": DC.metric(d.get("storage_free_mb"),
                                             "MB"),
                "uptime_s": DC.metric(d.get("uptime_sec"), "s"),
            },
            "fault_candidates": [],
            "managed_fault_codes": [],
            "detail": {
                "platform": d.get("platform"),
                "pi_model": d.get("pi_model"),
                "os_version": d.get("os_version"),
                "throttled": d.get("throttled"),
                "state": getattr(self.runtime.sm, "state", None),
                "subsystem_liveness": liveness,
            },
            "capabilities": ["host_metrics", "subsystem_liveness"],
        }
