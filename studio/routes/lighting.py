"""Lighting Lab routes — zones, segments, presets, scenes, character
profiles, playback control and diagnostics over the simulated controller."""
import json
import uuid

from flask import Blueprint, jsonify, render_template, request

from ..extensions import db
from ..models import (Character, CharacterLightingProfile, LightingPreset,
                      LightingScene, LightingSegment, LightingZone)
from ..services.lighting_controller import (LightingError,
                                            get_lighting_controller)
from shared import constants as C
from shared.schemas import ok, err


bp = Blueprint("lighting", __name__)


# -- helpers -------------------------------------------------------------------

def _sync_controller():
    ctrl = get_lighting_controller()
    ctrl.configure_zones(
        [z.to_dict() for z in LightingZone.query.all()],
        [s.to_dict() for s in LightingSegment.query.all()])
    return ctrl


def _v_int(p, key, lo, hi, default=None):
    v = p.get(key, default)
    try:
        return max(lo, min(hi, int(v)))
    except (TypeError, ValueError):
        return default


def _validate_zone_payload(p, partial=False):
    if "name" in p and not str(p["name"]).strip():
        return "name required"
    if p.get("layout") and p["layout"] not in C.LIGHTING_ZONE_LAYOUTS:
        return f"unknown layout '{p['layout']}'"
    if p.get("color_mode") and p["color_mode"] not in C.LIGHTING_COLOR_MODES:
        return f"unknown color_mode '{p['color_mode']}'"
    if p.get("direction") and p["direction"] not in ("cw", "ccw"):
        return "direction must be cw|ccw"
    return None


def _apply_zone(z, p):
    for f in ("name", "description", "layout", "color_mode", "pixel_order",
              "start_position", "direction", "controller_id"):
        if f in p:
            setattr(z, f, p[f])
    for f in ("enabled", "addressable"):
        if f in p:
            setattr(z, f, bool(p[f]))
    for f, hi in (("led_count", 2048), ("max_brightness", 100),
                  ("default_brightness", 100), ("order_index", 999)):
        if f in p:
            setattr(z, f, _v_int(p, f, 0 if f == "order_index" else 1, hi,
                                 getattr(z, f)))
    if "default_color" in p:
        z.default_color = p["default_color"]
    if "capabilities" in p:
        z.capabilities_list = [e for e in (p["capabilities"] or [])
                               if e in C.LIGHTING_EFFECTS]
    if "positions" in p:
        z.positions_list = p["positions"] or []


def _validate_segment_payload(p, zone):
    """Returns (error, member_ids). Pixel bounds checked against the zone."""
    n = zone.led_count
    members = p.get("members") or []
    if members:
        sibs = LightingSegment.query.filter_by(zone_id=zone.id).all()
        ids = {s.id for s in sibs}
        if any(m not in ids for m in members):
            return "group members must be segments of the same zone", members
        return None, members
    pixels = p.get("pixels") or []
    if pixels:
        bad = [i for i in pixels if not isinstance(i, int) or
               not (0 <= i < n)]
        if bad:
            return f"pixels out of range for {n}-LED zone: {bad[:4]}", members
        return None, members
    lo, hi = p.get("start"), p.get("end")
    if lo is None or hi is None:
        return "start/end required (or pixels/members)", members
    if not (0 <= int(lo) < n and 0 <= int(hi) < n):
        return f"start/end must be 0..{n - 1} for this zone", members
    return None, members


def _target_zone(target_kind, target_id):
    if target_kind == "segment":
        seg = db.session.get(LightingSegment, target_id)
        return db.session.get(LightingZone, seg.zone_id) if seg else None
    return db.session.get(LightingZone, target_id)


def _validate_preset_payload(p):
    if "effect_type" in p:
        if p["effect_type"] not in C.LIGHTING_EFFECTS:
            return f"unknown effect '{p['effect_type']}'"
    if "target_kind" in p and p["target_kind"] not in ("zone", "segment"):
        return "target_kind must be zone|segment"
    eff = p.get("effect_type")
    tk, tid = p.get("target_kind"), p.get("target_id")
    if eff and tid:
        zone = _target_zone(tk or "zone", tid)
        if zone and C.lighting_effect(eff).get("needs_pixels") \
                and not zone.addressable:
            return (f"effect '{eff}' requires an individually addressable "
                    f"zone — '{zone.name}' is group-controlled")
    return None


# -- page -----------------------------------------------------------------------

