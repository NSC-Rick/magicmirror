"""Runtime event log — in-memory ring buffer + optional file append.

Never log secrets: this module is only called with operational context.
"""

import json
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path


class EventManager:
    def __init__(self, log_file=None, capacity=1000):
        self._events = []
        self._lock = threading.Lock()
        self._capacity = capacity
        self._log_file = Path(log_file) if log_file else None
        if self._log_file:
            self._log_file.parent.mkdir(parents=True, exist_ok=True)

    def log(self, event_type, message="", severity="info", source="runtime",
            device_id=None, correlation_id=None, data=None):
        entry = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "severity": severity,
            "source": source,
            "device_id": device_id,
            "event_type": event_type,
            "message": message,
            "correlation_id": correlation_id or uuid.uuid4().hex[:12],
            "data": data or {},
        }
        with self._lock:
            self._events.append(entry)
            self._events = self._events[-self._capacity:]
        if self._log_file:
            try:
                with open(self._log_file, "a") as f:
                    f.write(json.dumps(entry) + "\n")
            except OSError:
                pass
        return entry

    def list(self, limit=100):
        with self._lock:
            return list(self._events[-limit:])
