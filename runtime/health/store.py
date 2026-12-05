"""HealthStore — SQLite persistence for the diagnostic engine.

Rationale for a new persistence layer: the EventManager ring buffer is
lost on restart and JSONL has no queryable structure. The SHDE needs
fault-lifecycle queries (active vs recovered), dedup across restarts
and bounded metric history — a single-file embedded DB is the lightest
thing that does all three with zero services. stdlib sqlite3, one
file, WAL-mode, bounded tables — no ORM, no migrations beyond
CREATE TABLE IF NOT EXISTS.
"""
import json
import sqlite3
import threading
import time
import uuid


_SCHEMA = """
CREATE TABLE IF NOT EXISTS health_events (
    id TEXT PRIMARY KEY,
    ts REAL NOT NULL,
    event_type TEXT NOT NULL,
    subsystem_id TEXT,
    device_id TEXT,
    severity TEXT NOT NULL,
    fault_code TEXT,
    message TEXT,
    details TEXT,
    correlation_id TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_ts ON health_events(ts);
CREATE INDEX IF NOT EXISTS idx_events_sub ON health_events(subsystem_id, ts);

CREATE TABLE IF NOT EXISTS health_faults (
    fault_key TEXT PRIMARY KEY,       -- subsystem_id:code
    subsystem_id TEXT NOT NULL,
    device_id TEXT,
    code TEXT NOT NULL,
    severity TEXT NOT NULL,
    message TEXT,
    lifecycle TEXT NOT NULL,          -- detected|confirmed|active|recovered|historical
    first_seen REAL NOT NULL,
    last_seen REAL NOT NULL,
    occurrences INTEGER NOT NULL DEFAULT 1,
    recovered_at REAL,
    details TEXT
);
CREATE INDEX IF NOT EXISTS idx_faults_lifecycle
    ON health_faults(lifecycle);

CREATE TABLE IF NOT EXISTS health_metrics (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    subsystem_id TEXT NOT NULL,
    metric TEXT NOT NULL,
    value REAL,
    unit TEXT
);
CREATE INDEX IF NOT EXISTS idx_metrics_key
    ON health_metrics(subsystem_id, metric, ts);
"""


