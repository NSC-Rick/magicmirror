import json
import uuid
from datetime import datetime, timezone

from ..extensions import db


def utcnow():
    return datetime.now(timezone.utc)


class Experience(db.Model):
    __tablename__ = "experiences"

    id = db.Column(db.String(36), primary_key=True, default=lambda: uuid.uuid4().hex)
    name = db.Column(db.String(160), nullable=False)
    description = db.Column(db.Text, default="")
    character_id = db.Column(db.String(64), db.ForeignKey("characters.id"), nullable=True)
    created_at = db.Column(db.DateTime, default=utcnow)
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow)

    steps = db.relationship(
        "ExperienceStep",
        backref="experience",
        lazy=True,
        order_by="ExperienceStep.order_index",
        cascade="all, delete-orphan",
    )

    def to_dict(self, include_steps=True):
        d = {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "character_id": self.character_id,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }
        if include_steps:
            d["steps"] = [s.to_dict() for s in self.steps]
        return d


class ExperienceStep(db.Model):
    __tablename__ = "experience_steps"

    id = db.Column(db.String(36), primary_key=True, default=lambda: uuid.uuid4().hex)
    experience_id = db.Column(
        db.String(36), db.ForeignKey("experiences.id"), nullable=False
    )
    order_index = db.Column(db.Integer, nullable=False, default=0)
    action = db.Column(db.String(32), nullable=False)
    params = db.Column(db.Text, default="{}")  # JSON object

    @property
    def params_dict(self):
        try:
            return json.loads(self.params or "{}")
        except (ValueError, TypeError):
            return {}

    @params_dict.setter
    def params_dict(self, value):
        self.params = json.dumps(value or {})

    def to_dict(self):
        return {
            "id": self.id,
            "order_index": self.order_index,
            "action": self.action,
            "params": self.params_dict,
        }
