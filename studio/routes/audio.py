"""Audio Lab — mixer + sound designer over the runtime AudioEngine.

Live actions require explicit user input; every response carries the
backend's simulated flag so the UI can label sim vs hardware.
"""

from flask import Blueprint, jsonify, render_template, request

from ..extensions import db
from ..models import AudioPreset, Device, MediaAsset
from ..services.adapter import get_adapter, selected_device
from ..services.device_client import DeviceError
from shared import constants as C
from shared.schemas import err, ok

bp = Blueprint("audio", __name__)


def _semver(v):
    try:
        return tuple(int(x) for x in str(v).split(".")[:3])
    except (TypeError, ValueError):
        return ()


def _device_audio_info(d):
    """Classify a device for the Audio Lab picker.
    Returns {device, audio_capable, audio_reason, badge} — non-capable
    devices are shown disabled with the reason, never silently listed
    as usable audio targets."""
    if (d.device_type or "runtime") != "runtime":
        return {"device": d, "audio_capable": False,
                "audio_reason": "lighting controller — no audio engine",
                "badge": "no audio"}
    if d.mode == "simulated":
        return {"device": d, "audio_capable": True,
                "audio_reason": "", "badge": "simulated"}
    ver = _semver(d.runtime_version)
    floor = _semver(C.AUDIO_MIN_RUNTIME_VERSION)
    if ver and ver < floor:
        return {"device": d, "audio_capable": False,
                "audio_reason": (f"runtime v{d.runtime_version} "
                                 f"< v{C.AUDIO_MIN_RUNTIME_VERSION}"),
                "badge": "incompatible"}
    if not ver:
        return {"device": d, "audio_capable": True,
                "audio_reason": "runtime version unverified",
                "badge": "live · unverified"}
    return {"device": d, "audio_capable": True,
            "audio_reason": "", "badge": "live"}


@bp.route("/")
def lab_page():
    assets = (MediaAsset.query
              .filter(MediaAsset.asset_type.in_(
                  ["audio", "sound_effect"]))
              .order_by(MediaAsset.name).all())
    presets = AudioPreset.query.order_by(AudioPreset.name).all()
    infos = [_device_audio_info(d)
             for d in Device.query.order_by(Device.name).all()]
    # default target: first audio-capable, preferring live runtimes
    capable = [i for i in infos if i["audio_capable"]]
    default = next((i for i in capable
                    if i["device"].mode == "live"), None) or \
        (capable[0] if capable else None)
    return render_template(
        "audio.html", assets=assets, presets=presets,
        device_infos=infos,
        default_device_id=default["device"].id if default else "",
        buses=[b for b in C.AUDIO_BUSES if b != C.AUDIO_BUS_MASTER],
        all_buses=C.AUDIO_BUSES,
        bus_labels=C.AUDIO_BUS_LABELS,
        audio_categories=C.AUDIO_CATEGORIES)


def _ad(p=None):
    p = p or request.get_json(force=True, silent=True) or request.args
    device = (db.session.get(Device, p.get("device_id"))
              if p.get("device_id") else selected_device())
    if not device:
        return None, (jsonify(err(C.ERR_NOT_FOUND,
                                  "no target device")), 404)
    info = _device_audio_info(device)
    if not info["audio_capable"]:
        return None, (jsonify(err("audio_unsupported",
                                  f"'{device.name}' cannot run audio: "
                                  f"{info['audio_reason']}")), 422)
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
        elif action == "solo":
            r = ad.audio_solo(bus=p.get("bus"),
                              soloed=bool(p.get("soloed", True)))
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


# ---- P1B subsystem isolation (long-uptime AV-sync diagnostics) ----
# Operator-initiated probes only — never automatic production behavior.

@bp.route("/api/output", methods=["GET"])
def api_output():
    """Audio output stream identity + queue/backlog readback."""
    ad, e = _ad(request.args)
    if e:
        return e
    try:
        r = ad.audio_output()
    except (DeviceError, AttributeError) as ex:
        return jsonify(err("device_error", str(ex))), 502
    return jsonify(r)


@bp.route("/api/output/reopen", methods=["POST"])
def api_output_reopen():
    """Controlled ALSA-stream reopen — P1B isolation step 3.
    Tears the aplay pipe+buffer state down while preserving the
    media player; recovery evidence for the backlog hypothesis."""
    ad, e = _ad()
    if e:
        return e
    try:
        r = ad.audio_output_reopen()
    except (DeviceError, AttributeError) as ex:
        return jsonify(err("device_error", str(ex))), 502
    return jsonify(r)


@bp.route("/api/queue_cap", methods=["GET", "POST"])
def api_queue_cap():
    """Get/set the sink-queue ceiling — P1B hypothesis control."""
    ad, e = _ad(request.args if request.method == "GET" else None)
    if e:
        return e
    try:
        p = request.get_json(force=True, silent=True) or {}
        r = ad.audio_queue_cap(None if request.method == "GET"
                               else p.get("ms"))
    except (DeviceError, AttributeError) as ex:
        return jsonify(err("device_error", str(ex))), 502
    return jsonify(r)
