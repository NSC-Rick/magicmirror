import uuid

from ..extensions import db


class AudioPreset(db.Model):
    """Reusable acoustic preset — named bundle of bus levels, ducking
    policy and optional group definitions, referenced by cues and
    character acoustic profiles. Studio-side; synced to the runtime as
    `audio_presets` when an experience deploys."""

    __tablename__ = "audio_presets"

    id = db.Column(db.String(36), primary_key=True,
                   default=lambda: uuid.uuid4().hex)
    name = db.Column(db.String(120), nullable=False, unique=True)
    description = db.Column(db.Text, default="")
    definition = db.Column(db.Text, default="{}")  # JSON: buses/ducking/groups

    @property
    def definition_dict(self):
        import json
        try:
            return json.loads(self.definition or "{}")
        except (ValueError, TypeError):
            return {}

    @definition_dict.setter
    def definition_dict(self, value):
        import json
        self.definition = json.dumps(value or {})

    def to_dict(self):
        return {"id": self.id, "name": self.name,
                "description": self.description or "",
                "definition": self.definition_dict}
