from flask import Blueprint, jsonify, render_template, request

from ..extensions import db
from ..models import Device, Experience, ExperienceStep, MediaAsset
from ..services.adapter import get_adapter, default_device
from ..services.device_client import DeviceError
from ..services.events import log_event
from shared import constants as C
from shared.schemas import ok, err, require_fields

bp = Blueprint("experiences", __name__)


def validate_experience(exp):
    """Return list of validation problems (empty = valid)."""
    problems = []
    for i, step in enumerate(exp.steps):
        if step.action not in C.EXPERIENCE_ACTIONS:
            problems.append(f"step {i+1}: unknown action '{step.action}'")
            continue
        params = step.params_dict
        if step.action in C.MEDIA_ACTIONS:
            aid = params.get("asset_id")
            if not aid:
                problems.append(f"step {i+1}: missing asset_id")
            elif not db.session.get(MediaAsset, aid):
                problems.append(f"step {i+1}: asset {aid} not found")
        elif step.action == C.ACTION_SET_STATE:
            if params.get("state") not in C.RUNTIME_STATES:
                problems.append(f"step {i+1}: invalid state")
        elif step.action == C.ACTION_SET_VOLUME:
            v = params.get("volume")
            if v is None or not (0 <= int(v) <= 100):
                problems.append(f"step {i+1}: volume must be 0-100")
        elif step.action == C.ACTION_WAIT:
            if not isinstance(params.get("seconds"), (int, float)):
                problems.append(f"step {i+1}: wait requires 'seconds'")
    return problems


# -- pages ------------------------------------------------------------------

@bp.route("/")
def list_page():
    exps = Experience.query.order_by(Experience.name).all()
    return render_template("experiences.html", experiences=exps)


@bp.route("/<exp_id>")
def detail_page(exp_id):
    exp = db.session.get(Experience, exp_id)
    if not exp:
        return render_template("placeholder.html", title="Not found",
                               description="Experience does not exist.",
                               planned=[]), 404
    assets = MediaAsset.query.filter_by(enabled=True).all()
    devices = Device.query.all()
    return render_template(
        "experience_detail.html", experience=exp, assets=assets,
        devices=devices, actions=C.EXPERIENCE_ACTIONS,
        media_actions=C.MEDIA_ACTIONS, states=C.RUNTIME_STATES,
        problems=validate_experience(exp),
    )


# -- JSON API ---------------------------------------------------------------

@bp.route("/api", methods=["GET"])
def api_list():
    exps = Experience.query.order_by(Experience.name).all()
    return jsonify(ok({"experiences": [e.to_dict() for e in exps]}))


@bp.route("/api", methods=["POST"])
def api_create():
    p = request.get_json(force=True, silent=True) or {}
    missing = require_fields(p, ["name"])
    if missing:
        return jsonify(err(C.ERR_VALIDATION, "name required")), 400
    exp = Experience(name=p["name"], description=p.get("description", ""),
                     character_id=p.get("character_id") or None)
    db.session.add(exp)
    db.session.commit()
    return jsonify(ok({"experience": exp.to_dict()})), 201


@bp.route("/api/<exp_id>", methods=["PUT", "PATCH"])
def api_update(exp_id):
    exp = db.session.get(Experience, exp_id)
    if not exp:
        return jsonify(err(C.ERR_NOT_FOUND, "experience not found")), 404
    p = request.get_json(force=True, silent=True) or {}
    for f in ("name", "description", "character_id"):
        if f in p:
            setattr(exp, f, p[f])
    db.session.commit()
    return jsonify(ok({"experience": exp.to_dict()}))


@bp.route("/api/<exp_id>/duplicate", methods=["POST"])
def api_duplicate(exp_id):
    src = db.session.get(Experience, exp_id)
    if not src:
        return jsonify(err(C.ERR_NOT_FOUND, "experience not found")), 404
    copy = Experience(name=f"{src.name} (copy)", description=src.description,
                      character_id=src.character_id)
    db.session.add(copy)
    db.session.flush()
    for s in src.steps:
        db.session.add(ExperienceStep(
            experience_id=copy.id, order_index=s.order_index,
            action=s.action, params=s.params,
        ))
    db.session.commit()
    return jsonify(ok({"experience": copy.to_dict()})), 201


