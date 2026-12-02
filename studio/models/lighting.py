"""Lighting Lab models — zones, virtual segments, presets, scenes and
character lighting profiles. Additive tables; lighting definitions are
hardware-agnostic (controller assignment/protocol deferred to Phase 3)."""
import json
import uuid
from datetime import datetime, timezone

from ..extensions import db


def _id():
    return uuid.uuid4().hex


def utcnow():
    return datetime.now(timezone.utc)


class _JsonMixin:
    @staticmethod
    def _loads(text, default):
        try:
            return json.loads(text or "") or default
        except (ValueError, TypeError):
            return default


class LightingZone(_JsonMixin, db.Model):
    """A physical lighting zone (e.g. perimeter strip, behind-glass stars).
    Layout + pixel count are editable; hardware binding is a future field."""
    __tablename__ = "lighting_zones"

    id = db.Column(db.String(36), primary_key=True, default=_id)
    name = db.Column(db.String(120), nullable=False)
    description = db.Column(db.Text, default="")
    enabled = db.Column(db.Boolean, default=True)
    layout = db.Column(db.String(20), default="perimeter")
    led_count = db.Column(db.Integer, default=60)
    color_mode = db.Column(db.String(8), default="rgb")   # rgb|rgbw|mono
    addressable = db.Column(db.Boolean, default=True)
    max_brightness = db.Column(db.Integer, default=100)   # percent cap
    default_brightness = db.Column(db.Integer, default=60)
    default_color = db.Column(db.String(8), default="#FFFFFF")
    pixel_order = db.Column(db.String(16), default="sequential")
    start_position = db.Column(db.String(16), default="top-left")
    direction = db.Column(db.String(8), default="cw")     # cw|ccw
    capabilities = db.Column(db.Text, default="[]")       # JSON effect ids
    controller_id = db.Column(db.String(64), default="")  # future binding
    order_index = db.Column(db.Integer, default=0)
    positions = db.Column(db.Text, default="")            # JSON scatter pts
    created_at = db.Column(db.DateTime, default=utcnow)
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow)

    segments = db.relationship("LightingSegment", backref="zone",
                               lazy=True, cascade="all, delete-orphan")

    @property
    def capabilities_list(self):
        return self._loads(self.capabilities, [])

    @capabilities_list.setter
    def capabilities_list(self, v):
        self.capabilities = json.dumps(v or [])

    @property
    def positions_list(self):
        """Manual scatter LED positions [[x,y],...] normalized 0-1."""
        return self._loads(self.positions, [])

    @positions_list.setter
    def positions_list(self, v):
        self.positions = json.dumps(v or [])

    def to_dict(self):
        return {
            "id": self.id, "name": self.name,
            "description": self.description, "enabled": self.enabled,
            "layout": self.layout, "led_count": self.led_count,
            "color_mode": self.color_mode, "addressable": self.addressable,
            "max_brightness": self.max_brightness,
            "default_brightness": self.default_brightness,
            "default_color": self.default_color,
            "pixel_order": self.pixel_order,
            "start_position": self.start_position,
            "direction": self.direction,
            "capabilities": self.capabilities_list,
            "controller_id": self.controller_id,
            "order_index": self.order_index,
            "positions": self.positions_list,
            "created_at": self.created_at.isoformat() if self.created_at
            else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at
            else None,
        }


class LightingSegment(_JsonMixin, db.Model):
    """Virtual segment inside an addressable zone — references a pixel
    range (or, for groups, a list of member segment ids)."""
    __tablename__ = "lighting_segments"

    id = db.Column(db.String(36), primary_key=True, default=_id)
    zone_id = db.Column(db.String(36), db.ForeignKey("lighting_zones.id"),
                        nullable=False)
    name = db.Column(db.String(120), nullable=False)
    enabled = db.Column(db.Boolean, default=True)
    start = db.Column(db.Integer, default=0)
    end = db.Column(db.Integer, default=0)          # inclusive pixel index
    direction = db.Column(db.String(10), default="forward")
    pixels = db.Column(db.Text, default="")          # JSON custom pixel list
    members = db.Column(db.Text, default="")         # JSON segment-id group
    order_index = db.Column(db.Integer, default=0)

    @property
    def pixel_list(self):
        return self._loads(self.pixels, [])

    @pixel_list.setter
    def pixel_list(self, v):
        self.pixels = json.dumps(v or [])

    @property
    def member_list(self):
        return self._loads(self.members, [])

    @member_list.setter
    def member_list(self, v):
        self.members = json.dumps(v or [])

    @property
    def is_group(self):
        return bool(self.member_list)

    def pixel_indexes(self, zone=None, siblings=None):
        """Resolved physical pixel indexes — groups recurse into members."""
        if self.member_list and siblings:
            out = []
            for s in siblings:
                if s.id in self.member_list:
                    out += s.pixel_indexes(zone)
            return out
        if self.pixel_list:
            return list(self.pixel_list)
        lo, hi = sorted((self.start, self.end))
        return list(range(lo, hi + 1))

    def to_dict(self):
        return {
            "id": self.id, "zone_id": self.zone_id, "name": self.name,
            "enabled": self.enabled, "start": self.start, "end": self.end,
            "direction": self.direction, "pixels": self.pixel_list,
            "members": self.member_list, "is_group": self.is_group,
            "order_index": self.order_index,
        }


