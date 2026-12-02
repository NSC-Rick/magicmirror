import json
import uuid
from datetime import datetime, timezone

from ..extensions import db


def utcnow():
    return datetime.now(timezone.utc)


class Device(db.Model):
    __tablename__ = "devices"

    id = db.Column(db.String(36), primary_key=True, default=lambda: uuid.uuid4().hex)
    name = db.Column(db.String(120), nullable=False)
    host = db.Column(db.String(255), default="")
    port = db.Column(db.Integer, default=8080)
    api_token = db.Column(db.String(255), default="")
    mode = db.Column(db.String(16), default="simulated")  # live | simulated
    hardware_description = db.Column(db.String(300), default="")
    runtime_version = db.Column(db.String(40), default="")
    orientation = db.Column(db.String(16), default="landscape")
    audio_output = db.Column(db.String(120), default="")
    active_character_id = db.Column(db.String(64), nullable=True)
    status = db.Column(db.String(20), default="unknown")  # online|offline|unknown
    # -- Sprint 3: generalized device registry (runtime | esp32) ----------
    device_type = db.Column(db.String(20), default="runtime")
    hardware_platform = db.Column(db.String(40), default="")
    firmware_version = db.Column(db.String(40), default="")
    api_version = db.Column(db.String(16), default="")
    commissioning_status = db.Column(db.String(20), default="uncommissioned")
    config_state = db.Column(db.String(20), default="local")  # local|pending|synced|mismatch|failed
    config_revision = db.Column(db.Integer, default=0)
    outputs = db.Column(db.Text, default="[]")   # JSON output configs
    zone_map = db.Column(db.Text, default="[]")  # JSON zone->output mappings
    notes = db.Column(db.Text, default="")
    checklist = db.Column(db.Text, default="{}")  # commissioning results
    last_seen_at = db.Column(db.DateTime, nullable=True)
    capabilities = db.Column(db.Text, default="{}")  # JSON object
    display_config = db.Column(db.Text, default="{}")  # JSON object (Sprint 2)
    created_at = db.Column(db.DateTime, default=utcnow)

    @property
    def display_config_dict(self):
        try:
            return json.loads(self.display_config or "{}")
        except (ValueError, TypeError):
            return {}

    @display_config_dict.setter
    def display_config_dict(self, value):
        self.display_config = json.dumps(value or {})

    @property
    def checklist_dict(self):
        try:
            return json.loads(self.checklist or "{}")
        except (ValueError, TypeError):
            return {}

    @checklist_dict.setter
    def checklist_dict(self, v):
        self.checklist = json.dumps(v or {})

    @property
    def outputs_list(self):
        try:
            return json.loads(self.outputs or "[]")
        except (ValueError, TypeError):
            return []

    @outputs_list.setter
    def outputs_list(self, v):
        self.outputs = json.dumps(v or [])

    @property
    def zone_map_list(self):
        try:
            return json.loads(self.zone_map or "[]")
        except (ValueError, TypeError):
            return []

    @zone_map_list.setter
    def zone_map_list(self, v):
        self.zone_map = json.dumps(v or [])

    @property
    def capabilities_dict(self):
        try:
            return json.loads(self.capabilities or "{}")
        except (ValueError, TypeError):
            return {}

    @capabilities_dict.setter
    def capabilities_dict(self, value):
        self.capabilities = json.dumps(value or {})

    @property
    def base_url(self):
        return f"http://{self.host}:{self.port}"

    def to_dict(self, include_token=False):
        d = {
            "id": self.id,
            "name": self.name,
            "host": self.host,
            "port": self.port,
            "mode": self.mode,
            "hardware_description": self.hardware_description,
            "runtime_version": self.runtime_version,
            "orientation": self.orientation,
            "audio_output": self.audio_output,
            "active_character_id": self.active_character_id,
            "status": self.status,
            "last_seen_at": self.last_seen_at.isoformat() if self.last_seen_at else None,
            "capabilities": self.capabilities_dict,
            "display_config": self.display_config_dict,
            "device_type": self.device_type or "runtime",
            "hardware_platform": self.hardware_platform,
            "firmware_version": self.firmware_version,
            "api_version": self.api_version,
            "commissioning_status": self.commissioning_status or
            "uncommissioned",
            "config_state": self.config_state or "local",
            "config_revision": self.config_revision or 0,
            "outputs": self.outputs_list,
            "zone_map": self.zone_map_list,
            "notes": self.notes,
            "checklist": self.checklist_dict,
        }
        if include_token:
            d["api_token"] = self.api_token
        return d