@bp.route("/")
def lighting_page():
    return render_template(
        "lighting.html",
        zones=[z.to_dict() for z in
               LightingZone.query.order_by(LightingZone.order_index).all()],
        segments=[s.to_dict() for s in
                  LightingSegment.query.order_by(
                      LightingSegment.order_index).all()],
        characters=Character.query.filter_by(status="active").all(),
    )


# -- shared contract ------------------------------------------------------------

@bp.route("/api/effects")
def api_effects():
    return jsonify(ok({
        "effects": C.LIGHTING_EFFECTS,
        "groups": C.LIGHTING_EFFECT_GROUPS,
        "layouts": C.LIGHTING_ZONE_LAYOUTS,
        "color_modes": C.LIGHTING_COLOR_MODES,
        "directions": C.LIGHTING_DIRECTIONS,
        "api_version": C.LIGHTING_API_VERSION,
    }))


# -- zones -----------------------------------------------------------------------

@bp.route("/api/zones", methods=["GET", "POST"])
def api_zones():
    if request.method == "GET":
        return jsonify(ok({"zones": [
            {**z.to_dict(), "segments": [s.to_dict() for s in z.segments]}
            for z in LightingZone.query.order_by(
                LightingZone.order_index).all()]}))
    p = request.get_json(force=True, silent=True) or {}
    error = _validate_zone_payload(p)
    if error:
        return jsonify(err(C.ERR_VALIDATION, error)), 400
    z = LightingZone(id=uuid.uuid4().hex, name=str(p.get("name", "")).strip())
    _apply_zone(z, p)
    db.session.add(z)
    db.session.commit()
    _sync_controller()
    return jsonify(ok({"zone": z.to_dict()})), 201


@bp.route("/api/zones/<zid>", methods=["PUT", "DELETE"])
def api_zone(zid):
    z = db.session.get(LightingZone, zid)
    if not z:
        return jsonify(err(C.ERR_NOT_FOUND, "zone not found")), 404
    if request.method == "DELETE":
        # Presets/scenes keep their target_id — dangling targets validate
        # as errors at play time rather than silently re-pointing.
        db.session.delete(z)
        db.session.commit()
        _sync_controller()
        return jsonify(ok({"deleted": zid}))
    p = request.get_json(force=True, silent=True) or {}
    error = _validate_zone_payload(p, partial=True)
    if error:
        return jsonify(err(C.ERR_VALIDATION, error)), 400
    if "led_count" in p and int(p["led_count"]) != z.led_count:
        n = int(p["led_count"])
        bad = [s.name for s in z.segments if not s.member_list
               and not s.pixel_list and (s.start >= n or s.end >= n)]
        bad += [s.name for s in z.segments
                if s.pixel_list and max(s.pixel_list, default=-1) >= n]
        if bad:
            return jsonify(err(
                C.ERR_CONFLICT,
                f"led_count={n} invalidates segment(s): "
                + ", ".join(bad))), 409
    _apply_zone(z, p)
    db.session.commit()
    _sync_controller()
    return jsonify(ok({"zone": z.to_dict()}))


# -- segments ---------------------------------------------------------------------

@bp.route("/api/segments", methods=["POST"])
def api_segment_create():
    p = request.get_json(force=True, silent=True) or {}
    zone = db.session.get(LightingZone, p.get("zone_id", ""))
    if not zone:
        return jsonify(err(C.ERR_NOT_FOUND, "zone not found")), 404
    if not str(p.get("name", "")).strip():
        return jsonify(err(C.ERR_VALIDATION, "name required")), 400
    error, members = _validate_segment_payload(p, zone)
    if error:
        return jsonify(err(C.ERR_VALIDATION, error)), 400
    s = LightingSegment(id=uuid.uuid4().hex, zone_id=zone.id,
                        name=str(p["name"]).strip())
    s.start = _v_int(p, "start", 0, zone.led_count - 1, 0)
    s.end = _v_int(p, "end", 0, zone.led_count - 1, 0)
    s.direction = p.get("direction", "forward")
    s.enabled = bool(p.get("enabled", True))
    s.pixel_list = p.get("pixels") or []
    s.member_list = members
    db.session.add(s)
    db.session.commit()
    _sync_controller()
    return jsonify(ok({"segment": s.to_dict()})), 201


