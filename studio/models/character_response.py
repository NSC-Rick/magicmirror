import uuid
from datetime import datetime, timezone

from ..extensions import db


def utcnow():
    return datetime.now(timezone.utc)


class CharacterResponse(db.Model):
    """A categorized character response definition.

    Response *definitions* (text + category + selection policy) are stored
    separately from the media assets that implement them, so selection logic
    (randomized / contextual / avoid-recent) can evolve independently.
    """

    __tablename__ = "character_responses"

    id = db.Column(db.String(36), primary_key=True, default=lambda: uuid.uuid4().hex)
    character_id = db.Column(
        db.String(64), db.ForeignKey("characters.id"), nullable=False
    )
    category = db.Column(db.String(40), nullable=False)
    text = db.Column(db.Text, default="")
    media_asset_id = db.Column(
        db.String(36), db.ForeignKey("media_assets.id"), nullable=True
    )
    enabled = db.Column(db.Boolean, default=True)
    weight = db.Column(db.Integer, default=1)  # selection weighting (future)
    created_at = db.Column(db.DateTime, default=utcnow)

    media_asset = db.relationship("MediaAsset", lazy=True)

    def to_dict(self):
        return {
            "id": self.id,
            "character_id": self.character_id,
            "category": self.category,
            "text": self.text,
            "media_asset_id": self.media_asset_id,
            "enabled": self.enabled,
            "weight": self.weight,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }
