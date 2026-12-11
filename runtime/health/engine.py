"""System Health & Diagnostics Engine — collection, assessment, faults.

Non-blocking by contract: providers must bound their I/O (timeouts) and
collection runs on a daemon thread (auto_thread) or via explicit
collect_now() calls in tests/sim. Engine state is rebuilt every cycle —
a subsystem's record is always the freshest assessment plus explicitly
flagged stale metrics when collection is failing.
"""
import threading
import time
import uuid

from shared import diagnostics_contract as DC
from .store import HealthStore


class DiagError(Exception):
    """Provider collection failure — code drives event typing."""
    def __init__(self, message, code="unreachable"):
        super().__init__(message)
        self.code = code


class DiagnosticProvider:
    """Interface — implementations return a sample dict (never raise
    except DiagError):
      {info: {firmware_version, api_version, uptime_s, ...},
       integration_status, health, reason, warnings[],
       metrics: {name: contract.metric()}, detail: {},
       fault_candidates: [{code, severity, message, details}],
       events: [contract.diag_event()]}"""
    subsystem_id = "provider"
    subsystem_type = "generic"
    display_name = "Provider"
    device_id = None
    data_source = DC.SOURCE_LIVE

    def collect(self):  # pragma: no cover - interface
        raise NotImplementedError


DEFAULTS = {"interval_s": 10, "timeout_s": 4, "stale_after_s": 45,
            "confirm_collections": 2, "metrics_retention_s": 7 * 86400,
            "event_limit": 5000}


