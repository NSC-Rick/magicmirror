import json
from datetime import datetime, timezone

from ..extensions import db


def utcnow():
    return datetime.now(timezone.utc)


class Character(db.Model):
    __tablename__ = "characters"

    id = db.Column(db.String(64), primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    title = db.Column(db.String(160), default="")
    character_type = db.Column(db.String(80), default="")
    description = db.Column(db.Text, default="")
    personality = db.Column(db.Text, default="")
    backstory = db.Column(db.Text, default="")
    appearance = db.Column(db.Text, default="")
    purpose = db.Column(db.Text, default="")
    signature_color = db.Column(db.String(32), default="#8b5cf6")
    voice_provider = db.Column(db.String(80), default="")
    voice_id = db.Column(db.String(160), default="")
    rendering_mode = db.Column(db.String(40), default="prerecorded")
    capabilities = db.Column(db.Text, default="[]")  # JSON list
    portrait_path = db.Column(db.String(512), default="")
    reference_sheet_path = db.Column(db.String(512), default="")
    status = db.Column(db.String(20), default="active")  # active | archived
    created_at = db.Column(db.DateTime, default=utcnow)
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow)

    media_assets = db.relationship("MediaAsset", backref="character", lazy=True)
    responses = db.relationship("CharacterResponse", backref="character", lazy=True)

    @property
    def capabilities_list(self):
        try:
            return json.loads(self.capabilities or "[]")
        except (ValueError, TypeError):
            return []

    @capabilities_list.setter
    def capabilities_list(self, value):
        self.capabilities = json.dumps(value or [])

    def to_dict(self):
        return {
            "id": self.id,
            "name": self.name,
            "title": self.title,
            "character_type": self.character_type,
            "description": self.description,
            "personality": self.personality,
            "backstory": self.backstory,
            "appearance": self.appearance,
            "purpose": self.purpose,
            "signature_color": self.signature_color,
            "voice_provider": self.voice_provider,
            "voice_id": self.voice_id,
            "rendering_mode": self.rendering_mode,
            "capabilities": self.capabilities_list,
            "portrait_path": self.portrait_path,
            "reference_sheet_path": self.reference_sheet_path,
            "status": self.status,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }
