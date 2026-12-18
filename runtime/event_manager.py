"""Runtime event log — in-memory ring buffer + optional file append.

Every entry carries a UTC timestamp, a process-monotonic timestamp and a
process-wide sequence number — the unified execution journal's ordering
and elapsed-time anchors. Listeners (execution recorder) are invoked
AFTER the lock is released; they must be O(1) and non-blocking — this
log is called from producer threads (media drain, audio pump, mic
capture, director ingest) that can never wait on diagnostics.

Never log secrets: this module is only called with operational context.
"""

import json
import logging
from logging.handlers import RotatingFileHandler
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path


class EventManager:
    def __init__(self, log_file=None, capacity=1000,
                 max_bytes=0, backup_count=0):
        self._events = []
        self._lock = threading.Lock()
        self._capacity = capacity
        self._seq = 0
        self._listeners = []
        self._log_file = Path(log_file) if log_file else None
        self._handler = None
        if self._log_file:
            self._log_file.parent.mkdir(parents=True, exist_ok=True)
            if max_bytes and backup_count:
                # Bounded retention via RotatingFileHandler — the
                # append-per-event writer below previously let
                # runtime.log grow without limit (671MB in production).
                h = RotatingFileHandler(
                    self._log_file, maxBytes=int(max_bytes),
                    backupCount=int(backup_count))
                h.setFormatter(logging.Formatter("%(message)s"))
                self._handler = h

    def add_listener(self, fn):
        """fn(entry) called synchronously per logged event, outside the
        ring lock. Contract: bounded O(1) work, never blocks, never
        raises (exceptions are swallowed to protect producers)."""
        with self._lock:
            self._listeners.append(fn)

    def remove_listener(self, fn):
        with self._lock:
            if fn in self._listeners:
                self._listeners.remove(fn)

    def log(self, event_type, message="", severity="info", source="runtime",
            device_id=None, correlation_id=None, data=None):
        entry = {
            "seq": self._seq,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "t_mono": time.monotonic(),
            "severity": severity,
            "source": source,
            "device_id": device_id,
            "event_type": event_type,
            "message": message,
            "correlation_id": correlation_id or uuid.uuid4().hex[:12],
            "data": data or {},
        }
        with self._lock:
            self._seq += 1
            self._events.append(entry)
            self._events = self._events[-self._capacity:]
            listeners = list(self._listeners)
        for fn in listeners:
            try:
                fn(entry)
            except Exception:
                pass
        if self._handler:
            try:
                rec = logging.LogRecord(
                    "mm.events", logging.INFO, "", 0,
                    json.dumps(entry), None, None)
                self._handler.emit(rec)
            except Exception:
                pass
        elif self._log_file:
            try:
                with open(self._log_file, "a") as f:
                    f.write(json.dumps(entry) + "\n")
            except OSError:
                pass
        return entry

    def list(self, limit=100):
        with self._lock:
            return list(self._events[-limit:])

    def since(self, t_mono):
        """Entries at or after a monotonic timestamp — the recorder's
        pre/post context window source."""
        with self._lock:
            return [e for e in self._events
                    if e.get("t_mono", 0) >= t_mono]