class HealthEngine:
    def __init__(self, store=None, config=None, events_log=None,
                 now=None, auto_thread=True):
        cfg = dict(DEFAULTS, **(config or {}))
        self.cfg = cfg
        self.store = store
        self._log = events_log
        self._now = now or time.time
        self._providers = {}
        self._records = {}                # sub_id -> latest record
        self._conn = {}                   # sub_id -> connectivity state
        self._fault_seen = {}             # fault_key -> consecutive count
        self._last_collection = None
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        if auto_thread:
            self.start()

    # -- lifecycle -------------------------------------------------------------

    def start(self):
        if self._thread:
            return
        self._thread = threading.Thread(
            target=self._loop, name="health-collect", daemon=True)
        self._thread.start()

    def shutdown(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=3)
            self._thread = None

    def _loop(self):
        while not self._stop.wait(float(self.cfg["interval_s"])):
            try:
                self.collect_now()
            except Exception:               # never let the loop die
                if self._log:
                    self._log.log("health_engine_error",
                                  "collection cycle failed",
                                  severity="warning")

    # -- registration ------------------------------------------------------------

    def register(self, provider):
        self._providers[provider.subsystem_id] = provider
        self._conn.setdefault(provider.subsystem_id, {
            "reachable": None, "last_attempt": None,
            "last_success": None, "consecutive_failures": 0,
            "connection_losses": 0, "recoveries": 0,
            "last_loss": None, "last_recovery": None,
            "last_latency_ms": None, "recent": []})

    # -- collection --------------------------------------------------------------

    def collect_now(self, subsystem_id=None):
        now = self._now()
        targets = ([self._providers[subsystem_id]]
                   if subsystem_id else list(self._providers.values()))
        for p in targets:
            try:
                self._collect_one(p, now)
            except Exception as e:
                self._emit(DC.diag_event(
                    "configuration_error", p.subsystem_id,
                    device_id=p.device_id, severity="error",
                    message=f"provider exception: {e}"))
        self._last_collection = now
        return self.overview()

    def _collect_one(self, p, now):
        conn = self._conn[p.subsystem_id]
        conn["last_attempt"] = now
        t0 = now
        try:
            sample = p.collect()
        except DiagError as e:
            self._collect_failed(p, conn, e, now)
            return
        conn["last_latency_ms"] = round((self._now() - t0) * 1000, 1)
        self._collect_ok(p, conn, sample, now)

    def _collect_failed(self, p, conn, err, now):
        conn["consecutive_failures"] += 1
        conn["reachable"] = False
        conn["recent"].append({"ts": now, "ok": False,
                               "code": err.code})
        conn["recent"] = conn["recent"][-20:]
        prev = self._records.get(p.subsystem_id)
        health = (DC.HEALTH_OFFLINE
                  if conn["consecutive_failures"] >=
                  self.cfg["confirm_collections"]
                  else DC.HEALTH_DEGRADED)
        ev_type = ("communication_timeout" if err.code == "timeout"
                   else "device_disconnected")
        # event on transition to offline only — dedup is the job
        if prev is None or prev["health"] != DC.HEALTH_OFFLINE:
            if health == DC.HEALTH_OFFLINE:
                conn["connection_losses"] += 1
                conn["last_loss"] = now
                self._emit(DC.diag_event(
                    ev_type, p.subsystem_id, device_id=p.device_id,
                    severity="error",
                    fault_code="device_unreachable",
                    message=f"{p.display_name} unreachable: {err}"))
        self._process_faults(
            p, [{"code": "device_unreachable", "severity": "error",
                 "message": f"collection failed: {err}",
                 "details": {"code": err.code}}],
            present=conn["consecutive_failures"] >=
            self.cfg["confirm_collections"], now=now)
        # rebuild record: keep last-known metrics, flagged stale
        rec = DC.subsystem_health(
            DC.subsystem_descriptor(
                p.subsystem_id, p.subsystem_type, p.display_name,
                device_id=p.device_id, data_source=p.data_source),
            health,
            (prev or {}).get("integration_status",
                            DC.INTEGRATION_UNCOMMISSIONED),
            last_successful_comm=conn["last_success"],
            last_telemetry_at=(prev or {}).get("last_telemetry_at"),
            metrics={n: dict(m, stale=True)
                     for n, m in ((prev or {}).get("metrics") or
                                  {}).items()},
            warnings=[f"collection failing ({err.code}): {err}"],
            capabilities=(prev or {}).get("capabilities"),
            detail=(prev or {}).get("detail"),
            software_version=(prev or {}).get("software_version"),
            firmware_version=(prev or {}).get("firmware_version"),
            api_version=(prev or {}).get("api_version"),
            reason=f"unreachable ({err.code}) — telemetry stale",
        )
        self._records[p.subsystem_id] = rec

    def _collect_ok(self, p, conn, sample, now):
        first_success = conn["last_success"] is None
        was_offline = conn["consecutive_failures"] > 0
        conn["last_success"] = now
        conn["reachable"] = True
        conn["recent"].append({"ts": now, "ok": True,
                               "latency_ms": conn["last_latency_ms"]})
        conn["recent"] = conn["recent"][-20:]
        if was_offline:
            conn["recoveries"] += 1
            conn["last_recovery"] = now
            self._emit(DC.diag_event(
                "device_recovered", p.subsystem_id,
                device_id=p.device_id, severity="info",
                message=f"{p.display_name} recovered after "
                        f"{conn['consecutive_failures']} failed "
                        "collections"))
            self._process_faults(
                p, [{"code": "device_unreachable", "severity": "error",
                     "message": "recovered"}],
                present=False, now=now)
        elif first_success:
            self._emit(DC.diag_event(
                "device_connected", p.subsystem_id,
                device_id=p.device_id, severity="info",
                message=f"{p.display_name} connected"))
        conn["consecutive_failures"] = 0

        info = sample.get("info") or {}
        health = sample.get("health") or DC.HEALTH_HEALTHY
        if sample.get("warnings") and health == DC.HEALTH_HEALTHY:
            health = DC.HEALTH_DEGRADED
        rec = DC.subsystem_health(
            DC.subsystem_descriptor(
                p.subsystem_id, p.subsystem_type, p.display_name,
                device_id=p.device_id, data_source=p.data_source),
            health,
            sample.get("integration_status",
                       DC.INTEGRATION_COMMISSIONED),
            last_successful_comm=conn["last_success"],
            last_telemetry_at=now,
            uptime_s=info.get("uptime_s"),
            metrics=sample.get("metrics"),
            warnings=sample.get("warnings"),
            dependencies=sample.get("dependencies"),
            capabilities=sample.get("capabilities"),
            last_operation=sample.get("last_operation"),
            detail=sample.get("detail"),
            software_version=info.get("software_version"),
            firmware_version=info.get("firmware_version"),
            api_version=info.get("api_version"),
            reason=sample.get("reason"),
        )
        self._records[p.subsystem_id] = rec
        if self.store:
            met = dict(sample.get("metrics") or {})
            met["latency_ms"] = DC.metric(conn["last_latency_ms"], "ms")
            self.store.add_metrics(p.subsystem_id, met, now)
        for ev in sample.get("events") or []:
            ev.setdefault("subsystem_id", p.subsystem_id)
            ev.setdefault("device_id", p.device_id)
            self._emit(ev)
        self._process_faults(p, sample.get("fault_candidates") or [],
                             present=True, now=now)
        # clear provider-declared faults that went absent
        self._reconcile_faults(p, sample, now)

    # -- faults -----------------------------------------------------------------

    def _fault_key(self, sub_id, code):
        return f"{sub_id}:{code}"

    def _process_faults(self, p, candidates, present, now):
        """present=True: candidates are the current observations (dedup +
        confirm->active). present=False: forced-clear list."""
        if not self.store:
            return
        for c in candidates:
            key = self._fault_key(p.subsystem_id, c["code"])
            if present:
                self._fault_seen[key] = self._fault_seen.get(key, 0) + 1
                lifecycle, created = self.store.upsert_fault(
                    key, p.subsystem_id, c["code"],
                    c.get("severity", "warning"), c.get("message", ""),
                    now, device_id=p.device_id,
                    details=c.get("details"))
                if (lifecycle == "detected" and
                        self._fault_seen[key] >=
                        self.cfg["confirm_collections"]):
                    self.store.set_fault_lifecycle(key, "active", now)
                    self._emit(DC.diag_event(
                        "configuration_error" if "config" in c["code"]
                        else "communication_timeout"
                        if "timeout" in c["code"]
                        else "device_disconnected",
                        p.subsystem_id, device_id=p.device_id,
                        severity=c.get("severity", "warning"),
                        fault_code=c["code"], message=c.get("message", ""),
                        details=c.get("details")))

    def _reconcile_faults(self, p, sample, now):
        """Faults for this subsystem that are active but absent from the
        latest sample are recovered; untouched codes are left alone."""
        if not self.store:
            return
        declared = {c["code"]
                    for c in sample.get("fault_candidates") or []}
        managed = set(sample.get("managed_fault_codes") or declared)
        for f in self.store.faults(lifecycle=["detected", "confirmed",
                                              "active"]):
            if f["subsystem_id"] != p.subsystem_id:
                continue
            if f["code"] in managed and f["code"] not in declared:
                self.store.set_fault_lifecycle(
                    f["fault_key"], "recovered", now)
                self._emit(DC.diag_event(
                    "device_recovered", p.subsystem_id,
                    device_id=p.device_id, severity="info",
                    fault_code=f["code"],
                    message=f"fault cleared: {f['message']}"))

    # -- output ------------------------------------------------------------------

    def _emit(self, ev):
        if self.store:
            ev_id = self.store.add_event(ev)
        else:
            ev_id = uuid.uuid4().hex[:12]
        if self._log:
            self._log.log(ev.get("event_type"), ev.get("message", ""),
                          severity=ev.get("severity", "info"),
                          source="health",
                          device_id=ev.get("device_id"),
                          correlation_id=ev.get("correlation_id"),
                          data=ev.get("details") or {})
        return ev_id

    def record(self, subsystem_id):
        rec = self._records.get(subsystem_id)
        if not rec:
            return None
        now = self._now()
        stale = (rec.get("last_telemetry_at") is not None and
                 now - rec["last_telemetry_at"] >
                 self.cfg["stale_after_s"])
        conn = self._conn.get(subsystem_id, {})
        out = dict(rec)
        out["telemetry_stale"] = stale
        out["connectivity"] = conn
        if self.store:
            out["faults"] = [f for f in self.store.faults(
                lifecycle=["detected", "confirmed", "active"])
                if f["subsystem_id"] == subsystem_id]
        return out

    def overview(self):
        records = [self.record(s) for s in self._providers]
        records = [r for r in records if r]
        counts = {h: 0 for h in DC.HEALTH_CLASSES}
        for r in records:
            counts[r["health"]] += 1
        overall = DC.HEALTH_UNKNOWN
        for h in DC.HEALTH_SEVERITY_ORDER:
            if counts[h]:
                overall = h
                break
        return {"overall_health": overall,
                "counts": counts,
                "subsystems": [self._summary(r) for r in records],
                "last_collection": self._last_collection,
                "collection_interval_s": self.cfg["interval_s"]}

    def _summary(self, r):
        return {"subsystem_id": r["subsystem_id"],
                "subsystem_type": r["subsystem_type"],
                "display_name": r["display_name"],
                "device_id": r["device_id"],
                "health": r["health"],
                "health_reason": r.get("health_reason"),
                "integration_status": r["integration_status"],
                "data_source": r["data_source"],
                "telemetry_stale": r.get("telemetry_stale", False),
                "last_telemetry_at": r.get("last_telemetry_at"),
                "active_faults": len(r.get("faults") or []),
                "warnings": len(r.get("warnings") or [])}

    def events(self, **kw):
        return self.store.events(**kw) if self.store else []

    def faults(self, lifecycle=("detected", "confirmed", "active")):
        return self.store.faults(lifecycle=lifecycle) \
            if self.store else []

    def metrics(self, subsystem_id, metric=None, since=None, limit=200):
        return self.store.metrics(subsystem_id, metric, since, limit) \
            if self.store else []

    # -- snapshot -----------------------------------------------------------------

    _SENSITIVE = ("token", "password", "secret", "passwd", "apikey",
                  "api_key", "authorization", "credential")

    @classmethod
    def _redact(cls, obj):
        if isinstance(obj, dict):
            return {k: ("<redacted>" if any(
                s in str(k).lower() for s in cls._SENSITIVE)
                else cls._redact(v)) for k, v in obj.items()}
        if isinstance(obj, list):
            return [cls._redact(v) for v in obj]
        return obj

    def snapshot(self, runtime_info=None):
        snap = {
            "contract_version": DC.DIAGNOSTIC_CONTRACT_VERSION,
            "generated_at": self._now(),
            "runtime": runtime_info or {},
            "overview": self.overview(),
            "subsystems": [self.record(s) for s in self._providers],
            "faults": self.store.faults() if self.store else [],
            "events": self.events(limit=200),
            "diagnostic_capabilities": {
                "providers": list(self._providers),
                "endpoints": ["health/system", "health/subsystems",
                              "health/subsystems/<id>", "health/events",
                              "health/faults",
                              "health/metrics/<sub>/<metric>",
                              "health/snapshot"],
            },
        }
        return self._redact(snap)