@bp.route("/api/<exp_id>", methods=["DELETE"])
def api_delete(exp_id):
    exp = db.session.get(Experience, exp_id)
    if not exp:
        return jsonify(err(C.ERR_NOT_FOUND, "experience not found")), 404
    db.session.delete(exp)
    db.session.commit()
    return jsonify(ok({"deleted": exp_id}))


@bp.route("/api/<exp_id>/steps", methods=["PUT"])
def api_steps_replace(exp_id):
    """Replace the full ordered step list (add/remove/reorder in one call)."""
    exp = db.session.get(Experience, exp_id)
    if not exp:
        return jsonify(err(C.ERR_NOT_FOUND, "experience not found")), 404
    p = request.get_json(force=True, silent=True) or {}
    steps = p.get("steps", [])
    if not isinstance(steps, list):
        return jsonify(err(C.ERR_VALIDATION, "steps must be a list")), 400
    ExperienceStep.query.filter_by(experience_id=exp_id).delete()
    for i, s in enumerate(steps):
        action = s.get("action", "")
        if action not in C.EXPERIENCE_ACTIONS:
            db.session.rollback()
            return jsonify(err(C.ERR_VALIDATION,
                               f"step {i+1}: unknown action '{action}'")), 400
        step = ExperienceStep(
            experience_id=exp_id, order_index=i, action=action,
        )
        step.params_dict = s.get("params", {})
        db.session.add(step)
    db.session.commit()
    exp = db.session.get(Experience, exp_id)
    problems = validate_experience(exp)
    return jsonify(ok({"experience": exp.to_dict(), "problems": problems}))


@bp.route("/api/<exp_id>/validate", methods=["GET"])
def api_validate(exp_id):
    exp = db.session.get(Experience, exp_id)
    if not exp:
        return jsonify(err(C.ERR_NOT_FOUND, "experience not found")), 404
    problems = validate_experience(exp)
    return jsonify(ok({"valid": not problems, "problems": problems}))


@bp.route("/api/<exp_id>/deploy", methods=["POST"])
def api_deploy(exp_id):
    exp = db.session.get(Experience, exp_id)
    if not exp:
        return jsonify(err(C.ERR_NOT_FOUND, "experience not found")), 404
    problems = validate_experience(exp)
    if problems:
        return jsonify(err(C.ERR_VALIDATION, "; ".join(problems))), 400
    p = request.get_json(force=True, silent=True) or {}
    device = (db.session.get(Device, p["device_id"]) if p.get("device_id")
              else default_device())
    if not device:
        return jsonify(err(C.ERR_NOT_FOUND, "no target device")), 404
    try:
        result = get_adapter(device).deploy_experience(exp.to_dict())
    except DeviceError as e:
        return jsonify(err(e.code, str(e))), 502
    log_event("experience_executed", f"experience {exp.name} deployed",
              device_id=device.id, data={"experience_id": exp.id})
    return jsonify(ok({"deployed": exp.id, "runtime": result.get("data", {})}))


@bp.route("/api/<exp_id>/execute", methods=["POST"])
def api_execute(exp_id):
    exp = db.session.get(Experience, exp_id)
    if not exp:
        return jsonify(err(C.ERR_NOT_FOUND, "experience not found")), 404
    problems = validate_experience(exp)
    if problems:
        return jsonify(err(C.ERR_VALIDATION, "; ".join(problems))), 400
    p = request.get_json(force=True, silent=True) or {}
    device = (db.session.get(Device, p["device_id"]) if p.get("device_id")
              else default_device())
    if not device:
        return jsonify(err(C.ERR_NOT_FOUND, "no target device")), 404
    try:
        result = get_adapter(device).execute_experience(
            experience_id=exp.id, experience=exp.to_dict())
    except DeviceError as e:
        return jsonify(err(e.code, str(e))), 502
    log_event("experience_executed", f"experience {exp.name} executed",
              device_id=device.id, data={"experience_id": exp.id})
    return jsonify(ok({"executed": exp.id, "runtime": result.get("data", {})}))


@bp.route("/api/stop", methods=["POST"])
def api_stop():
    p = request.get_json(force=True, silent=True) or {}
    device = (db.session.get(Device, p["device_id"]) if p.get("device_id")
              else default_device())
    if not device:
        return jsonify(err(C.ERR_NOT_FOUND, "no target device")), 404
    try:
        result = get_adapter(device).stop_experience()
    except DeviceError as e:
        return jsonify(err(e.code, str(e))), 502
    return jsonify(ok(result.get("data", {})))
