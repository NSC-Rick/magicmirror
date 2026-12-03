"""ESP32 Physical Effects Controller routes — registration, connection
test, identity/capabilities/diagnostics proxying, output + zone-map
configuration (validated before apply), live effect execution and the
hardware commissioning test surface."""
from flask import Blueprint, jsonify, request

from ..extensions import db
from ..models import Device, LightingZone
from ..services.esp32_client import (Esp32Error, get_esp32,
                                     validate_outputs, validate_zone_map)
from shared import constants as C
from shared.schemas import ok, err


bp = Blueprint("esp32", __name__)


def _device(did):
    d = db.session.get(Device, did)
    if not d or d.device_type != "esp32":
        return None
    return d


_HTTP_BY_CODE = {"unreachable": 502, "timeout": 504,
                 "bad_response": 502}


def _call(fn):
    """Adapter-call wrapper: maps Esp32Error to the shared envelope.
    Device-side failures keep the device error code so callers can
    distinguish connectivity/timeout/malformed/incompatible errors
    from Studio application errors."""
    try:
        return jsonify(fn()), None
    except Esp32Error as e:
        return jsonify(err(e.code, str(e))), \
            _HTTP_BY_CODE.get(e.code, 400)


# -- registration ---------------------------------------------------------------

@bp.route("/api/register", methods=["POST"])
def api_register():
    """Guided Add-Device: create an ESP32 record; commissioning_status
    starts 'uncommissioned' until test+identity succeed."""
    p = request.get_json(force=True, silent=True) or {}
    if not p.get("name") or (not p.get("host") and not p.get("simulated")):
        return jsonify(err(C.ERR_VALIDATION,
                           "name and host required")), 400
    d = Device(name=p["name"], host=p["host"],
               port=int(p.get("port", 80)),
               api_token=p.get("api_token", ""),
               mode="simulated" if p.get("simulated") else "live",
               device_type="esp32",
               hardware_platform=p.get("hardware_platform", "esp32-wroom-32"),
               commissioning_status="uncommissioned",
               notes=p.get("notes", ""))
    db.session.add(d)
    db.session.commit()
    return jsonify(ok({"device": d.to_dict()})), 201


@bp.route("/api/<did>/test-connection", methods=["POST"])
def api_test(did):
    d = _device(did)
    if not d:
        return jsonify(err(C.ERR_NOT_FOUND, "esp32 device not found")), 404
    resp, code = _call(lambda: get_esp32(d).identity())
    if code is None:
        payload = resp.get_json(silent=True) or {}
        ident = payload.get("data") or {}
        diagnostic = None
        if not isinstance(ident, dict) or "ok" not in payload:
            ident, diagnostic = {}, "malformed identity response"
        elif not ident.get("api_version"):
            diagnostic = "identity missing api_version"
        d.firmware_version = str(ident.get("firmware", ""))
        d.api_version = str(ident.get("api_version", ""))
        d.status = "online"
        # API compat: major version must match; malformed identity
        # counts as incompatible — never 500 on bad device payloads
        compat = diagnostic is None and \
            d.api_version.split(".")[0] == \
            C.LIGHTING_API_VERSION.split(".")[0]
        d.commissioning_status = ("commissioned" if compat
                                  else "incompatible")
        if not compat:
            d.status = "incompatible"
        from ..models.device import utcnow
        d.last_seen_at = utcnow()
        db.session.commit()
        data = dict(ident, compatible=compat,
                    expected_api_version=C.LIGHTING_API_VERSION)
        if diagnostic:
            data["diagnostic"] = diagnostic
        return jsonify(ok(data)), 200
    else:
        d.status = "offline"
        db.session.commit()
    return resp, code or 200


def _proxy(did, op):
    d = _device(did)
    if not d:
        return jsonify(err(C.ERR_NOT_FOUND, "esp32 device not found")), 404
    resp, code = _call(lambda: getattr(get_esp32(d), op)())
    if code is None:
        from ..models.device import utcnow
        d.status = "online"
        d.last_seen_at = utcnow()
        db.session.commit()
    return resp, code or 200


@bp.route("/api/<did>/identity")
def api_identity(did):
    return _proxy(did, "identity")


@bp.route("/api/<did>/capabilities")
def api_caps(did):
    return _proxy(did, "capabilities")


@bp.route("/api/<did>/status")
def api_status(did):
    return _proxy(did, "status")


@bp.route("/api/<did>/diagnostics")
def api_diag(did):
    return _proxy(did, "diagnostics")


