"""Interaction Lab — Guest Interaction Engine control surface.

Mirrors the Audio Lab pattern: a device picker (interaction-capable
runtimes only), live status polling, manual arm/cancel, calibration,
detection tuning and simulation controls. Simulated provider output is
always labelled simulated.
"""

import logging

from flask import Blueprint, jsonify, render_template, request

from ..extensions import db
from ..models import Device, Experience
from ..services.adapter import get_adapter, selected_device
from ..services.device_client import DeviceError
from shared import constants as C
from shared.schemas import err, ok

bp = Blueprint("interaction", __name__)
log = logging.getLogger(__name__)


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
    exps = [{"id": e.id, "name": e.name}
            for e in Experience.query.order_by(Experience.name).all()]
    return render_template(
        "interaction.html",
        device_infos=infos,
        default_device_id=default["device"].id if default else "",
        states=C.INTERACTION_STATES,
        events=C.INTERACTION_EVENTS,
        speech_modes=C.SPEECH_MODES,
        speech_events=C.SPEECH_EVENTS,
        match_strategies=C.SPEECH_MATCH_STRATEGIES,
        experiences=exps,
        runtime_states=[s.lower() for s in C.RUNTIME_STATES])


def _ad(p=None):
    p = p or request.get_json(force=True, silent=True) or request.args
    device = (db.session.get(Device, p.get("device_id"))
              if p.get("device_id") else selected_device())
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
    except (DeviceError, AttributeError) as ex:
        return jsonify(err("device_error", str(ex))), 502
    # fault isolation: a devices-enumeration hiccup must not blank the
    # whole status (the picker reads "no capture devices" otherwise)
    try:
        d = ad.interaction_devices()
        dd = d.get("data", d) if isinstance(d, dict) else {}
    except (DeviceError, AttributeError):
        dd = {}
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
        # fetch a deep window THEN filter: VLC/lifecycle chatter floods
        # the shared ring — filtering the last 100 loses interaction
        # entries that are minutes old but still relevant
        r = ad.events(limit=500)
    except (DeviceError, AttributeError) as ex:
        return jsonify(err("device_error", str(ex))), 502
    dd = r.get("data", r) if isinstance(r, dict) else {}
    lim = int(p.get("limit", 100))
    evts = [ev for ev in (dd.get("events") or [])
            if (ev.get("event_type") or "").startswith("interaction.")]
    return jsonify(ok({"events": evts[-lim:]}))


# ---------------------------------------------------------------------------
# Voice Recognition — Speech Recognition Engine (v0.8). Same device picker;
# Studio configures/commissions — recognition and activation stay
# Runtime-owned.
# ---------------------------------------------------------------------------

def _speech_call(p, fn):
    ad, e = _ad(p)
    if e:
        return None, e
    try:
        return fn(ad), None
    except (DeviceError, AttributeError) as ex:
        # surfaced to the page AND the Studio log — silent proxy
        # failures made a transient timeout look like deleted data
        log.warning("speech proxy call failed (%s): %s",
                    getattr(fn, "__name__", "?"), ex)
        return None, (jsonify(err("device_error", str(ex))), 502)


@bp.route("/api/speech/status", methods=["GET"])
def api_speech_status():
    r, e = _speech_call(request.args, lambda ad: ad.speech_status())
    if e:
        return e
    return jsonify(r)


@bp.route("/api/speech/config", methods=["GET", "POST"])
def api_speech_config():
    p = request.get_json(force=True, silent=True) or {}
    src = p if request.method == "POST" else request.args
    r, e = _speech_call(src, lambda ad: ad.speech_config(
        p if request.method == "POST" else None))
    if e:
        return e
    return jsonify(r)


@bp.route("/api/speech/models", methods=["GET"])
def api_speech_models():
    r, e = _speech_call(request.args, lambda ad: ad.speech_models())
    if e:
        return e
    return jsonify(r)


@bp.route("/api/speech/mode", methods=["POST"])
def api_speech_mode():
    p = request.get_json(force=True, silent=True) or {}
    mode = p.get("mode")
    if mode not in C.SPEECH_MODES:
        return jsonify(err(C.ERR_VALIDATION,
                           f"mode must be one of {C.SPEECH_MODES}")), 400
    r, e = _speech_call(p, lambda ad: ad.speech_mode(mode))
    if e:
        return e
    return jsonify(r)


