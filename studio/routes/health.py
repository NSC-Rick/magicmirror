"""System Health Center — visualization layer over the Runtime SHDE.

The runtime owns collection/persistence; these routes proxy through
the existing device adapter (live RuntimeClient or SimulatedRuntime),
never invent telemetry, and label simulated data everywhere.
"""
from flask import Blueprint, Response, jsonify, render_template, request

from ..extensions import db
from ..models import Device
from ..services.adapter import default_device, get_adapter
from ..services.device_client import DeviceError
from shared import constants as C
from shared import diagnostics_contract as DC
from shared.schemas import err, ok

bp = Blueprint("health", __name__)

# Placeholder cards — subsystems planned for future SHDE providers.
PLACEHOLDERS = [
    ("sensors", "Presence & Sensors",
     "PIR/ToF telemetry arrives via ESP32 providers — standalone sensor "
     "network pending"),
    ("media_engine", "Media Engine",
     "Playback state, decode errors, backend health"),
    ("audio_engine", "Audio Engine",
     "Bus telemetry, backend status, ducking activity"),
    ("director", "Experience Director",
     "Execution state, cue failures, scene timings"),
    ("network", "Network Infrastructure",
     "Wi-Fi/Ethernet link, latency to peers, DNS"),
    ("asset_store", "Asset Store",
     "Storage usage, sync health, checksum verification"),
    ("external_apis", "External API Integrations",
     "Provider reachability, quota, auth validity"),
]


def _runtime_devices():
    return [d for d in Device.query.order_by(Device.name).all()
            if (d.device_type or "runtime") == "runtime"]


def _pick(device_id=None):
    if device_id:
        d = db.session.get(Device, device_id)
        if d and (d.device_type or "runtime") == "runtime":
            return d
    live = [d for d in _runtime_devices() if d.mode == "live"]
    return live[0] if live else (_runtime_devices() or [None])[0]


def _call(device, fn):
    """Adapter call → (data, error_response)."""
    try:
        r = fn()
    except (DeviceError, AttributeError) as e:
        return None, (jsonify(err("device_error", str(e))), 502)
    if isinstance(r, dict) and r.get("ok") is False:
        return None, (jsonify(r), 400)
    return r.get("data", r) if isinstance(r, dict) else r, None


# -- pages ---------------------------------------------------------------------

@bp.route("/")
def overview_page():
    devices = _runtime_devices()
    device = _pick(request.args.get("device_id"))
    return render_template(
        "health.html", devices=devices, device=device,
        placeholders=PLACEHOLDERS, health_classes=DC.HEALTH_CLASSES)


@bp.route("/esp32/<path:sub_id>")
def esp32_page(sub_id):
    devices = _runtime_devices()
    device = _pick(request.args.get("device_id"))
    # Studio-registered controllers for contextual nav to Device Manager
    fx = [d for d in Device.query.all()
          if (d.device_type or "") == "esp32"]
    return render_template("health_esp32.html", devices=devices,
                           device=device, sub_id=sub_id,
                           studio_esp32=fx)


@bp.route("/events")
def events_page():
    devices = _runtime_devices()
    device = _pick(request.args.get("device_id"))
    return render_template("health_events.html", devices=devices,
                           device=device,
                           severities=DC.DIAG_SEVERITIES,
                           event_types=DC.DIAG_EVENT_TYPES)


@bp.route("/snapshot")
def snapshot_download():
    device = _pick(request.args.get("device_id"))
    if not device:
        return jsonify(err(C.ERR_NOT_FOUND, "no runtime device")), 404
    data, e = _call(device, lambda: get_adapter(device).health_snapshot())
    if e:
        return e
    import json as _json
    body = _json.dumps(data, indent=2)
    return Response(
        body, mimetype="application/json",
        headers={"Content-Disposition":
                 f"attachment; filename=magicmirror-diagnostics-"
                 f"{device.id}.json"})


# -- API proxies ----------------------------------------------------------------

def _ad():
    device = _pick(request.args.get("device_id") or
                   (request.get_json(silent=True) or {}).get("device_id"))
    if not device:
        return None, (jsonify(err(C.ERR_NOT_FOUND,
                                  "no runtime device")), 404)
    return device, None


@bp.route("/api/system")
def api_system():
    device, e = _ad()
    if e:
        return e
    data, e = _call(device, lambda: get_adapter(device).health_system())
    if e:
        return e
    return jsonify(ok(dict(data or {}, device={
        "id": device.id, "name": device.name, "mode": device.mode})))


@bp.route("/api/subsystems/<path:sub_id>")
def api_subsystem(sub_id):
    device, e = _ad()
    if e:
        return e
    data, e = _call(device, lambda: get_adapter(device)
                    .health_subsystem(sub_id))
    if e:
        return e
    return jsonify(ok(data))


@bp.route("/api/events")
def api_events():
    device, e = _ad()
    if e:
        return e
    kw = {k: request.args.get(k) for k in
          ("subsystem", "device", "severity", "type", "since")}
    kw = {k: v for k, v in kw.items() if v}
    data, e = _call(device, lambda: get_adapter(device).health_events(
        limit=min(int(request.args.get("limit", 100)), 500), **kw))
    if e:
        return e
    return jsonify(ok(data))


@bp.route("/api/faults")
def api_faults():
    device, e = _ad()
    if e:
        return e
    data, e = _call(device, lambda: get_adapter(device).health_faults(
        lifecycle=request.args.get("lifecycle")))
    if e:
        return e
    return jsonify(ok(data))


@bp.route("/api/metrics/<path:sub_id>/<metric>")
def api_metrics(sub_id, metric):
    device, e = _ad()
    if e:
        return e
    data, e = _call(device, lambda: get_adapter(device).health_metrics(
        sub_id, metric, since=request.args.get("since"),
        limit=min(int(request.args.get("limit", 200)), 1000)))
    if e:
        return e
    return jsonify(ok(data))
