import secrets
from datetime import datetime, timezone

from flask import Blueprint, jsonify, render_template, request

from ..extensions import db
from ..models import Device
from ..services.adapter import get_adapter, drop_simulator
from ..services.device_client import DeviceError
from ..services.events import log_event
from shared import constants as C
from shared.schemas import ok, err, require_fields

bp = Blueprint("devices", __name__)


# -- pages ------------------------------------------------------------------

@bp.route("/")
def list_page():
    devices = Device.query.order_by(Device.name).all()
    return render_template("devices.html", devices=devices)


# -- JSON API ---------------------------------------------------------------

@bp.route("/api", methods=["GET"])
def api_list():
    devices = Device.query.order_by(Device.name).all()
    return jsonify(ok({"devices": [d.to_dict() for d in devices]}))


@bp.route("/api", methods=["POST"])
def api_create():
    p = request.get_json(force=True, silent=True) or {}
    missing = require_fields(p, ["name"])
    if missing:
        return jsonify(err(C.ERR_VALIDATION, "name required")), 400
    mode = p.get("mode", "live")
    if mode == "live" and not p.get("host"):
        return jsonify(err(C.ERR_VALIDATION, "live device requires host")), 400
    device = Device(
        name=p["name"], mode=mode,
        host=p.get("host", ""), port=int(p.get("port") or 8080),
        api_token=p.get("api_token") or secrets.token_urlsafe(24),
        hardware_description=p.get("hardware_description", ""),
        orientation=p.get("orientation", "landscape"),
        audio_output=p.get("audio_output", ""),
        active_character_id=p.get("active_character_id") or None,
    )
    db.session.add(device)
    db.session.commit()
    log_event("device_connected", f"device registered: {device.name}",
              device_id=device.id)
    return jsonify(ok({"device": device.to_dict(include_token=True)})), 201


@bp.route("/api/<device_id>", methods=["PUT", "PATCH"])
def api_update(device_id):
    device = db.session.get(Device, device_id)
    if not device:
        return jsonify(err(C.ERR_NOT_FOUND, "device not found")), 404
    p = request.get_json(force=True, silent=True) or {}
    for f in ("name", "host", "api_token", "hardware_description",
              "orientation", "audio_output", "active_character_id", "mode"):
        if f in p:
            setattr(device, f, p[f])
    if "port" in p:
        device.port = int(p["port"])
    db.session.commit()
    drop_simulator(device_id)
    return jsonify(ok({"device": device.to_dict()}))


@bp.route("/api/<device_id>", methods=["DELETE"])
def api_delete(device_id):
    device = db.session.get(Device, device_id)
    if not device:
        return jsonify(err(C.ERR_NOT_FOUND, "device not found")), 404
    db.session.delete(device)
    db.session.commit()
    drop_simulator(device_id)
    return jsonify(ok({"deleted": device_id}))


@bp.route("/api/<device_id>/test", methods=["POST"])
def api_test(device_id):
    device = db.session.get(Device, device_id)
    if not device:
        return jsonify(err(C.ERR_NOT_FOUND, "device not found")), 404
    try:
        health = get_adapter(device).health().get("data", {})
        caps = get_adapter(device).capabilities().get("data", {})
        device.status = "online"
        device.last_seen_at = datetime.now(timezone.utc)
        device.runtime_version = health.get("version", device.runtime_version)
        device.capabilities_dict = caps
        db.session.commit()
        log_event("device_connected", f"connection OK: {device.name}",
                  device_id=device.id)
        return jsonify(ok({"health": health, "capabilities": caps}))
    except DeviceError as e:
        device.status = "offline"
        db.session.commit()
        log_event("device_disconnected", f"connection failed: {device.name}",
                  severity="warning", device_id=device.id)
        return jsonify(err(e.code, str(e))), 502


@bp.route("/api/<device_id>/diagnostics", methods=["GET"])
def api_diagnostics(device_id):
    device = db.session.get(Device, device_id)
    if not device:
        return jsonify(err(C.ERR_NOT_FOUND, "device not found")), 404
    try:
        diag = get_adapter(device).diagnostics().get("data", {})
        status = get_adapter(device).status().get("data", {})
        return jsonify(ok({"diagnostics": diag, "status": status,
                           "device": device.to_dict()}))
    except DeviceError as e:
        return jsonify(err(e.code, str(e))), 502


@bp.route("/api/<device_id>/assets", methods=["GET"])
def api_assets(device_id):
    device = db.session.get(Device, device_id)
    if not device:
        return jsonify(err(C.ERR_NOT_FOUND, "device not found")), 404
    try:
        result = get_adapter(device).assets().get("data", {})
        return jsonify(ok(result))
    except DeviceError as e:
        return jsonify(err(e.code, str(e))), 502
