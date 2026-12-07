import secrets
from datetime import datetime, timezone

from flask import Blueprint, jsonify, render_template, request

from ..extensions import db
from ..models import Device, LightingZone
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


@bp.route("/<device_id>/fx")
def fx_detail(device_id):
    device = db.session.get(Device, device_id)
    if not device or device.device_type != "esp32":
        return "not an ESP32 device", 404
    zones = LightingZone.query.filter_by(enabled=True).all()
    return render_template("esp32_detail.html", d=device,
                           zones=[z.to_dict() for z in zones],
                           device_id=device_id)


@bp.route("/<device_id>/display")
def display_page(device_id):
    device = db.session.get(Device, device_id)
    if not device:
        return "not found", 404
    return render_template("display.html", device=device,
                           scaling_modes=C.SCALING_MODES,
                           transitions=C.TRANSITION_TYPES,
                           orientations=C.ORIENTATION_DEGREES,
                           esp32_events=C.ESP32_EVENTS,
                           esp32_zones=C.ESP32_ZONES,
                           esp32_commands=C.ESP32_COMMANDS,
                           states=C.RUNTIME_STATES,
                           limits=C.DISPLAY_LIMITS)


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


def _validate_display_cfg(payload, display_size=None):
    """Studio-side validation of display config (mirrors runtime rules).
    display_size {w,h} drives the dynamic per-axis offset limits."""
    from runtime.display import validate_display_config
    return validate_display_config(payload, display_size)


def _display_size_for(device, payload):
    """Best-known logical display dims for offset-limit validation:
    incoming resolution wins, then the device's saved resolution."""
    for src in (payload or {}, device.display_config_dict or {}):
        res = src.get("resolution")
        if res:
            try:
                w, h = str(res).lower().split("x")
                return {"w": int(w), "h": int(h)}
            except (ValueError, AttributeError):
                pass
    return None


@bp.route("/api/<device_id>/display", methods=["GET"])
def api_display_get(device_id):
    device = db.session.get(Device, device_id)
    if not device:
        return jsonify(err(C.ERR_NOT_FOUND, "device not found")), 404
    out = {"device": device.to_dict(),
           "saved": device.display_config_dict}
    try:
        out["runtime"] = get_adapter(device).display_status().get("data", {})
        out["reachable"] = True
    except DeviceError as e:
        out["reachable"] = False
        out["error"] = str(e)
    return jsonify(ok(out))


@bp.route("/api/<device_id>/display", methods=["POST"])
def api_display_save(device_id):
    device = db.session.get(Device, device_id)
    if not device:
        return jsonify(err(C.ERR_NOT_FOUND, "device not found")), 404
    p = request.get_json(force=True, silent=True) or {}
    apply_to_device = bool(p.pop("apply", True))
    # Partial payloads merge over the STORED config — a caller sending
    # only {"seamless_transitions": true} must not reset positioning_mode/
    # offsets/calibration to defaults (the bake→filter revert).
    merged = {**(device.display_config_dict or {}), **p}
    cfg, problems = _validate_display_cfg(
        merged, _display_size_for(device, merged))
    if problems:
        return jsonify(err(C.ERR_VALIDATION, "; ".join(problems))), 400
    device.display_config_dict = cfg
    db.session.commit()
    result = {"saved": cfg}
    if apply_to_device:
        try:
            result["runtime"] = \
                get_adapter(device).set_display_config(cfg).get("data", {})
            # Persist what the runtime reports as active — Studio's saved
            # copy mirrors the live config, not our local guess.
            rt_cfg = (result["runtime"] or {}).get("configured")
            if isinstance(rt_cfg, dict) and rt_cfg:
                device.display_config_dict = rt_cfg
                db.session.commit()
                result["saved"] = rt_cfg
            log_event("display_config_changed",
                      f"display config applied to {device.name}",
                      device_id=device.id)
        except DeviceError as e:
            result["push_error"] = str(e)
            log_event("api_error", f"display config push failed: {e}",
                      severity="warning", device_id=device.id)
    return jsonify(ok(result))


@bp.route("/api/<device_id>/display/test", methods=["POST"])
def api_display_test(device_id):
    device = db.session.get(Device, device_id)
    if not device:
        return jsonify(err(C.ERR_NOT_FOUND, "device not found")), 404
    p = request.get_json(force=True, silent=True) or {}
    try:
        data = get_adapter(device).display_test(
            p.get("seconds")).get("data", {})
        return jsonify(ok(data))
    except DeviceError as e:
        return jsonify(err(e.code, str(e))), 502


@bp.route("/api/<device_id>/display/refresh", methods=["POST"])
def api_display_refresh(device_id):
    """Re-probe display geometry on the device (no runtime restart)."""
    device = db.session.get(Device, device_id)
    if not device:
        return jsonify(err(C.ERR_NOT_FOUND, "device not found")), 404
    try:
        data = get_adapter(device).display_refresh().get("data", {})
        log_event("display_config_changed",
                  f"display geometry refreshed on {device.name}",
                  device_id=device.id)
        return jsonify(ok(data))
    except DeviceError as e:
        return jsonify(err(e.code, str(e))), 502