class HealthStore:
    def __init__(self, path, event_limit=5000, metric_limit_per_key=500,
                 metric_retention_s=7 * 86400):
        self._path = str(path)
        self._event_limit = event_limit
        self._metric_limit = metric_limit_per_key
        self._metric_retention = metric_retention_s
        self._lock = threading.Lock()
        self._db = sqlite3.connect(self._path, check_same_thread=False)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(_SCHEMA)

    def close(self):
        with self._lock:
            self._db.close()

    # -- events -----------------------------------------------------------------

    def add_event(self, ev, ts=None):
        ts = ts if ts is not None else time.time()
        eid = uuid.uuid4().hex[:12]
        with self._lock:
            self._db.execute(
                "INSERT INTO health_events (id, ts, event_type,"
                " subsystem_id, device_id, severity, fault_code,"
                " message, details, correlation_id)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
                (eid, ts, ev.get("event_type"), ev.get("subsystem_id"),
                 ev.get("device_id"), ev.get("severity", "info"),
                 ev.get("fault_code"), ev.get("message", ""),
                 json.dumps(ev.get("details") or {}),
                 ev.get("correlation_id")))
            self._db.execute(
                "DELETE FROM health_events WHERE id NOT IN"
                " (SELECT id FROM health_events ORDER BY ts DESC LIMIT ?)",
                (self._event_limit,))
            self._db.commit()
        return eid

    def events(self, limit=100, subsystem_id=None, device_id=None,
               severity=None, event_type=None, since=None):
        sql = ("SELECT id, ts, event_type, subsystem_id, device_id,"
               " severity, fault_code, message, details,"
               " correlation_id FROM health_events WHERE 1=1")
        args = []
        if subsystem_id:
            sql += " AND subsystem_id = ?"
            args.append(subsystem_id)
        if device_id:
            sql += " AND device_id = ?"
            args.append(device_id)
        if severity:
            sql += " AND severity = ?"
            args.append(severity)
        if event_type:
            sql += " AND event_type = ?"
            args.append(event_type)
        if since:
            sql += " AND ts >= ?"
            args.append(since)
        sql += " ORDER BY ts DESC LIMIT ?"
        args.append(int(limit))
        with self._lock:
            rows = self._db.execute(sql, args).fetchall()
        return [{"id": r[0], "ts": r[1], "event_type": r[2],
                 "subsystem_id": r[3], "device_id": r[4],
                 "severity": r[5], "fault_code": r[6],
                 "message": r[7],
                 "details": json.loads(r[8] or "{}"),
                 "correlation_id": r[9]} for r in rows]

    # -- faults ----------------------------------------------------------------

    def upsert_fault(self, fault_key, subsystem_id, code, severity,
                     message, ts, device_id=None, details=None):
        """First sighting -> detected; engine promotes lifecycle. Returns
        (lifecycle, created)."""
        with self._lock:
            row = self._db.execute(
                "SELECT lifecycle, occurrences FROM health_faults"
                " WHERE fault_key = ?", (fault_key,)).fetchone()
            if row is None:
                self._db.execute(
                    "INSERT INTO health_faults (fault_key, subsystem_id,"
                    " device_id, code, severity, message, lifecycle,"
                    " first_seen, last_seen, occurrences, details)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (fault_key, subsystem_id, device_id, code, severity,
                     message, "detected", ts, ts, 1,
                     json.dumps(details or {})))
                self._db.commit()
                return "detected", True
            lifecycle, occ = row
            if lifecycle == "recovered":       # relapse → new fault cycle
                lifecycle = "detected"
                occ = 0
            self._db.execute(
                "UPDATE health_faults SET last_seen=?, occurrences=?,"
                " lifecycle=?, severity=?, message=?, details=?,"
                " recovered_at=NULL WHERE fault_key=?",
                (ts, occ + 1, lifecycle, severity, message,
                 json.dumps(details or {}), fault_key))
            self._db.commit()
            return lifecycle, False

    def set_fault_lifecycle(self, fault_key, lifecycle, ts):
        with self._lock:
            self._db.execute(
                "UPDATE health_faults SET lifecycle=?,"
                " recovered_at=CASE WHEN ? IN ('recovered','historical')"
                " THEN ? ELSE recovered_at END WHERE fault_key=?",
                (lifecycle, lifecycle, ts, fault_key))
            self._db.commit()

    def faults(self, lifecycle=None):
        sql = ("SELECT fault_key, subsystem_id, device_id, code,"
               " severity, message, lifecycle, first_seen, last_seen,"
               " occurrences, recovered_at, details FROM health_faults")
        args = []
        if lifecycle:
            if isinstance(lifecycle, (list, tuple)):
                sql += " WHERE lifecycle IN (%s)" % \
                    ",".join("?" * len(lifecycle))
                args += list(lifecycle)
            else:
                sql += " WHERE lifecycle = ?"
                args.append(lifecycle)
        sql += " ORDER BY last_seen DESC"
        with self._lock:
            rows = self._db.execute(sql, args).fetchall()
        return [{"fault_key": r[0], "subsystem_id": r[1],
                 "device_id": r[2], "code": r[3], "severity": r[4],
                 "message": r[5], "lifecycle": r[6], "first_seen": r[7],
                 "last_seen": r[8], "occurrences": r[9],
                 "recovered_at": r[10],
                 "details": json.loads(r[11] or "{}")}
                for r in rows]

    def fault(self, fault_key):
        rows = self.faults()
        return next((f for f in rows if f["fault_key"] == fault_key),
                    None)

    # -- metrics ---------------------------------------------------------------

    def add_metrics(self, subsystem_id, metrics, ts=None):
        """metrics: {name: metric-dict} — only supported numeric values
        are stored."""
        ts = ts if ts is not None else time.time()
        rows = [(ts, subsystem_id, name, m.get("value"), m.get("unit"))
                for name, m in metrics.items()
                if m.get("supported") and
                isinstance(m.get("value"), (int, float))]
        if not rows:
            return
        with self._lock:
            self._db.executemany(
                "INSERT INTO health_metrics (ts, subsystem_id, metric,"
                " value, unit) VALUES (?,?,?,?,?)", rows)
            self._db.execute(
                "DELETE FROM health_metrics WHERE ts < ?",
                (ts - self._metric_retention,))
            keys = {(r[1], r[2]) for r in rows}
            for sub, name in keys:
                self._db.execute(
                    "DELETE FROM health_metrics WHERE subsystem_id=?"
                    " AND metric=? AND id NOT IN (SELECT id FROM"
                    " health_metrics WHERE subsystem_id=? AND metric=?"
                    " ORDER BY ts DESC LIMIT ?)",
                    (sub, name, sub, name, self._metric_limit))
            self._db.commit()

    def metrics(self, subsystem_id, metric=None, since=None, limit=200):
        sql = ("SELECT ts, metric, value, unit FROM health_metrics"
               " WHERE subsystem_id = ?")
        args = [subsystem_id]
        if metric:
            sql += " AND metric = ?"
            args.append(metric)
        if since:
            sql += " AND ts >= ?"
            args.append(since)
        sql += " ORDER BY ts DESC LIMIT ?"
        args.append(int(limit))
        with self._lock:
            rows = self._db.execute(sql, args).fetchall()
        return [{"ts": r[0], "metric": r[1], "value": r[2], "unit": r[3]}
                for r in reversed(rows)]