@bp.route("/api/segments/<sid>", methods=["PUT", "DELETE"])
def api_segment(sid):
    s = db.session.get(LightingSegment, sid)
    if not s:
        return jsonify(err(C.ERR_NOT_FOUND, "segment not found")), 404
    if request.method == "DELETE":
        db.session.delete(s)
        db.session.commit()
        _sync_controller()
        return jsonify(ok({"deleted": sid}))
    p = request.get_json(force=True, silent=True) or {}
    error, members = _validate_segment_payload(
        {"start": p.get("start", s.start), "end": p.get("end", s.end),
         "pixels": p.get("pixels", s.pixel_list),
         "members": p.get("members", s.member_list)}, s.zone)
    if error:
        return jsonify(err(C.ERR_VALIDATION, error)), 400
    for f in ("name", "direction"):
        if f in p:
            setattr(s, f, p[f])
    if "enabled" in p:
        s.enabled = bool(p["enabled"])
    if "start" in p:
        s.start = int(p["start"])
    if "end" in p:
        s.end = int(p["end"])
    if "pixels" in p:
        s.pixel_list = p["pixels"] or []
    if "members" in p:
        s.member_list = members
    db.session.commit()
    _sync_controller()
    return jsonify(ok({"segment": s.to_dict()}))


# -- presets ----------------------------------------------------------------------

def _preset_query():
    q = LightingPreset.query
    if request.args.get("q"):
        s = request.args["q"].lower()
        q = q.filter(LightingPreset.name.ilike(f"%{s}%"))
    if request.args.get("effect_type"):
        q = q.filter_by(effect_type=request.args["effect_type"])
    if request.args.get("character_id"):
        q = q.filter_by(character_id=request.args["character_id"])
    if request.args.get("target_id"):
        q = q.filter_by(target_id=request.args["target_id"])
    return q.order_by(LightingPreset.created_at)


@bp.route("/api/presets", methods=["GET", "POST"])
def api_presets():
    if request.method == "GET":
        return jsonify(ok({"presets": [p.to_dict()
                                       for p in _preset_query().all()]}))
    p = request.get_json(force=True, silent=True) or {}
    if not str(p.get("name", "")).strip():
        return jsonify(err(C.ERR_VALIDATION, "name required")), 400
    error = _validate_preset_payload(
        {"effect_type": p.get("effect_type"), "target_kind": p.get("target_kind"),
         "target_id": p.get("target_id")})
    if error:
        return jsonify(err(C.ERR_VALIDATION, error)), 400
    if not p.get("effect_type"):
        return jsonify(err(C.ERR_VALIDATION, "effect_type required")), 400
    pr = LightingPreset(id=uuid.uuid4().hex, name=str(p["name"]).strip(),
                        effect_type=p["effect_type"])
    _apply_preset(pr, p)
    db.session.add(pr)
    db.session.commit()
    return jsonify(ok({"preset": pr.to_dict()})), 201


def _apply_preset(pr, p):
    for f in ("description", "effect_type", "target_kind", "target_id",
              "character_id"):
        if f in p:
            setattr(pr, f, p[f] or "")
    if "name" in p:
        pr.name = str(p["name"]).strip()
    if "enabled" in p:
        pr.enabled = bool(p["enabled"])
    if "transition_ms" in p:
        pr.transition_ms = _v_int(p, "transition_ms", 0, 30000, 0)
    if "params" in p:
        merged = {**C.lighting_effect_param_defaults(
            p.get("effect_type") or pr.effect_type), **(p["params"] or {})}
        pr.params_dict = merged
    if "tags" in p:
        pr.tags_list = p["tags"] or []
    pr.config_version = (pr.config_version or 0) + 1


@bp.route("/api/presets/<pid>", methods=["PUT", "DELETE"])
def api_preset(pid):
    pr = db.session.get(LightingPreset, pid)
    if not pr:
        return jsonify(err(C.ERR_NOT_FOUND, "preset not found")), 404
    if request.method == "DELETE":
        db.session.delete(pr)
        db.session.commit()
        return jsonify(ok({"deleted": pid}))
    p = request.get_json(force=True, silent=True) or {}
    merged = {"effect_type": p.get("effect_type", pr.effect_type),
              "target_kind": p.get("target_kind", pr.target_kind),
              "target_id": p.get("target_id", pr.target_id)}
    error = _validate_preset_payload(merged)
    if error:
        return jsonify(err(C.ERR_VALIDATION, error)), 400
    _apply_preset(pr, p)
    db.session.commit()
    return jsonify(ok({"preset": pr.to_dict()}))


