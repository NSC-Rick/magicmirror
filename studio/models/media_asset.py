import json
import uuid
from datetime import datetime, timezone

from ..extensions import db


def utcnow():
    return datetime.now(timezone.utc)


class MediaAsset(db.Model):
    __tablename__ = "media_assets"

    id = db.Column(db.String(36), primary_key=True, default=lambda: uuid.uuid4().hex)
    character_id = db.Column(db.String(64), db.ForeignKey("characters.id"), nullable=True)
    name = db.Column(db.String(200), nullable=False)
    description = db.Column(db.Text, default="")
    asset_type = db.Column(db.String(32), nullable=False)
    category = db.Column(db.String(40), default="")
    tags = db.Column(db.Text, default="[]")  # JSON list
    original_filename = db.Column(db.String(300), default="")
    file_ext = db.Column(db.String(12), default="")
    mime_type = db.Column(db.String(120), default="")
    file_size = db.Column(db.Integer, default=0)
    duration_sec = db.Column(db.Float, nullable=True)
    width = db.Column(db.Integer, nullable=True)
    height = db.Column(db.Integer, nullable=True)
    orientation = db.Column(db.String(16), default="")
    codec = db.Column(db.String(40), default="")         # Sprint 2
    audio_codec = db.Column(db.String(40), default="")   # Sprint 2
    frame_rate = db.Column(db.Float, nullable=True)      # Sprint 2
    aspect_ratio = db.Column(db.String(16), default="")  # Sprint 2
    has_audio = db.Column(db.Boolean, default=False)
    loop_eligible = db.Column(db.Boolean, default=True)
    # Sprint 5 — audio-specific metadata
    sample_rate = db.Column(db.Integer, nullable=True)
    channels = db.Column(db.Integer, nullable=True)
    audio_bus = db.Column(db.String(24), default="")      # suggested bus
    default_gain = db.Column(db.Integer, default=100)     # cue gain %
    is_dialogue = db.Column(db.Boolean, default=False)    # duck trigger
    enabled = db.Column(db.Boolean, default=True)
    sync_state = db.Column(db.String(20), default="local")
    version = db.Column(db.Integer, default=1)
    revision_history = db.Column(db.Text, default="[]")  # prior revisions
    uploaded_at = db.Column(db.DateTime, default=utcnow)
    storage_path = db.Column(db.String(512), default="")
    checksum_sha256 = db.Column(db.String(64), default="")

    @property
    def tags_list(self):
        try:
            return json.loads(self.tags or "[]")
        except (ValueError, TypeError):
            return []

    @tags_list.setter
    def tags_list(self, value):
        self.tags = json.dumps(value or [])

    @property
    def revisions(self):
        try:
            return json.loads(self.revision_history or "[]")
        except (ValueError, TypeError):
            return []

    def to_dict(self):
        return {
            "id": self.id,
            "character_id": self.character_id,
            "name": self.name,
            "description": self.description,
            "asset_type": self.asset_type,
            "category": self.category,
            "tags": self.tags_list,
            "original_filename": self.original_filename,
            "file_ext": self.file_ext,
            "mime_type": self.mime_type,
            "file_size": self.file_size,
            "duration_sec": self.duration_sec,
            "width": self.width,
            "height": self.height,
            "orientation": self.orientation,
            "codec": self.codec,
            "audio_codec": self.audio_codec,
            "frame_rate": self.frame_rate,
            "aspect_ratio": self.aspect_ratio,
            "has_audio": self.has_audio,
            "loop_eligible": self.loop_eligible,
            "sample_rate": self.sample_rate,
            "channels": self.channels,
            "audio_bus": self.audio_bus or "",
            "default_gain": self.default_gain
            if self.default_gain is not None else 100,
            "is_dialogue": bool(self.is_dialogue),
            "enabled": self.enabled,
            "sync_state": self.sync_state or "local",
            "version": self.version,
            "revisions": self.revisions,
            "uploaded_at": self.uploaded_at.isoformat() if self.uploaded_at else None,
            "checksum_sha256": self.checksum_sha256,
            "preview_url": f"/media/file/{self.id}",
        }
