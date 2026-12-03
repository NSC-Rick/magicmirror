"""Audio Lab — mixer + sound designer over the runtime AudioEngine.

Live actions require explicit user input; every response carries the
backend's simulated flag so the UI can label sim vs hardware.
"""

from flask import Blueprint, jsonify, render_template, request

from ..extensions import db
from ..models import AudioPreset, Device, MediaAsset
from ..services.adapter import default_device, get_adapter
from ..services.device_client import DeviceError
from shared import constants as C
from shared.schemas import err, ok

bp = Blueprint("audio", __name__)


@bp.route("/")
def lab_page():
    assets = (MediaAsset.query
              .filter(MediaAsset.asset_type.in_(
                  ["audio", "sound_effect"]))
              .order_by(MediaAsset.name).all())
    presets = AudioPreset.query.order_by(AudioPreset.name).all()
    devices = Device.query.order_by(Device.name).all()
    return render_template(
        "audio.html", assets=assets, presets=presets, devices=devices,
        buses=[b for b in C.AUDIO_BUSES if b != C.AUDIO_BUS_MASTER],
        all_buses=C.AUDIO_BUSES,
        audio_categories=C.AUDIO_CATEGORIES)


def _ad(p=None):
    p = p or request.get_json(force=True, silent=True) or request.args
    device = (db.session.get(Device, p.get("device_id"))
              if p.get("device_id") else default_device())
    if not device:
        return None, (jsonify(err(C.ERR_NOT_FOUND,
                                  "no target device")), 404)
    return get_adapter(device), None


@bp.route("/api/status", methods=["GET"])
def api_status():
    ad, e = _ad(request.args)
    if e:
        return e
    try:
        r = ad.audio_status()
    except (DeviceError, AttributeError) as ex:
        return jsonify(err("device_error", str(ex))), 502
    return jsonify(r)


@bp.route("/api/mixer", methods=["POST"])
def api_mixer():
    """volume | mute | stop | stop_all | ducking — one call per action."""
    p = request.get_json(force=True, silent=True) or {}
    ad, e = _ad(p)
    if e:
        return e
    action = p.get("action")
    try:
        if action == "volume":
            r = ad.audio_volume(p.get("level", 60), bus=p.get("bus"))
        elif action == "mute":
            r = ad.audio_mute(bus=p.get("bus"),
                              muted=bool(p.get("muted", True)))
        elif action == "stop":
            r = ad.audio_stop(instance=p.get("instance"),
                              bus=p.get("bus"),
                              fade_out_ms=p.get("fade_out_ms", 0))
        elif action == "stop_all":
            r = ad.audio_stop_all()
        elif action == "ducking":
            r = ad.audio_ducking(p.get("policy") or {})
        else:
            return jsonify(err(C.ERR_NOT_FOUND, "unknown action")), 404
    except (DeviceError, AttributeError) as ex:
        return jsonify(err("device_error", str(ex))), 502
    return jsonify(r)


@bp.route("/api/test", methods=["POST"])
def api_test():
    """Explicit live test — plays a real asset on a chosen bus."""
    p = request.get_json(force=True, silent=True) or {}
    ad, e = _ad(p)
    if e:
        return e
    try:
        r = ad.audio_test(bus=p.get("bus"), asset_id=p.get("asset_id"),
                          duration_s=p.get("duration_s", 3))
    except (DeviceError, AttributeError) as ex:
        return jsonify(err("device_error", str(ex))), 502
    return jsonify(r)


# -- presets (Studio-local reusable acoustic bundles) ----------------------

@bp.route("/api/presets", methods=["GET", "POST"])
def api_presets():
    if request.method == "GET":
        return jsonify(ok({"presets": [
            p.to_dict() for p in
            AudioPreset.query.order_by(AudioPreset.name).all()]}))
    p = request.get_json(force=True, silent=True) or {}
    if not (p.get("name") or "").strip():
        return jsonify(err(C.ERR_VALIDATION, "name required")), 400
    preset = AudioPreset(name=p["name"].strip(),
                         description=p.get("description", ""))
    preset.definition_dict = p.get("definition") or {}
    db.session.add(preset)
    db.session.commit()
    return jsonify(ok({"preset": preset.to_dict()})), 201


@bp.route("/api/presets/<pid>", methods=["PUT", "DELETE"])
def api_preset(pid):
    preset = db.session.get(AudioPreset, pid)
    if not preset:
        return jsonify(err(C.ERR_NOT_FOUND, "preset not found")), 404
    if request.method == "DELETE":
        db.session.delete(preset)
        db.session.commit()
        return jsonify(ok({"deleted": pid}))
    p = request.get_json(force=True, silent=True) or {}
    if "name" in p:
        preset.name = p["name"]
    if "description" in p:
        preset.description = p["description"]
    if "definition" in p:
        preset.definition_dict = p["definition"]
    db.session.commit()
    return jsonify(ok({"preset": preset.to_dict()}))