class LightingPreset(_JsonMixin, db.Model):
    """Reusable effect configuration targeting a zone or segment."""
    __tablename__ = "lighting_presets"

    id = db.Column(db.String(36), primary_key=True, default=_id)
    name = db.Column(db.String(160), nullable=False)
    description = db.Column(db.Text, default="")
    effect_type = db.Column(db.String(40), nullable=False)
    target_kind = db.Column(db.String(10), default="zone")  # zone|segment
    target_id = db.Column(db.String(36), default="")
    params = db.Column(db.Text, default="{}")
    transition_ms = db.Column(db.Integer, default=0)
    character_id = db.Column(db.String(64), default="")
    tags = db.Column(db.Text, default="[]")
    enabled = db.Column(db.Boolean, default=True)
    config_version = db.Column(db.Integer, default=1)
    created_at = db.Column(db.DateTime, default=utcnow)
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow)

    @property
    def params_dict(self):
        return self._loads(self.params, {})

    @params_dict.setter
    def params_dict(self, v):
        self.params = json.dumps(v or {})

    @property
    def tags_list(self):
        return self._loads(self.tags, [])

    @tags_list.setter
    def tags_list(self, v):
        self.tags = json.dumps(v or [])

    def to_dict(self):
        return {
            "id": self.id, "name": self.name,
            "description": self.description, "effect_type": self.effect_type,
            "target_kind": self.target_kind, "target_id": self.target_id,
            "params": self.params_dict, "transition_ms": self.transition_ms,
            "character_id": self.character_id, "tags": self.tags_list,
            "enabled": self.enabled, "config_version": self.config_version,
            "created_at": self.created_at.isoformat() if self.created_at
            else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at
            else None,
        }


class LightingScene(_JsonMixin, db.Model):
    """Coordinated multi-effect scene. `components` is an ordered JSON list:
    {preset_id?, effect_type, target_kind, target_id, params,
     delay_ms, duration_ms, transition_ms, repeat} — structured to grow
    into the Phase-2 choreography timeline."""
    __tablename__ = "lighting_scenes"

    id = db.Column(db.String(36), primary_key=True, default=_id)
    name = db.Column(db.String(160), nullable=False)
    description = db.Column(db.Text, default="")
    character_id = db.Column(db.String(64), default="")
    enabled = db.Column(db.Boolean, default=True)
    completion = db.Column(db.String(12), default="hold")  # hold|blackout|stop
    repeat = db.Column(db.Boolean, default=False)
    components = db.Column(db.Text, default="[]")
    tags = db.Column(db.Text, default="[]")
    config_version = db.Column(db.Integer, default=1)
    created_at = db.Column(db.DateTime, default=utcnow)
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow)

    @property
    def components_list(self):
        return self._loads(self.components, [])

    @components_list.setter
    def components_list(self, v):
        self.components = json.dumps(v or [])

    @property
    def tags_list(self):
        return self._loads(self.tags, [])

    @tags_list.setter
    def tags_list(self, v):
        self.tags = json.dumps(v or [])

    def to_dict(self):
        return {
            "id": self.id, "name": self.name,
            "description": self.description,
            "character_id": self.character_id, "enabled": self.enabled,
            "completion": self.completion, "repeat": self.repeat,
            "components": self.components_list, "tags": self.tags_list,
            "config_version": self.config_version,
            "created_at": self.created_at.isoformat() if self.created_at
            else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at
            else None,
        }


class CharacterLightingProfile(_JsonMixin, db.Model):
    """Per-character lighting identity — palette + default scenes."""
    __tablename__ = "character_lighting_profiles"

    character_id = db.Column(db.String(64), db.ForeignKey("characters.id"),
                             primary_key=True)
    primary_color = db.Column(db.String(8), default="#FFFFFF")
    secondary_color = db.Column(db.String(8), default="#888888")
    accent_colors = db.Column(db.Text, default="[]")
    default_brightness = db.Column(db.Integer, default=60)
    palette = db.Column(db.Text, default="[]")
    default_scene_id = db.Column(db.String(36), default="")
    idle_scene_id = db.Column(db.String(36), default="")
    departure_behavior = db.Column(db.String(20), default="fade_out")
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow)

    @property
    def accent_list(self):
        return self._loads(self.accent_colors, [])

    @accent_list.setter
    def accent_list(self, v):
        self.accent_colors = json.dumps(v or [])

    @property
    def palette_list(self):
        return self._loads(self.palette, [])

    @palette_list.setter
    def palette_list(self, v):
        self.palette = json.dumps(v or [])

    def to_dict(self):
        return {
            "character_id": self.character_id,
            "primary_color": self.primary_color,
            "secondary_color": self.secondary_color,
            "accent_colors": self.accent_list,
            "default_brightness": self.default_brightness,
            "palette": self.palette_list,
            "default_scene_id": self.default_scene_id,
            "idle_scene_id": self.idle_scene_id,
            "departure_behavior": self.departure_behavior,
        }