def create_health_engine(runtime, auto_thread=True, now=None):
    """Build the engine + providers for a RuntimeContext."""
    from .providers.display import DisplayHealthProvider
    from .providers.esp32 import build_esp32_providers
    from .providers.audio import AudioHealthProvider
    from .providers.interaction import InteractionHealthProvider
    from .providers.lifecycle import RuntimeLifecycleProvider
    from .providers.network import NetworkHealthProvider
    from .providers.runtime_host import RuntimeHostProvider
    from .providers.speech import SpeechHealthProvider

    cfg = getattr(runtime.config, "health", {}) or {}
    db_path = cfg.get("db_path")
    store = HealthStore(db_path,
                        metric_retention_s=cfg.get(
                            "metrics_retention_s",
                            DEFAULTS["metrics_retention_s"]),
                        event_limit=cfg.get("event_limit",
                                            DEFAULTS["event_limit"])) \
        if db_path else None
    engine = HealthEngine(store=store, config=cfg,
                          events_log=runtime.events, now=now,
                          auto_thread=False)
    engine.register(RuntimeHostProvider(runtime))
    engine.register(RuntimeLifecycleProvider(runtime))
    engine.register(DisplayHealthProvider(runtime))
    engine.register(AudioHealthProvider(runtime))
    engine.register(NetworkHealthProvider(runtime))
    engine.register(InteractionHealthProvider(runtime))
    engine.register(SpeechHealthProvider(runtime))
    for p in build_esp32_providers(runtime):
        engine.register(p)
    try:
        engine.collect_now()          # initial telemetry before serving
    except Exception:
        pass
    if auto_thread:
        engine.start()
    return engine