@bp.route("/api/<did>/state")
def api_state(did):
    return _proxy(did, "state")


# -- configuration (desired -> validated -> applied; revisioned) -----------------

@bp.route("/api/<did>/config", methods=["GET", "POST"])
def api_config(did):
    d = _device(did)
    if not d:
        return jsonify(err(C.ERR_NOT_FOUND, "esp32 device not found")), 404
    if request.method == "GET":
        resp, code = _call(lambda: get_esp32(d).get_config())
        return resp, code or 200
    p = request.get_json(force=True, silent=True) or {}
    outputs = p.get("outputs", d.outputs_list)
    zone_map = p.get("zone_map", d.zone_map_list)
    # validate locally first — never push an invalid desired config
    errors = validate_outputs(outputs) + \
        validate_zone_map(zone_map, outputs)
    if errors:
        d.config_state = "failed"
        db.session.commit()
        return jsonify(err(C.ERR_VALIDATION, "; ".join(errors))), 400
    d.outputs_list = outputs
    d.zone_map_list = zone_map
    d.config_state = "pending"
    db.session.commit()
    resp, code = _call(lambda: get_esp32(d).apply_config(
        {"outputs": outputs, "zone_map": zone_map}))
    if code is None:
        d.config_revision = ((resp.get_json(silent=True) or {})
                             .get("data") or {}).get(
            "revision", d.config_revision)
        d.config_state = "synced"
    else:
        d.config_state = "failed"
    db.session.commit()
    return resp, code or 200


@bp.route("/api/<did>/zone-map", methods=["POST"])
def api_zone_map(did):
    """Convenience: map a Lighting Lab zone to an output pixel range."""
    d = _device(did)
    if not d:
        return jsonify(err(C.ERR_NOT_FOUND, "esp32 device not found")), 404
    p = request.get_json(force=True, silent=True) or {}
    if not db.session.get(LightingZone, p.get("zone_id", "")):
        return jsonify(err(C.ERR_NOT_FOUND, "unknown lighting zone")), 404
    zm = d.zone_map_list
    zm = [m for m in zm if m.get("zone_id") != p["zone_id"]]
    zm.append({"zone_id": p["zone_id"],
               "output_id": p.get("output_id", ""),
               "start": int(p.get("start", 0)),
               "end": int(p.get("end", 0)),
               "reversed": bool(p.get("reversed")),
               "shared": bool(p.get("shared"))})
    errors = validate_zone_map(zm, d.outputs_list)
    if errors:
        return jsonify(err(C.ERR_VALIDATION, "; ".join(errors))), 400
    d.zone_map_list = zm
    if d.config_state == "synced":
        d.config_state = "pending"
    db.session.commit()
    return jsonify(ok({"zone_map": zm, "config_state": d.config_state}))


# -- live execution + safety ------------------------------------------------------

@bp.route("/api/<did>/play", methods=["POST"])
def api_play(did):
    d = _device(did)
    if not d:
        return jsonify(err(C.ERR_NOT_FOUND, "esp32 device not found")), 404
    p = request.get_json(force=True, silent=True) or {}
    if not p.get("effect_type"):
        return jsonify(err(C.ERR_VALIDATION, "effect_type required")), 400
    resp, code = _call(lambda: get_esp32(d).play_effect(
        p["effect_type"], p.get("target", {}), p.get("params"),
        p.get("lease_ms", 30000)))
    if code is None:
        from ..services.esp32_client import lease_manager
        owner = lease_manager.owner_of(did)
        effect = ((resp.get_json(silent=True) or {})
                  .get("data") or {}).get("effect")
        if owner and effect:
            lease_manager.track(
                did, owner, {**effect, "target": p.get("target", {})})
    return resp, code or 200


@bp.route("/api/<did>/stop", methods=["POST"])
def api_stop(did):
    d = _device(did)
    if not d:
        return jsonify(err(C.ERR_NOT_FOUND, "esp32 device not found")), 404
    p = request.get_json(force=True, silent=True) or {}
    resp, code = _call(lambda: get_esp32(d).stop_effect(p.get("target")))
    return resp, code or 200


@bp.route("/api/<did>/alloff", methods=["POST"])
def api_alloff(did):
    d = _device(did)
    if not d:
        return jsonify(err(C.ERR_NOT_FOUND, "esp32 device not found")), 404
    resp, code = _call(lambda: get_esp32(d).all_off())
    if code is None:
        from ..services.esp32_client import lease_manager
        lease_manager.untrack(did)   # All Off clears renewal state too
    return resp, code or 200


