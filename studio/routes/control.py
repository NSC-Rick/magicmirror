"""Control API used by the Dashboard and Mobile Remote.

Every command talks to the runtime through the device adapter and returns the
runtime's *acknowledged* result — the UI never claims success the runtime
didn't confirm.
"""

from flask import Blueprint, jsonify, request

from ..extensions import db
from ..models import Character, Device, EventLog, MediaAsset
from ..services.adapter import (
    get_adapter, default_device, resolve_runtime_device)
from ..services.device_client import DeviceError
from ..services.events import log_event
from shared import constants as C
from shared.schemas import ok, err

bp = Blueprint("control", __name__)


def _device():
    device_id = (request.get_json(silent=True) or {}).get("device_id") \
        or request.args.get("device_id")
    device, sel_err = resolve_runtime_device(device_id)
    return device, sel_err


def _device_or_err():
    device, sel_err = _device()
    if sel_err:
        code, msg = sel_err
        return None, (jsonify(err(code, msg)),
                      404 if code == "not_found" else 422)
    if not device:
        return None, (jsonify(err(C.ERR_NOT_FOUND, "no device")), 404)
    return device, None


def _call(fn, **kwargs):
    device, sel_err = _device()
    if sel_err:
        code, msg = sel_err
        status = 404 if code == "not_found" else 422
        return None, (jsonify(err(code, msg)), status)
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
    device, _ = _device()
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
    device, derr = _device_or_err()
    if derr:
        return derr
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
    device, derr = _device_or_err()
    if derr:
        return derr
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


# ---------------------------------------------------------------------------
# Character Control Center — canonical category controls (MM-020+)
# ---------------------------------------------------------------------------

def _deployed_asset_ids(adapter):
    """Asset ids present on the device (deployed index)."""
    return {e.get("asset_id") for e in
            adapter.assets().get("data", {}).get("assets", [])}


def _runtime_snapshot(adapter):
    """(runtime_state, playing_category, capabilities) — None-able."""
    try:
        st = adapter.status().get("data", {})
    except DeviceError:
        return None, None, {}
    anim = st.get("animation") or {}
    return (st.get("state"),
            anim.get("playing_category") or
            (st.get("playback") or {}).get("category"),
            adapter.capabilities().get("data", {}))


@bp.route("/control/categories")
def control_categories():
    """Control Center availability payload: every canonical media category
    with presentation metadata, per-character asset counts and per-category
    state. Generated from shared MEDIA_CATEGORIES — new categories appear
    automatically."""
    device, _ = _device()
    char_id = request.args.get("character_id") or \
        (device.active_character_id if device else None)

    assoc = {}
    if char_id:
        for a in MediaAsset.query.filter_by(
                character_id=char_id, enabled=True).all():
            assoc.setdefault(a.category, []).append(a)

    deployed_ids, reachable, capabilities = set(), False, {}
    runtime_state = playing_category = None
    if device:
        try:
            adapter = get_adapter(device)
            deployed_ids = _deployed_asset_ids(adapter)
            runtime_state, playing_category, capabilities = \
                _runtime_snapshot(adapter)
            reachable = True
        except DeviceError:
            pass

    categories = []
    for cat in C.MEDIA_CATEGORIES:
        pres = C.category_presentation(cat)
        items = assoc.get(cat, [])
        deployed = [a for a in items if a.id in deployed_ids]
        if not reachable:
            state = "unavailable"
        elif playing_category == cat:
            state = "playing"
        elif deployed:
            state = "ready"
        elif items:
            state = "undeployed"
        else:
            state = "empty"
        categories.append({**pres, "associated": len(items),
                           "deployed": len(deployed), "state": state})

    groups = []
    for g in C.MEDIA_CATEGORY_GROUPS:
        cats = [c for c in categories if c["group"] == g["id"]]
        if cats:
            cats.sort(key=lambda c: c["order"])
            groups.append({**g, "categories": cats})

    char = db.session.get(Character, char_id) if char_id else None
    return jsonify(ok({
        "groups": groups,
        "categories": categories,
        "character": char.to_dict() if char else None,
        "totals": {
            "associated": sum(len(v) for v in assoc.values()),
            "deployed": sum(c["deployed"] for c in categories),
        },
        "runtime": {"reachable": reachable, "state": runtime_state,
                    "playing_category": playing_category,
                    "capabilities": capabilities},
    }))


