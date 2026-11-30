import json
import uuid
from datetime import datetime, timezone

from ..extensions import db


def utcnow():
    return datetime.now(timezone.utc)


class EventLog(db.Model):
    __tablename__ = "event_logs"

    id = db.Column(db.String(36), primary_key=True, default=lambda: uuid.uuid4().hex)
    timestamp = db.Column(db.DateTime, default=utcnow, index=True)
    severity = db.Column(db.String(12), default="info", index=True)
    source = db.Column(db.String(40), default="studio")  # studio|runtime|sim
    device_id = db.Column(db.String(64), nullable=True, index=True)
    event_type = db.Column(db.String(48), default="", index=True)
    message = db.Column(db.Text, default="")
    correlation_id = db.Column(db.String(40), nullable=True)
    data = db.Column(db.Text, default="{}")  # JSON object

    @property
    def data_dict(self):
        try:
            return json.loads(self.data or "{}")
        except (ValueError, TypeError):
            return {}

    def to_dict(self):
        return {
            "id": self.id,
            "timestamp": self.timestamp.isoformat() if self.timestamp else None,
            "severity": self.severity,
            "source": self.source,
            "device_id": self.device_id,
            "event_type": self.event_type,
            "message": self.message,
            "correlation_id": self.correlation_id,
            "data": self.data_dict,
        }