@bp.route("/api/<did>/test", methods=["POST"])
def api_hwtest(did):
    d = _device(did)
    if not d:
        return jsonify(err(C.ERR_NOT_FOUND, "esp32 device not found")), 404
    p = request.get_json(force=True, silent=True) or {}
    pattern = p.get("pattern", "all_off")
    valid = ["all_off", "all_on", "red", "green", "blue", "pixel",
             "chase", "first_last", "zone_id", "gpio"]
    if pattern not in valid:
        return jsonify(err(C.ERR_VALIDATION,
                           f"pattern must be one of {valid}")), 400
    resp, code = _call(lambda: get_esp32(d).test_output(
        pattern, output_id=p.get("output_id"), pixel=p.get("pixel"),
        gpio=p.get("gpio"), brightness=p.get("brightness", 10)))
    return resp, code or 200


# -- commissioning checklist (owner-recorded; never auto-passed) ---------------

COMMISSIONING_STEPS = {
    "stage_a": [
        "firmware_built", "firmware_flashed", "wifi_connected",
        "device_registered", "auth_verified", "identity_retrieved",
        "capabilities_retrieved", "diagnostics_verified",
        "indicator_tested", "reboot_recovery_verified",
    ],
    "stage_b": [
        "power_wiring_verified", "output_configured",
        "rgb_channels_verified", "pixel_count_verified",
        "strip_direction_verified", "zone_mapping_verified",
        "first_effect_executed", "all_off_verified",
        "failsafe_verified", "config_persistence_verified",
    ],
}


@bp.route("/api/<did>/checklist", methods=["GET", "PUT"])
def api_checklist(did):
    d = _device(did)
    if not d:
        return jsonify(err(C.ERR_NOT_FOUND, "esp32 device not found")), 404
    if request.method == "GET":
        return jsonify(ok({"checklist": d.checklist_dict,
                           "steps": COMMISSIONING_STEPS}))
    p = request.get_json(force=True, silent=True) or {}
    state = d.checklist_dict
    for key, result in (p.get("results") or {}).items():
        all_steps = COMMISSIONING_STEPS["stage_a"] + \
            COMMISSIONING_STEPS["stage_b"]
        if key not in all_steps:
            return jsonify(err(C.ERR_VALIDATION,
                               f"unknown step '{key}'")), 400
        if result not in ("pass", "fail", "pending"):
            return jsonify(err(C.ERR_VALIDATION,
                               "result must be pass|fail|pending")), 400
        state[key] = result
    d.checklist_dict = state
    db.session.commit()
    return jsonify(ok({"checklist": state}))


# -- lease + ownership ------------------------------------------------------------

@bp.route("/api/<did>/lease/claim", methods=["POST"])
def api_lease_claim(did):
    d = _device(did)
    if not d:
        return jsonify(err(C.ERR_NOT_FOUND, "esp32 device not found")), 404
    p = request.get_json(force=True, silent=True) or {}
    owner = p.get("owner") or "studio-session"
    from ..services.esp32_client import lease_manager
    if not lease_manager.claim(d, owner):
        return jsonify(err(
            C.ERR_CONFLICT,
            f"controller owned by '{lease_manager.owner_of(did)}'")), 409
    return jsonify(ok({"owner": owner, "renew_interval_s": 10,
                       "lease_ms": 30000}))


@bp.route("/api/<did>/lease/release", methods=["POST"])
def api_lease_release(did):
    d = _device(did)
    if not d:
        return jsonify(err(C.ERR_NOT_FOUND, "esp32 device not found")), 404
    p = request.get_json(force=True, silent=True) or {}
    from ..services.esp32_client import lease_manager
    released = lease_manager.release(did, p.get("owner") or "studio-session")
    return jsonify(ok({"released": released}))


@bp.route("/api/<did>/lease/status")
def api_lease_status(did):
    from ..services.esp32_client import lease_manager
    return jsonify(ok({"owner": lease_manager.owner_of(did)}))


@bp.route("/api/<did>/restart", methods=["POST"])
def api_restart(did):
    d = _device(did)
    if not d:
        return jsonify(err(C.ERR_NOT_FOUND, "esp32 device not found")), 404
    resp, code = _call(lambda: get_esp32(d).restart())
    if code is None:
        d.status = "offline"
        db.session.commit()
    return resp, code or 200
