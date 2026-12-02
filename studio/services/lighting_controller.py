"""Lighting controller abstraction + simulated controller (Phase 1).

Mirrors the device-adapter pattern: Lighting Lab talks to a
LightingController over typed high-level ops — never raw pixel frames.
A future ESP32 bridge implements the same ops; this simulated controller
executes them fully in-process so design, validation and diagnostics work
with no hardware attached.

Safety model:
- Emergency blackout latches: all effects/scenes cleared and the flag
  stays set until an explicit resume or a new playback command — no
  active scene silently restores light afterwards.
- Brightness is clamped per-zone max then global ceiling on every play.
- needs_pixels effects are rejected on non-addressable zones; unknown
  effects are rejected outright — never silently substituted.
- Effect periods below the flash guard are clamped up to the minimum.
"""
import time
import uuid

from shared import constants as C
from shared.schemas import ok, err


class LightingError(Exception):
    def __init__(self, message, code=C.ERR_VALIDATION):
        super().__init__(message)
        self.code = code


def _clamp(v, lo, hi):
    return max(lo, min(hi, v))


class SimulatedLightingController:
    """Phase-1 controller — fully functional, clearly labeled simulated."""

    def __init__(self):
        self.kind = "simulated"
        self.zones = {}               # zone_id -> zone dict (configured)
        self.segments = {}            # segment_id -> segment dict
        self.active = []              # [{uid, effect_type, target_kind,
        #                                target_id, params, started_at,
        #                                duration_ms, repeat, source}]
        self.scene = None             # {"id", "name", "components", started_at}
        self.blackout = False
        self.zone_brightness = {}     # zone_id -> explicit brightness
        self.zone_color = {}          # zone_id -> explicit color
        self.last_command = None      # {"op", "args", "ack", "at"}
        self.last_error = None
        self.config_version = 0

    # -- helpers -------------------------------------------------------------

    def _ack(self, op, args=None, success=True, message=""):
        self.last_command = {"op": op, "args": args or {},
                             "ack": success, "at": time.time()}
        if not success:
            self.last_error = message
        elif op in ("blackout_all", "blackout_zone", "stop_scene",
                    "play_preset", "play_scene", "stop_effect"):
            self.last_error = None

    def _zone(self, zone_id):
        z = self.zones.get(zone_id)
        if not z:
            raise LightingError(f"zone '{zone_id}' not configured",
                                C.ERR_NOT_FOUND)
        return z

    def _validate_effect(self, effect_type, params, zone=None):
        eff = C.lighting_effect(effect_type)
        if not eff:
            raise LightingError(f"unknown effect '{effect_type}'",
                                C.ERR_UNSUPPORTED)
        if zone:
            if not zone.get("enabled", True):
                raise LightingError(f"zone '{zone['id']}' is disabled")
            if eff.get("needs_pixels") and not zone.get("addressable"):
                raise LightingError(
                    f"effect '{effect_type}' requires an addressable zone",
                    C.ERR_UNSUPPORTED)
        merged = {**C.lighting_effect_param_defaults(effect_type),
                  **(params or {})}
        cap = C.LIGHTING_GLOBAL_MAX_BRIGHTNESS
        if zone:
            cap = min(cap, int(zone.get("max_brightness", cap)))
        if "brightness" in merged:
            merged["brightness"] = _clamp(
                float(merged.get("brightness", 100)), 0, cap)
        # Flash guard — minimum 100 ms period (<= 10 Hz).
        min_period = 1000 / C.LIGHTING_MAX_FLASH_HZ
        if "period_ms" in merged:
            merged["period_ms"] = max(float(merged["period_ms"]), min_period)
        return merged

    def _resolve_zone(self, target_kind, target_id):
        if target_kind == "segment":
            seg = self.segments.get(target_id)
            if not seg:
                raise LightingError(f"segment '{target_id}' not configured",
                                    C.ERR_NOT_FOUND)
            if not seg.get("enabled", True):
                raise LightingError(f"segment '{seg['name']}' is disabled")
            return self._zone(seg["zone_id"])
        return self._zone(target_id)

    def _activate(self, effect_type, target_kind, target_id, params,
                  duration_ms=0, repeat=False, source="manual"):
        zone = self._resolve_zone(target_kind, target_id)
        merged = self._validate_effect(effect_type, params, zone)
        entry = {"uid": uuid.uuid4().hex[:8], "effect_type": effect_type,
                 "target_kind": target_kind, "target_id": target_id,
                 "zone_id": zone["id"], "params": merged,
                 "started_at": time.time(),
                 "duration_ms": int(duration_ms or merged.get("duration_ms", 0)),
                 "repeat": bool(repeat), "source": source}
        self.active.append(entry)
        return entry

    # -- contract ops ----------------------------------------------------------

    def status(self):
        self._ack("status")
        return ok({"controller": "simulated", "connected": True,
                   "api_version": C.LIGHTING_API_VERSION,
                   "blackout": self.blackout,
                   "zones_configured": len(self.zones),
                   "active_effects": len(self.active),
                   "active_scene": (self.scene or {}).get("name"),
                   "last_command": self.last_command,
                   "last_error": self.last_error})

    def capabilities(self):
        self._ack("capabilities")
        return ok({"controller": "simulated", "simulated": True,
                   "api_version": C.LIGHTING_API_VERSION,
                   "ops": list(C.LIGHTING_CONTROLLER_OPS),
                   "effects": {k: {"label": v["label"], "group": v["group"],
                                   "needs_pixels": v["needs_pixels"],
                                   "params": v["params"]}
                               for k, v in C.LIGHTING_EFFECTS.items()},
                   "groups": C.LIGHTING_EFFECT_GROUPS,
                   "layouts": C.LIGHTING_ZONE_LAYOUTS,
                   "color_modes": C.LIGHTING_COLOR_MODES,
                   "directions": C.LIGHTING_DIRECTIONS,
                   "completion": C.LIGHTING_COMPLETION,
                   "max_brightness": C.LIGHTING_GLOBAL_MAX_BRIGHTNESS,
                   "max_flash_hz": C.LIGHTING_MAX_FLASH_HZ})

    def configure_zones(self, zones, segments=None):
        self.zones = {z["id"]: dict(z) for z in zones if z.get("enabled", True)}
        self.segments = {s["id"]: dict(s)
                         for s in (segments or []) if s.get("enabled", True)}
        self.config_version += 1
        # Drop active effects whose targets vanished after reconfigure.
        self.active = [a for a in self.active
                       if (a["target_kind"] == "zone"
                           and a["target_id"] in self.zones)
                       or (a["target_kind"] == "segment"
                           and a["target_id"] in self.segments)]
        self._ack("configure_zones", {"zones": len(self.zones)})
        return ok({"zones": len(self.zones), "segments": len(self.segments),
                   "config_version": self.config_version})

    def load_preset(self, preset):
        """Validate-only path — checks the preset against zone capabilities
        without activating it."""
        zone = self._resolve_zone(preset.get("target_kind", "zone"),
                                  preset.get("target_id", ""))
        merged = self._validate_effect(preset.get("effect_type"),
                                       preset.get("params"), zone)
        self._ack("load_preset", {"preset": preset.get("id")})
        return ok({"valid": True, "params": merged, "zone_id": zone["id"]})

    def play_preset(self, preset):
        self.blackout = False  # explicit new playback clears the latch
        entry = self._activate(preset.get("effect_type"),
                               preset.get("target_kind", "zone"),
                               preset.get("target_id", ""),
                               preset.get("params"),
                               source=f"preset:{preset.get('id', 'ad-hoc')}")
        self._ack("play_preset", {"preset": preset.get("id")})
        return ok({"playing": preset.get("name", ""), "active": entry})

    def load_scene(self, scene):
        """Validate all components (targets + effects) without playing."""
        errors = []
        for i, comp in enumerate(scene.get("components", [])):
            try:
                self._resolve_zone(comp.get("target_kind", "zone"),
                                   comp.get("target_id", ""))
                zone = self._resolve_zone(comp.get("target_kind", "zone"),
                                          comp.get("target_id", ""))
                self._validate_effect(comp.get("effect_type"),
                                      comp.get("params"), zone)
            except LightingError as e:
                errors.append(f"component {i}: {e}")
        self._ack("load_scene", {"scene": scene.get("id")},
                  success=not errors, message="; ".join(errors))
        if errors:
            return err(C.ERR_VALIDATION, "; ".join(errors))
        return ok({"valid": True,
                   "components": len(scene.get("components", []))})

    def play_scene(self, scene):
        self.blackout = False
        check = self.load_scene(scene)
        if check.get("ok") is False:
            return check
        self.active = [a for a in self.active
                       if a.get("source") == "manual"]  # scene replaces scene-fx
        activated = []
        for comp in scene.get("components", []):
            activated.append(self._activate(
                comp.get("effect_type"), comp.get("target_kind", "zone"),
                comp.get("target_id", ""), comp.get("params"),
                duration_ms=comp.get("duration_ms", 0),
                repeat=comp.get("repeat", False),
                source=f"scene:{scene.get('id', 'ad-hoc')}"))
        self.scene = {"id": scene.get("id"), "name": scene.get("name"),
                      "repeat": scene.get("repeat", False),
                      "completion": scene.get("completion", "hold"),
                      "started_at": time.time(),
                      "components": len(activated)}
        self._ack("play_scene", {"scene": scene.get("id")})
        return ok({"scene": scene.get("name"), "activated": activated})

    def stop_effect(self, uid=None, zone_id=None):
        before = len(self.active)
        self.active = [a for a in self.active
                       if not (uid and a["uid"] == uid)
                       and not (zone_id and a["zone_id"] == zone_id)]
        self._ack("stop_effect", {"removed": before - len(self.active)})
        return ok({"removed": before - len(self.active)})

    def stop_scene(self):
        self.active = [a for a in self.active
                       if not str(a.get("source", "")).startswith("scene:")]
        self.scene = None
        self._ack("stop_scene")
        return ok({"stopped": True})

    def set_brightness(self, zone_id, brightness):
        zone = self._zone(zone_id)
        cap = min(int(zone.get("max_brightness", 100)),
                  C.LIGHTING_GLOBAL_MAX_BRIGHTNESS)
        self.zone_brightness[zone_id] = _clamp(int(brightness), 0, cap)
        self._ack("set_brightness", {"zone": zone_id})
        return ok({"zone_id": zone_id,
                   "brightness": self.zone_brightness[zone_id]})

    def set_color(self, zone_id, color):
        self._zone(zone_id)
        self.zone_color[zone_id] = color
        self._ack("set_color", {"zone": zone_id})
        return ok({"zone_id": zone_id, "color": color})

    def blackout_zone(self, zone_id):
        self._zone(zone_id)
        self.active = [a for a in self.active if a["zone_id"] != zone_id]
        self.zone_brightness[zone_id] = 0
        self._ack("blackout_zone", {"zone": zone_id})
        return ok({"zone_id": zone_id, "blackout": True})

    def blackout_all(self):
        """Emergency blackout — latches; nothing auto-restores."""
        self.active = []
        self.scene = None
        self.zone_brightness = {z: 0 for z in self.zones}
        self.blackout = True
        self._ack("blackout_all")
        return ok({"blackout": True, "latched": True})

    def resume(self):
        """Explicit unlatch — lights stay off until new playback."""
        self.blackout = False
        self._ack("resume")
        return ok({"blackout": False})

    def active_state(self):
        return ok({"blackout": self.blackout,
                   "scene": self.scene,
                   "effects": list(self.active),
                   "zone_brightness": dict(self.zone_brightness),
                   "zone_color": dict(self.zone_color)})

    def diagnostics(self):
        return ok({"controller": "simulated", "simulated": True,
                   "connected": True,
                   "api_version": C.LIGHTING_API_VERSION,
                   "zones": [z["id"] for z in self.zones.values()],
                   "led_counts": {z["id"]: z.get("led_count")
                                  for z in self.zones.values()},
                   "blackout": self.blackout,
                   "active_scene": self.scene,
                   "active_effects": len(self.active),
                   "zone_brightness": dict(self.zone_brightness),
                   "capabilities": list(C.LIGHTING_CONTROLLER_OPS),
                   "last_command": self.last_command,
                   "last_error": self.last_error,
                   "config_version": self.config_version})


_controller = None


def get_lighting_controller():
    """Session-singleton simulated controller — Phase 1 has exactly one."""
    global _controller
    if _controller is None:
        _controller = SimulatedLightingController()
    return _controller
