"""Interaction Lab — Guest Interaction Engine control surface.

Mirrors the Audio Lab pattern: a device picker (interaction-capable
runtimes only), live status polling, manual arm/cancel, calibration,
detection tuning and simulation controls. Simulated provider output is
always labelled simulated.
"""

from flask import Blueprint, jsonify, render_template, request

from ..extensions import db
from ..models import Device
from ..services.adapter import default_device, get_adapter
from ..services.device_client import DeviceError
from shared import constants as C
from shared.schemas import err, ok

bp = Blueprint("interaction", __name__)


def _semver(v):
    try:
        return tuple(int(x) for x in str(v).split(".")[:3])
    except (TypeError, ValueError):
        return ()


def _device_interaction_info(d):
    if (d.device_type or "runtime") != "runtime":
        return {"device": d, "capable": False,
                "reason": "lighting controller — no interaction engine",
                "badge": "no interaction"}
    if d.mode == "simulated":
        return {"device": d, "capable": True, "reason": "",
                "badge": "simulated"}
    ver = _semver(d.runtime_version)
    floor = _semver(C.INTERACTION_MIN_RUNTIME_VERSION)
    if ver and ver < floor:
        return {"device": d, "capable": False,
                "reason": (f"runtime v{d.runtime_version} "
                           f"< v{C.INTERACTION_MIN_RUNTIME_VERSION}"),
                "badge": "incompatible"}
    if not ver:
        return {"device": d, "capable": True,
                "reason": "runtime version unverified",
                "badge": "live · unverified"}
    return {"device": d, "capable": True, "reason": "", "badge": "live"}


@bp.route("/")
def lab_page():
    infos = [_device_interaction_info(d)
             for d in Device.query.order_by(Device.name).all()]
    capable = [i for i in infos if i["capable"]]
    default = next((i for i in capable
                    if i["device"].mode == "live"), None) or \
        (capable[0] if capable else None)
    return render_template(
        "interaction.html",
        device_infos=infos,
        default_device_id=default["device"].id if default else "",
        states=C.INTERACTION_STATES,
        events=C.INTERACTION_EVENTS)


def _ad(p=None):
    p = p or request.get_json(force=True, silent=True) or request.args
    device = (db.session.get(Device, p.get("device_id"))
              if p.get("device_id") else default_device())
    if not device:
        return None, (jsonify(err(C.ERR_NOT_FOUND,
                                  "no target device")), 404)
    info = _device_interaction_info(device)
    if not info["capable"]:
        return None, (jsonify(err("interaction_unsupported",
                                  f"'{device.name}' cannot run "
                                  f"interaction: {info['reason']}")), 422)
    return get_adapter(device), None


@bp.route("/api/status", methods=["GET"])
def api_status():
    ad, e = _ad(request.args)
    if e:
        return e
    try:
        r = ad.interaction_status()
        d = ad.interaction_devices()
    except (DeviceError, AttributeError) as ex:
        return jsonify(err("device_error", str(ex))), 502
    # adapters return the {ok,data} envelope — unwrap before merging
    dd = d.get("data", d) if isinstance(d, dict) else {}
    return jsonify({**r, "devices": dd.get("devices", []),
                    "provider_name": dd.get("provider"),
                    "provider_simulated": dd.get("simulated")})


@bp.route("/api/config", methods=["GET", "POST"])
def api_config():
    p = request.get_json(force=True, silent=True) or {}
    ad, e = _ad(p if request.method == "POST" else request.args)
    if e:
        return e
    try:
        r = ad.interaction_config(p if request.method == "POST"
                                  else None)
    except (DeviceError, AttributeError) as ex:
        return jsonify(err("device_error", str(ex))), 502
    return jsonify(r)


@bp.route("/api/control", methods=["POST"])
def api_control():
    """arm | cancel | calibrate | simulate — explicit lab actions."""
    p = request.get_json(force=True, silent=True) or {}
    ad, e = _ad(p)
    if e:
        return e
    action = p.get("action")
    try:
        if action == "arm":
            r = ad.interaction_arm(p.get("params") or {})
        elif action == "cancel":
            r = ad.interaction_cancel()
        elif action == "calibrate":
            r = ad.interaction_calibrate(
                seconds=float(p.get("seconds", 2.0)))
        elif action == "simulate":
            r = ad.interaction_simulate(**(p.get("sim") or {}))
        elif action == "select_device":
            r = ad.interaction_config({"device": p.get("device")})
        else:
            return jsonify(err(C.ERR_NOT_FOUND,
                               "unknown action")), 404
    except (DeviceError, AttributeError) as ex:
        return jsonify(err("device_error", str(ex))), 502
    return jsonify(r)


@bp.route("/api/events", methods=["GET"])
def api_events():
    """Interaction event journal — filters the runtime event log to
    interaction.* entries."""
    p = request.args
    ad, e = _ad(p)
    if e:
        return e
    try:
        r = ad.events(limit=int(p.get("limit", 100)))
    except (DeviceError, AttributeError) as ex:
        return jsonify(err("device_error", str(ex))), 502
    dd = r.get("data", r) if isinstance(r, dict) else {}
    evts = [ev for ev in (dd.get("events") or [])
            if (ev.get("event_type") or "").startswith("interaction.")]
    return jsonify(ok({"events": evts}))