@bp.route("/api/presets/<pid>/duplicate", methods=["POST"])
def api_preset_duplicate(pid):
    pr = db.session.get(LightingPreset, pid)
    if not pr:
        return jsonify(err(C.ERR_NOT_FOUND, "preset not found")), 404
    copy = LightingPreset(id=uuid.uuid4().hex,
                          name=pr.name + " (copy)",
                          description=pr.description,
                          effect_type=pr.effect_type,
                          target_kind=pr.target_kind,
                          target_id=pr.target_id,
                          params=pr.params,
                          transition_ms=pr.transition_ms,
                          character_id=pr.character_id,
                          tags=pr.tags, enabled=pr.enabled)
    db.session.add(copy)
    db.session.commit()
    return jsonify(ok({"preset": copy.to_dict()})), 201


@bp.route("/api/presets/<pid>/preview", methods=["POST"])
def api_preset_preview(pid):
    pr = db.session.get(LightingPreset, pid)
    if not pr:
        return jsonify(err(C.ERR_NOT_FOUND, "preset not found")), 404
    ctrl = _sync_controller()
    try:
        result = ctrl.play_preset(pr.to_dict())
    except LightingError as e:
        return jsonify(err(e.code, str(e))), 400
    return jsonify(result)


# -- scenes -----------------------------------------------------------------------

@bp.route("/api/scenes", methods=["GET", "POST"])
def api_scenes():
    if request.method == "GET":
        q = LightingScene.query
        if request.args.get("character_id"):
            q = q.filter_by(character_id=request.args["character_id"])
        return jsonify(ok({"scenes": [s.to_dict()
                                      for s in q.order_by(
                                          LightingScene.created_at).all()]}))
    p = request.get_json(force=True, silent=True) or {}
    if not str(p.get("name", "")).strip():
        return jsonify(err(C.ERR_VALIDATION, "name required")), 400
    sc = LightingScene(id=uuid.uuid4().hex, name=str(p["name"]).strip())
    _apply_scene(sc, p)
    error = _validate_scene(sc)
    if error:
        return jsonify(err(C.ERR_VALIDATION, error)), 400
    db.session.add(sc)
    db.session.commit()
    return jsonify(ok({"scene": sc.to_dict()})), 201


def _apply_scene(sc, p):
    for f in ("description", "character_id"):
        if f in p:
            setattr(sc, f, p[f] or "")
    if "name" in p:
        sc.name = str(p["name"]).strip()
    if "enabled" in p:
        sc.enabled = bool(p["enabled"])
    if "completion" in p and p["completion"] in C.LIGHTING_COMPLETION:
        sc.completion = p["completion"]
    if "repeat" in p:
        sc.repeat = bool(p["repeat"])
    if "components" in p:
        comps = []
        for c in p["components"] or []:
            comps.append({
                "preset_id": c.get("preset_id", ""),
                "effect_type": c.get("effect_type", "solid"),
                "target_kind": c.get("target_kind", "zone"),
                "target_id": c.get("target_id", ""),
                "params": c.get("params") or {},
                "delay_ms": int(c.get("delay_ms", 0) or 0),
                "duration_ms": int(c.get("duration_ms", 0) or 0),
                "transition_ms": int(c.get("transition_ms", 0) or 0),
                "repeat": bool(c.get("repeat", False)),
            })
        sc.components_list = comps
    if "tags" in p:
        sc.tags_list = p["tags"] or []
    sc.config_version = (sc.config_version or 0) + 1


def _validate_scene(sc):
    for i, c in enumerate(sc.components_list):
        if c["effect_type"] not in C.LIGHTING_EFFECTS:
            return f"component {i}: unknown effect '{c['effect_type']}'"
        if c["target_kind"] not in ("zone", "segment"):
            return f"component {i}: bad target_kind"
        if c["target_kind"] == "zone" and not db.session.get(
                LightingZone, c["target_id"]):
            return f"component {i}: unknown zone"
        if c["target_kind"] == "segment" and not db.session.get(
                LightingSegment, c["target_id"]):
            return f"component {i}: unknown segment"
        eff = C.lighting_effect(c["effect_type"])
        zone = _target_zone(c["target_kind"], c["target_id"])
        if zone and eff.get("needs_pixels") and not zone.addressable:
            return (f"component {i}: '{c['effect_type']}' requires an "
                    f"addressable zone")
    return None