@bp.route("/api/<device_id>/screenshot")
def api_screenshot(device_id):
    device = db.session.get(Device, device_id)
    if not device:
        return jsonify(err(C.ERR_NOT_FOUND, "device not found")), 404
    try:
        png, headers = get_adapter(device).screenshot()
    except DeviceError as e:
        return jsonify(err(e.code, str(e))), 502
    from flask import Response
    resp = Response(png, mimetype="image/png")
    for h in ("X-Capture-Method", "X-Capture-Timestamp", "X-Capture-Warning"):
        if headers.get(h):
            resp.headers[h] = headers[h]
    log_event("screenshot_captured", f"screenshot from {device.name}",
              device_id=device.id)
    return resp


@bp.route("/api/<device_id>/maintenance", methods=["POST"])
def api_maintenance(device_id):
    device = db.session.get(Device, device_id)
    if not device:
        return jsonify(err(C.ERR_NOT_FOUND, "device not found")), 404
    try:
        data = get_adapter(device).maintenance().get("data", {})
        log_event("maintenance_mode", f"maintenance ON: {device.name}",
                  device_id=device.id)
        return jsonify(ok(data))
    except DeviceError as e:
        return jsonify(err(e.code, str(e))), 502


@bp.route("/api/<device_id>/resume", methods=["POST"])
def api_resume(device_id):
    device = db.session.get(Device, device_id)
    if not device:
        return jsonify(err(C.ERR_NOT_FOUND, "device not found")), 404
    try:
        data = get_adapter(device).resume().get("data", {})
        log_event("maintenance_mode", f"maintenance OFF: {device.name}",
                  device_id=device.id)
        return jsonify(ok(data))
    except DeviceError as e:
        return jsonify(err(e.code, str(e))), 502


@bp.route("/api/<device_id>/esp32/simulate", methods=["POST"])
def api_esp32_simulate(device_id):
    device = db.session.get(Device, device_id)
    if not device:
        return jsonify(err(C.ERR_NOT_FOUND, "device not found")), 404
    p = request.get_json(force=True, silent=True) or {}
    try:
        data = get_adapter(device).esp32_simulate(
            p.get("event"), p.get("params")).get("data", {})
        return jsonify(ok(data))
    except DeviceError as e:
        return jsonify(err(e.code, str(e))), 502


@bp.route("/api/<device_id>/esp32/command", methods=["POST"])
def api_esp32_command(device_id):
    device = db.session.get(Device, device_id)
    if not device:
        return jsonify(err(C.ERR_NOT_FOUND, "device not found")), 404
    p = request.get_json(force=True, silent=True) or {}
    try:
        data = get_adapter(device).esp32_command(
            p.get("command"), zone=p.get("zone"),
            params=p.get("params")).get("data", {})
        return jsonify(ok(data))
    except DeviceError as e:
        return jsonify(err(e.code, str(e))), 502


@bp.route("/api/<device_id>/esp32/status", methods=["GET"])
def api_esp32_status(device_id):
    device = db.session.get(Device, device_id)
    if not device:
        return jsonify(err(C.ERR_NOT_FOUND, "device not found")), 404
    try:
        data = get_adapter(device).esp32_status().get("data", {})
        return jsonify(ok(data))
    except DeviceError as e:
        return jsonify(err(e.code, str(e))), 502


@bp.route("/api/<device_id>/characters/deploy", methods=["POST"])
def api_char_deploy(device_id):
    """Deploy a Studio character's animation profile to the runtime."""
    device = db.session.get(Device, device_id)
    if not device:
        return jsonify(err(C.ERR_NOT_FOUND, "device not found")), 404
    p = request.get_json(force=True, silent=True) or {}
    profile = p.get("profile")
    if not profile or not profile.get("character_id"):
        return jsonify(err(C.ERR_VALIDATION, "profile.character_id required")), 400
    try:
        data = get_adapter(device).deploy_character_profile(profile) \
            .get("data", {})
        log_event("character_selected",
                  f"profile {profile['character_id']} deployed to {device.name}",
                  device_id=device.id)
        return jsonify(ok(data))
    except DeviceError as e:
        return jsonify(err(e.code, str(e))), 502


@bp.route("/api/<device_id>/animation/state", methods=["POST"])
def api_animation_state(device_id):
    device = db.session.get(Device, device_id)
    if not device:
        return jsonify(err(C.ERR_NOT_FOUND, "device not found")), 404
    p = request.get_json(force=True, silent=True) or {}
    try:
        data = get_adapter(device).animation_state(
            p.get("state"), p.get("character_id")).get("data", {})
        return jsonify(ok(data))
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