@bp.route("/api/speech/rules", methods=["GET", "PUT", "POST"])
def api_speech_rules():
    if request.method == "GET":
        r, e = _speech_call(request.args, lambda ad: ad.speech_rules())
        if e:
            return e
        return jsonify(r)
    p = request.get_json(force=True, silent=True) or {}
    if request.method == "PUT":
        r, e = _speech_call(
            p, lambda ad: ad.speech_set_rules(p.get("rules") or []))
    else:
        r, e = _speech_call(
            p, lambda ad: ad.speech_upsert_rule(p.get("rule") or p))
    if e:
        return e
    return jsonify(r)


@bp.route("/api/speech/rules/<rule_id>", methods=["DELETE"])
def api_speech_rule_delete(rule_id):
    p = request.get_json(force=True, silent=True) or request.args
    r, e = _speech_call(p, lambda ad: ad.speech_delete_rule(rule_id))
    if e:
        return e
    return jsonify(r)


@bp.route("/api/speech/test", methods=["POST"])
def api_speech_test():
    """Phrase-match diagnostics — never launches an experience."""
    p = request.get_json(force=True, silent=True) or {}
    if not p.get("text"):
        return jsonify(err(C.ERR_VALIDATION, "text required")), 400
    r, e = _speech_call(p, lambda ad: ad.speech_test(p["text"]))
    if e:
        return e
    return jsonify(r)


@bp.route("/api/speech/control", methods=["POST"])
def api_speech_control():
    """clear_transcript | clear_journal | reset recognizer."""
    p = request.get_json(force=True, silent=True) or {}
    r, e = _speech_call(
        p, lambda ad: ad.speech_control(p.get("action")))
    if e:
        return e
    return jsonify(r)


@bp.route("/api/speech/simulate", methods=["POST"])
def api_speech_simulate():
    """Scripted transcript injection — simulated provider only."""
    p = request.get_json(force=True, silent=True) or {}
    kw = dict(p.get("sim") or p)
    kw.pop("device_id", None)
    r, e = _speech_call(p, lambda ad: ad.speech_simulate(**kw))
    if e:
        return e
    return jsonify(r)


@bp.route("/api/speech/journal", methods=["GET"])
def api_speech_journal():
    r, e = _speech_call(
        request.args,
        lambda ad: ad.speech_journal(
            limit=int(request.args.get("limit", 100))))
    if e:
        return e
    return jsonify(r)


@bp.route("/api/speech/groups", methods=["GET"])
def api_speech_groups():
    """Encounter-sequence state — per-group history/cooldown/pending."""
    r, e = _speech_call(request.args, lambda ad: ad.speech_groups())
    if e:
        return e
    return jsonify(r)


@bp.route("/api/speech/groups/reset", methods=["POST"])
def api_speech_groups_reset():
    """Intentional operator reset of encounter history (one or all)."""
    p = request.get_json(force=True, silent=True) or {}
    r, e = _speech_call(
        p, lambda ad: ad.speech_groups_reset(p.get("group_id")))
    if e:
        return e
    return jsonify(r)


@bp.route("/api/speech/sequences", methods=["GET", "PUT", "POST"])
def api_speech_sequences():
    """Summoning sequences — specs + live progression state."""
    if request.method == "GET":
        r, e = _speech_call(request.args, lambda ad: ad.speech_sequences())
        if e:
            return e
        return jsonify(r)
    p = request.get_json(force=True, silent=True) or {}
    if request.method == "PUT":
        r, e = _speech_call(
            p, lambda ad: ad.speech_set_sequences(
                p.get("sequences") or []))
    else:
        r, e = _speech_call(
            p, lambda ad: ad.speech_upsert_sequence(
                p.get("sequence") or p))
    if e:
        return e
    return jsonify(r)


@bp.route("/api/speech/sequences/<sid>", methods=["DELETE"])
def api_speech_sequence_delete(sid):
    p = request.get_json(force=True, silent=True) or request.args
    r, e = _speech_call(p, lambda ad: ad.speech_delete_sequence(sid))
    if e:
        return e
    return jsonify(r)


@bp.route("/api/speech/sequences/reset", methods=["POST"])
def api_speech_sequence_reset():
    """Reset one sequence's progression + cooldowns (confirmed UI op)."""
    p = request.get_json(force=True, silent=True) or {}
    r, e = _speech_call(
        p, lambda ad: ad.speech_sequence_reset(p.get("sequence_id")))
    if e:
        return e
    return jsonify(r)