@bp.route("/api/scenes/<sid>", methods=["PUT", "DELETE"])
def api_scene(sid):
    sc = db.session.get(LightingScene, sid)
    if not sc:
        return jsonify(err(C.ERR_NOT_FOUND, "scene not found")), 404
    if request.method == "DELETE":
        db.session.delete(sc)
        db.session.commit()
        return jsonify(ok({"deleted": sid}))
    p = request.get_json(force=True, silent=True) or {}
    _apply_scene(sc, p)
    error = _validate_scene(sc)
    if error:
        return jsonify(err(C.ERR_VALIDATION, error)), 400
    db.session.commit()
    return jsonify(ok({"scene": sc.to_dict()}))


@bp.route("/api/scenes/<sid>/duplicate", methods=["POST"])
def api_scene_duplicate(sid):
    sc = db.session.get(LightingScene, sid)
    if not sc:
        return jsonify(err(C.ERR_NOT_FOUND, "scene not found")), 404
    copy = LightingScene(id=uuid.uuid4().hex, name=sc.name + " (copy)",
                         description=sc.description,
                         character_id=sc.character_id,
                         enabled=sc.enabled, completion=sc.completion,
                         repeat=sc.repeat, components=sc.components,
                         tags=sc.tags)
    db.session.add(copy)
    db.session.commit()
    return jsonify(ok({"scene": copy.to_dict()})), 201


@bp.route("/api/scenes/<sid>/preview", methods=["POST"])
def api_scene_preview(sid):
    sc = db.session.get(LightingScene, sid)
    if not sc:
        return jsonify(err(C.ERR_NOT_FOUND, "scene not found")), 404
    ctrl = _sync_controller()
    result = ctrl.play_scene(sc.to_dict())
    if result.get("ok") is False:
        return jsonify(result), 400
    return jsonify(result)


# -- character lighting profiles ---------------------------------------------------

@bp.route("/api/profiles")
def api_profiles():
    profiles = {p.character_id: p.to_dict()
                for p in CharacterLightingProfile.query.all()}
    return jsonify(ok({"profiles": profiles}))


@bp.route("/api/profiles/<cid>", methods=["PUT"])
def api_profile(cid):
    char = db.session.get(Character, cid)
    if not char:
        return jsonify(err(C.ERR_NOT_FOUND, "character not found")), 404
    prof = db.session.get(CharacterLightingProfile, cid)
    if not prof:
        prof = CharacterLightingProfile(character_id=cid)
        db.session.add(prof)
    p = request.get_json(force=True, silent=True) or {}
    for f in ("primary_color", "secondary_color", "default_scene_id",
              "idle_scene_id", "departure_behavior"):
        if f in p:
            setattr(prof, f, p[f])
    if "default_brightness" in p:
        prof.default_brightness = _v_int(p, "default_brightness", 0, 100, 60)
    if "accent_colors" in p:
        prof.accent_list = p["accent_colors"] or []
    if "palette" in p:
        prof.palette_list = p["palette"] or []
    db.session.commit()
    return jsonify(ok({"profile": prof.to_dict()}))


# -- playback + safety --------------------------------------------------------------

@bp.route("/api/play", methods=["POST"])
def api_play():
    p = request.get_json(force=True, silent=True) or {}
    ctrl = _sync_controller()
    try:
        if p.get("preset_id"):
            pr = db.session.get(LightingPreset, p["preset_id"])
            if not pr:
                return jsonify(err(C.ERR_NOT_FOUND, "preset not found")), 404
            return jsonify(ctrl.play_preset(pr.to_dict()))
        if p.get("scene_id"):
            sc = db.session.get(LightingScene, p["scene_id"])
            if not sc:
                return jsonify(err(C.ERR_NOT_FOUND, "scene not found")), 404
            result = ctrl.play_scene(sc.to_dict())
            return jsonify(result), 400 if result.get("ok") is False else 200
        if p.get("effect_type"):
            entry = ctrl.play_preset({
                "effect_type": p["effect_type"],
                "target_kind": p.get("target_kind", "zone"),
                "target_id": p.get("target_id", ""),
                "params": p.get("params") or {}})
            return jsonify(entry)
        return jsonify(err(C.ERR_VALIDATION,
                           "preset_id, scene_id or effect_type required")), 400
    except LightingError as e:
        return jsonify(err(e.code, str(e))), 400


@bp.route("/api/stop", methods=["POST"])
def api_stop():
    ctrl = get_lighting_controller()
    p = request.get_json(force=True, silent=True) or {}
    if p.get("zone_id"):
        return jsonify(ctrl.stop_effect(zone_id=p["zone_id"]))
    if p.get("uid"):
        return jsonify(ctrl.stop_effect(uid=p["uid"]))
    ctrl.stop_scene()
    return jsonify(ok({"stopped": True}))


