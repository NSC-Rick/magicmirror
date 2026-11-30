"""Control API used by the Dashboard and Mobile Remote.

Every command talks to the runtime through the device adapter and returns the
runtime's *acknowledged* result — the UI never claims success the runtime
didn't confirm.
"""

from flask import Blueprint, jsonify, request

from ..extensions import db
from ..models import Device, EventLog, MediaAsset
from ..services.adapter import get_adapter, default_device
from ..services.device_client import DeviceError
from ..services.events import log_event
from shared import constants as C
from shared.schemas import ok, err

bp = Blueprint("control", __name__)


def _device():
    device_id = (request.get_json(silent=True) or {}).get("device_id") \
        or request.args.get("device_id")
    if device_id:
        device = db.session.get(Device, device_id)
        if device:
            return device
    return default_device()


def _call(fn, **kwargs):
    device = _device()
    if not device:
        return None, (jsonify(err(C.ERR_NOT_FOUND, "no device registered")), 404)
    try:
        result = fn(get_adapter(device), **kwargs)
    except DeviceError as e:
        log_event("api_error", str(e), severity="error", device_id=device.id)
        return None, (jsonify(err(e.code, str(e))), 502)
    return (device, result.get("data", {})), None


def _pick_asset(character_id, category):
    q = MediaAsset.query.filter_by(category=category, enabled=True)
    if character_id:
        a = q.filter_by(character_id=character_id).first()
        if a:
            return a
    return q.first()


@bp.route("/status")
def status():
    device = _device()
    if not device:
        return jsonify(ok({"device": None, "status": {}, "diagnostics": {}}))
    out = {"device": device.to_dict(), "status": {}, "diagnostics": {}}
    try:
        adapter = get_adapter(device)
        out["status"] = adapter.status().get("data", {})
        out["diagnostics"] = adapter.diagnostics().get("data", {})
        out["reachable"] = True
        if device.status != "online":
            from datetime import datetime, timezone
            device.status = "online"
            device.last_seen_at = datetime.now(timezone.utc)
            db.session.commit()
    except DeviceError:
        out["reachable"] = False
        if device.status != "offline":
            device.status = "offline"
            db.session.commit()
    return jsonify(ok(out))


@bp.route("/control/awaken", methods=["POST"])
def awaken():
    device = _device()
    if not device:
        return jsonify(err(C.ERR_NOT_FOUND, "no device")), 404
    adapter = get_adapter(device)
    try:
        adapter.simulate_event("presence")
        # If an awakening asset exists for the active character, play it.
        asset = _pick_asset(device.active_character_id, C.MEDIA_CATEGORY_AWAKENING)
        played = None
        if asset:
            res = adapter.play(asset_id=asset.id, media_type=asset.asset_type)
            played = res.get("data", {})
            log_event("playback_started", f"awaken: {asset.name}",
                      device_id=device.id)
        status = adapter.status().get("data", {})
        return jsonify(ok({"state": status.get("state"), "played": played}))
    except DeviceError as e:
        return jsonify(err(e.code, str(e))), 502


@bp.route("/control/greeting", methods=["POST"])
def greeting():
    device = _device()
    if not device:
        return jsonify(err(C.ERR_NOT_FOUND, "no device")), 404
    asset = _pick_asset(device.active_character_id, C.MEDIA_CATEGORY_GREETING)
    if not asset:
        return jsonify(err(C.ERR_ASSET_MISSING,
                           "no greeting asset for active character")), 404
    try:
        result = get_adapter(device).play(
            asset_id=asset.id, media_type=asset.asset_type)
        log_event("playback_started", f"greeting: {asset.name}",
                  device_id=device.id)
        return jsonify(ok({"played": asset.id,
                           "runtime": result.get("data", {})}))
    except DeviceError as e:
        return jsonify(err(e.code, str(e))), 502


@bp.route("/control/presence", methods=["POST"])
def presence():
    res, error = _call(lambda a: a.simulate_event("presence"))
    if error:
        return error
    device, data = res
    log_event("simulated_event", "presence simulated", device_id=device.id)
    return jsonify(ok(data))


@bp.route("/control/stop", methods=["POST"])
def stop():
    res, error = _call(lambda a: a.stop())
    if error:
        return error
    device, data = res
    log_event("playback_stopped", "stop requested", device_id=device.id)
    return jsonify(ok(data))


@bp.route("/control/black", methods=["POST"])
def black():
    res, error = _call(lambda a: a.black())
    if error:
        return error
    device, data = res
    log_event("playback_stopped", "returned to black/dormant",
              device_id=device.id)
    return jsonify(ok(data))


@bp.route("/control/volume", methods=["POST"])
def volume():
    level = (request.get_json(silent=True) or {}).get("volume")
    res, error = _call(lambda a: a.volume(level))
    if error:
        return error
    device, data = res
    return jsonify(ok(data))


@bp.route("/control/character", methods=["POST"])
def select_character():
    char_id = (request.get_json(silent=True) or {}).get("character_id")
    if not char_id:
        return jsonify(err(C.ERR_VALIDATION, "character_id required")), 400
    res, error = _call(lambda a: a.select_character(char_id))
    if error:
        return error
    device, data = res
    device.active_character_id = char_id
    db.session.commit()
    log_event("character_selected", f"active character: {char_id}",
              device_id=device.id)
    return jsonify(ok(data))


@bp.route("/control/restart", methods=["POST"])
def restart():
    res, error = _call(lambda a: a.restart())
    if error:
        return error
    device, data = res
    log_event("runtime_startup", "runtime restart requested",
              device_id=device.id)
    return jsonify(ok(data))


@bp.route("/events")
def events():
    q = EventLog.query
    severity = request.args.get("severity")
    event_type = request.args.get("type")
    device_id = request.args.get("device_id")
    if severity:
        q = q.filter_by(severity=severity)
    if event_type:
        q = q.filter_by(event_type=event_type)
    if device_id:
        q = q.filter_by(device_id=device_id)
    limit = min(int(request.args.get("limit", 200)), 500)
    rows = q.order_by(EventLog.timestamp.desc()).limit(limit).all()
    return jsonify(ok({"events": [r.to_dict() for r in rows]}))


@bp.route("/runtime-events")
def runtime_events():
    device = _device()
    if not device:
        return jsonify(err(C.ERR_NOT_FOUND, "no device")), 404
    try:
        data = get_adapter(device).events().get("data", {})
        return jsonify(ok(data))
    except DeviceError as e:
        return jsonify(err(e.code, str(e))), 502
