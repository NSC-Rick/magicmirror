"""Startup readiness registry — explicit per-component init status.

Every subsystem that boots inside RuntimeContext records one entry:
``{component, critical, status, detail, at}``. Statuses:

- ``ok``       — component initialized
- ``degraded`` — initialized but running a fallback (sim provider,
                 missing optional dep, no model)
- ``failed``   — component failed to initialize
- ``skipped``  — configured off

``ready()`` is true when every **critical** component is ok-or-degraded
and none failed. Optional components (ESP32, voice recognition,
sensors, external services) may be degraded or even failed without
blocking the mirror — a local experience must still run.

This is Runtime-owned truth exposed via /api/v1/system/readiness and
the SHDE lifecycle provider — Studio displays it, never computes it.
"""

import threading
import time


class Readiness:
    """Ordered component-init record + the ready gate."""

    def __init__(self, now=None):
        self._now = now or time.time
        self._lock = threading.Lock()
        self._entries = []

    def record(self, component, status="ok", critical=True, detail=""):
        """Append/refresh a component entry. Returns the entry."""
        with self._lock:
            for e in self._entries:
                if e["component"] == component:
                    e.update(status=status, critical=critical,
                             detail=detail, at=self._now())
                    return dict(e)
            e = {"component": component, "status": status,
                 "critical": bool(critical), "detail": detail,
                 "at": self._now()}
            self._entries.append(e)
            return dict(e)

    def ready(self):
        """All critical components ok-or-degraded; none failed."""
        with self._lock:
            return all(
                e["status"] in ("ok", "degraded")
                for e in self._entries if e["critical"]) and \
                not any(e["status"] == "failed" and e["critical"]
                        for e in self._entries)

    def failed(self, include_optional=True):
        with self._lock:
            return [e["component"] for e in self._entries
                    if e["status"] == "failed" and
                    (include_optional or e["critical"])]

    def degraded(self, include_optional=True):
        with self._lock:
            return [e["component"] for e in self._entries
                    if e["status"] == "degraded" and
                    (include_optional or e["critical"])]

    def report(self):
        with self._lock:
            entries = [dict(e) for e in self._entries]
        return {"ready": self.ready(),
                "components": entries,
                "failed": self.failed(),
                "degraded": self.degraded(),
                "at": self._now()}
