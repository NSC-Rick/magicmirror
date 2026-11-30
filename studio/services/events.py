"""Structured event logging for Studio.

Never log credentials: callers pass only non-sensitive context in `data`.
"""

import json

from ..extensions import db
from ..models import EventLog


def log_event(event_type, message="", severity="info", source="studio",
              device_id=None, correlation_id=None, data=None):
    entry = EventLog(
        event_type=event_type,
        message=message,
        severity=severity,
        source=source,
        device_id=device_id,
        correlation_id=correlation_id,
        data=json.dumps(data or {}),
    )
    db.session.add(entry)
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
    return entry