@bp.route("/api/blackout", methods=["POST"])
def api_blackout():
    ctrl = get_lighting_controller()
    p = request.get_json(force=True, silent=True) or {}
    try:
        if p.get("zone_id"):
            return jsonify(ctrl.blackout_zone(p["zone_id"]))
        return jsonify(ctrl.blackout_all())
    except LightingError as e:
        return jsonify(err(e.code, str(e))), 400


@bp.route("/api/resume", methods=["POST"])
def api_resume():
    return jsonify(get_lighting_controller().resume())


@bp.route("/api/brightness", methods=["POST"])
def api_brightness():
    p = request.get_json(force=True, silent=True) or {}
    try:
        return jsonify(get_lighting_controller().set_brightness(
            p.get("zone_id", ""), int(p.get("brightness", 0))))
    except LightingError as e:
        return jsonify(err(e.code, str(e))), 400


@bp.route("/api/color", methods=["POST"])
def api_color():
    p = request.get_json(force=True, silent=True) or {}
    try:
        return jsonify(get_lighting_controller().set_color(
            p.get("zone_id", ""), p.get("color", "#FFFFFF")))
    except LightingError as e:
        return jsonify(err(e.code, str(e))), 400


@bp.route("/api/diagnostics")
def api_diagnostics():
    return jsonify(get_lighting_controller().diagnostics())


@bp.route("/api/state")
def api_state():
    return jsonify(get_lighting_controller().active_state())


# -- import/export ------------------------------------------------------------------

@bp.route("/api/export")
def api_export():
    return jsonify(ok({
        "format": "magicmirror-lighting",
        "version": C.LIGHTING_API_VERSION,
        "zones": [z.to_dict() for z in LightingZone.query.all()],
        "segments": [s.to_dict() for s in LightingSegment.query.all()],
        "presets": [p.to_dict() for p in LightingPreset.query.all()],
        "scenes": [s.to_dict() for s in LightingScene.query.all()],
        "profiles": [p.to_dict()
                     for p in CharacterLightingProfile.query.all()],
    }))


@bp.route("/api/import", methods=["POST"])
def api_import():
    p = request.get_json(force=True, silent=True) or {}
    if p.get("format") != "magicmirror-lighting":
        return jsonify(err(C.ERR_VALIDATION, "unrecognized format")), 400
    imported = {"zones": 0, "segments": 0, "presets": 0, "scenes": 0}
    for z in p.get("zones", []):
        if not LightingZone.query.filter_by(name=z.get("name")).first():
            nz = LightingZone(id=uuid.uuid4().hex,
                              name=z.get("name", "Zone"))
            _apply_zone(nz, z)
            db.session.add(nz)
            imported["zones"] += 1
    for s in p.get("segments", []):
        zone = LightingZone.query.filter_by(
            name=_zone_name(p, s.get("zone_id"))).first()
        if zone and not LightingSegment.query.filter_by(
                zone_id=zone.id, name=s.get("name")).first():
            ns = LightingSegment(id=uuid.uuid4().hex, zone_id=zone.id,
                                 name=s.get("name", "Segment"))
            ns.start = s.get("start", 0)
            ns.end = s.get("end", 0)
            ns.direction = s.get("direction", "forward")
            ns.pixel_list = s.get("pixels") or []
            ns.member_list = s.get("members") or []
            db.session.add(ns)
            imported["segments"] += 1
    for pr in p.get("presets", []):
        if not LightingPreset.query.filter_by(name=pr.get("name")).first():
            np_ = LightingPreset(id=uuid.uuid4().hex,
                                 name=pr.get("name", "Preset"),
                                 effect_type=pr.get("effect_type", "solid"))
            _apply_preset(np_, pr)
            db.session.add(np_)
            imported["presets"] += 1
    for s in p.get("scenes", []):
        if not LightingScene.query.filter_by(name=s.get("name")).first():
            nsc = LightingScene(id=uuid.uuid4().hex,
                                name=s.get("name", "Scene"))
            _apply_scene(nsc, s)
            db.session.add(nsc)
            imported["scenes"] += 1
    db.session.commit()
    _sync_controller()
    return jsonify(ok({"imported": imported}))


def _zone_name(payload, zone_id):
    for z in payload.get("zones", []):
        if z.get("id") == zone_id:
            return z.get("name")
    return None