@bp.route("/control/categories/<category>/assets")
def control_category_assets(category):
    """Assets eligible for manual selection in a category — deployed flag
    distinguishes 'on device' from 'library only'."""
    if category not in C.MEDIA_CATEGORIES:
        return jsonify(err(C.ERR_VALIDATION, "unknown category")), 400
    device, _ = _device()
    char_id = request.args.get("character_id") or \
        (device.active_character_id if device else None)
    q = MediaAsset.query.filter_by(category=category, enabled=True)
    if char_id:
        q = q.filter_by(character_id=char_id)
    deployed_ids = set()
    if device:
        try:
            deployed_ids = _deployed_asset_ids(get_adapter(device))
        except DeviceError:
            pass
    assets = [{
        "id": a.id,
        "name": a.name,
        "asset_type": a.asset_type,
        "duration_sec": a.duration_sec,
        "width": a.width,
        "height": a.height,
        "file_ext": a.file_ext,
        "loop_eligible": a.loop_eligible,
        "deployed": a.id in deployed_ids,
        "preview_url": f"/media/file/{a.id}",
    } for a in q.order_by(MediaAsset.name).all()]
    return jsonify(ok({"category": category, "assets": assets}))


@bp.route("/control/category", methods=["POST"])
def trigger_category():
    """Trigger an animation category for the active character.

    selection=auto|random → the runtime picks (its selection logic);
    selection=manual      → asset_id required; the asset must belong to
                            the active character + category (no silent
                            substitution)."""
    p = request.get_json(force=True, silent=True) or {}
    device, derr = _device_or_err()
    if derr:
        return derr
    category = p.get("category")
    if category not in C.MEDIA_CATEGORIES:
        return jsonify(err(C.ERR_VALIDATION, "unknown category")), 400
    selection = p.get("selection", "auto")
    if selection not in ("auto", "random", "manual"):
        return jsonify(err(C.ERR_VALIDATION, "invalid selection mode")), 400
    char_id = p.get("character_id") or device.active_character_id
    asset_id = None
    if selection == "manual":
        asset_id = p.get("asset_id")
        if not asset_id:
            return jsonify(err(C.ERR_VALIDATION, "asset_id required")), 400
        asset = db.session.get(MediaAsset, asset_id)
        if not asset or asset.category != category or not asset.enabled:
            return jsonify(err(
                C.ERR_VALIDATION,
                "asset is not an enabled asset in this category")), 400
        if asset.character_id and char_id and \
                asset.character_id != char_id:
            return jsonify(err(
                C.ERR_VALIDATION,
                "asset belongs to a different character")), 400
    try:
        result = get_adapter(device).play_category(
            category, character_id=char_id, asset_id=asset_id,
            loop=bool(p.get("loop")), selection=selection)
    except DeviceError as e:
        log_event("api_error", f"category trigger failed: {e}",
                  severity="error", device_id=device.id)
        return jsonify(err(e.code, str(e))), 502
    if not result.get("ok", True):
        e = result.get("error", {})
        log_event("api_error",
                  f"category trigger refused: {e.get('message')}",
                  severity="warning", device_id=device.id)
        return jsonify(err(e.get("code", C.ERR_ASSET_MISSING),
                           e.get("message", "trigger refused"))), 502
    data = result.get("data", {})
    log_event("playback_started",
              f"category trigger {category}: "
              f"{data.get('asset_name') or asset_id}",
              device_id=device.id,
              data={"category": category, "selection": selection})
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
    device, derr = _device_or_err()
    if derr:
        return derr
    try:
        data = get_adapter(device).events().get("data", {})
        return jsonify(ok(data))
    except DeviceError as e:
        return jsonify(err(e.code, str(e))), 502
