import json
from datetime import datetime, timezone

from flask import Blueprint, jsonify, render_template, request

from ..extensions import db
from ..models import (Device, Experience, ExperienceStep, MediaAsset,
                      LightingPreset)
from ..services.adapter import (
    get_adapter, resolve_runtime_device, selected_device)
from ..services.device_client import DeviceError
from ..services.events import log_event
from ..services.rehearsal import manager as rehearsal_manager
from shared import constants as C
from shared.experience_contract import validate_definition
from shared.experience_package import canonicalize_scene_refs
from shared.schemas import ok, err, require_fields

bp = Blueprint("experiences", __name__)


def _compiled_definition(exp, version=None):
    """Compose the versioned runtime definition from model + draft JSON."""
    d = exp.definition_dict or {}
    return {
        "experience": {
            "id": exp.id, "name": exp.name,
            "description": exp.description or "",
            "character_id": exp.character_id,
            "version": version if version is not None else exp.version,
            "tags": json.loads(exp.tags or "[]"),
            "intensity": exp.intensity or "standard",
            "entry_scene": d.get("entry_scene"),
            "activation": d.get("activation") or {},
            "capabilities_required":
                d.get("capabilities_required") or [],
            "capabilities_optional":
                d.get("capabilities_optional") or [],
            "max_duration_s": d.get("max_duration_s"),
            "cooldown_s": d.get("cooldown_s", 30),
            "vars": d.get("vars") or {},
            "audio_groups": d.get("audio_groups") or {},
            "audio_ducking": d.get("audio_ducking"),
            "published_at": datetime.now(timezone.utc).isoformat(),
        },
        "scenes": d.get("scenes") or [],
    }


def _resolvers():
    def asset_exists(aid):
        return db.session.get(MediaAsset, aid) is not None

    def effect_exists(name):
        return name in C.LIGHTING_EFFECTS or \
            db.session.query(LightingPreset).filter_by(name=name).first() \
            is not None

    def capability_available(cap):
        base = cap.split(":")[0]
        if base in ("media", "control"):
            return True
        if base in ("lighting", "physical"):
            return Device.query.filter_by(device_type="esp32").count() \
                > 0 or True   # sim fallback keeps it available
        if base in ("audio", "voice", "interaction"):
            return True       # simulated adapter always present
        return False
    def cue_duration(cue):
        """Known seconds for a cue (asset duration or sim_duration_ms);
        None when indeterminate (loops, event-driven)."""
        p = cue.get("params") or {}
        if p.get("loop") or str(cue.get("type", "")).endswith("loop"):
            return None
        if p.get("sim_duration_ms"):
            return p["sim_duration_ms"] / 1000.0
        if p.get("duration_s"):
            return float(p["duration_s"])
        aid = p.get("asset_id")
        if aid:
            a = db.session.get(MediaAsset, aid)
            if a and a.duration_sec:
                return float(a.duration_sec)
        return None
    return {"asset": asset_exists, "effect": effect_exists,
            "capability": capability_available, "duration": cue_duration}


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


@bp.route("/monitor")
def monitor_page():
    devices = [d for d in Device.query.order_by(Device.name).all()
               if (d.device_type or "runtime") == "runtime"]
    exps = (Experience.query
            .filter_by(kind="directed", status="published", enabled=True)
            .order_by(Experience.name).all())
    sel = selected_device()
    return render_template("experience_monitor.html", devices=devices,
                           experiences=exps,
                           selected_id=sel.id if sel else "")


@bp.route("/<exp_id>")
def detail_page(exp_id):
    exp = db.session.get(Experience, exp_id)
    if not exp:
        return render_template("placeholder.html", title="Not found",
                               description="Experience does not exist.",
                               planned=[]), 404
    assets = MediaAsset.query.filter_by(enabled=True).all()
    devices = Device.query.all()
    if (exp.kind or "sequence") == "directed":
        from shared.experience_contract import (
            ALL_CUE_TYPES, COMPLETION_META, CUE_ACTION_META, EVENT_TYPES,
            EXPERIENCE_STAGES, TRIGGER_META, TRIGGER_TYPES)
        from ..models import (AudioPreset, Character, LightingScene,
                              LightingZone)
        res = validate_definition(_compiled_definition(exp),
                                  resolve=_resolvers())
        effects = sorted(C.LIGHTING_EFFECTS) if isinstance(
            C.LIGHTING_EFFECTS, (list, dict)) else []
        presets = [p.name for p in
                   LightingPreset.query.order_by(LightingPreset.name).all()]
        return render_template(
            "experience_lab.html", experience=exp, assets=assets,
            devices=devices, defn=exp.definition_dict,
            cue_types=sorted(ALL_CUE_TYPES),
            action_meta=CUE_ACTION_META, trigger_meta=TRIGGER_META,
            completion_meta=COMPLETION_META,
            event_types=EVENT_TYPES, triggers=TRIGGER_TYPES,
            stages=EXPERIENCE_STAGES, effects=effects + presets,
            categories=C.MEDIA_CATEGORIES, errors=res["errors"],
            warnings=res["warnings"],
            characters=[{"id": c.id, "name": c.name}
                        for c in Character.query.order_by(
                            Character.name).all()],
            light_zones=[z.to_dict() for z in
                         LightingZone.query.order_by(
                             LightingZone.order_index).all()],
            light_presets=[p.to_dict() for p in
                           LightingPreset.query.order_by(
                               LightingPreset.name).all()],
            light_scenes=[sc.to_dict() for sc in
                          LightingScene.query.order_by(
                              LightingScene.name).all()],
            audio_presets=[p.to_dict() for p in
                           AudioPreset.query.order_by(
                               AudioPreset.name).all()],
            audio_buses=C.AUDIO_BUSES,
            bus_labels=C.AUDIO_BUS_LABELS,
            audio_assets=[a.to_dict() for a in assets
                          if a.asset_type in ("audio", "sound_effect")],
            asset_dicts=[a.to_dict() for a in assets])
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
                     character_id=p.get("character_id") or None,
                     kind=p.get("kind") or "sequence")
    db.session.add(exp)
    db.session.commit()
    return jsonify(ok({"experience": exp.to_dict()})), 201


@bp.route("/api/<exp_id>", methods=["PUT", "PATCH"])
def api_update(exp_id):
    exp = db.session.get(Experience, exp_id)
    if not exp:
        return jsonify(err(C.ERR_NOT_FOUND, "experience not found")), 404
    p = request.get_json(force=True, silent=True) or {}
    for f in ("name", "description", "character_id", "enabled",
              "intensity"):
        if f in p:
            setattr(exp, f, p[f])
    if "tags" in p:
        exp.tags = json.dumps(p["tags"] if isinstance(p["tags"], list)
                              else [])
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
    if (exp.kind or "sequence") == "directed":
        res = validate_definition(_compiled_definition(exp),
                                  resolve=_resolvers())
        return jsonify(ok({"valid": not res["errors"],
                           "errors": res["errors"],
                           "warnings": res["warnings"],
                           "problems": res["errors"] + res["warnings"]}))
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
    device, sel_err = resolve_runtime_device(p.get("device_id"))
    if sel_err:
        code, msg = sel_err
        return jsonify(err(code, msg)),             404 if code == "not_found" else 422
    ad = get_adapter(device)
    try:
        if (exp.kind or "sequence") == "directed":
            # directed exps deploy the published compiled definition —
            # never the editable draft (drafts may be invalid).
            if not exp.published_dict.get("scenes"):
                return jsonify(err(
                    C.ERR_VALIDATION,
                    "no published definition — publish first")), 400
            result = ad.deploy_definition(exp.published_dict)
        else:
            result = ad.deploy_experience(exp.to_dict())
    except DeviceError as e:
        return jsonify(err(e.code, str(e))), 502
    if isinstance(result, dict) and result.get("ok") is False:
        e2 = result.get("error") or {}
        return jsonify(err(e2.get("code", "deploy_failed"),
                           e2.get("message", "deploy failed"))), 400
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
    device, sel_err = resolve_runtime_device(p.get("device_id"))
    if sel_err:
        code, msg = sel_err
        return jsonify(err(code, msg)),             404 if code == "not_found" else 422
    ad = get_adapter(device)
    try:
        if (exp.kind or "sequence") == "directed":
            # directed exps execute the deployed published definition via
            # the director — the draft is never pushed to the runtime.
            if not exp.published_dict.get("scenes"):
                return jsonify(err(
                    C.ERR_VALIDATION,
                    "no published definition — publish first")), 400
            try:
                ad.deploy_definition(exp.published_dict)
            except DeviceError:
                pass                    # already deployed/active
            result = ad.director_start(experience_id=exp.id)
        else:
            result = ad.execute_experience(
                experience_id=exp.id, experience=exp.to_dict())
    except DeviceError as e:
        return jsonify(err(e.code, str(e))), 502
    if isinstance(result, dict) and result.get("ok") is False:
        e2 = result.get("error") or {}
        return jsonify(err(e2.get("code", "execute_failed"),
                           e2.get("message", "execute failed"))), 400
    log_event("experience_executed", f"experience {exp.name} executed",
              device_id=device.id, data={"experience_id": exp.id})
    return jsonify(ok({"executed": exp.id, "runtime": result.get("data", {})}))


@bp.route("/api/stop", methods=["POST"])
def api_stop():
    p = request.get_json(force=True, silent=True) or {}
    device, sel_err = resolve_runtime_device(p.get("device_id"))
    if sel_err:
        code, msg = sel_err
        return jsonify(err(code, msg)),             404 if code == "not_found" else 422
    try:
        result = get_adapter(device).stop_experience()
    except DeviceError as e:
        return jsonify(err(e.code, str(e))), 502
    return jsonify(ok(result.get("data", {})))


# =============================================================================
# Experience Lab — directed definitions, publication, rehearsal, monitor
# =============================================================================

@bp.route("/api/<exp_id>/definition", methods=["PUT"])
def api_definition_put(exp_id):
    """Replace the draft directed definition (entry/activation/scenes).

    Canonicalizes unambiguous scene references (display names / case
    variants → canonical ids) before storing — the same resolution the
    package importer applies. Ambiguous/unresolvable refs are kept
    verbatim and reported by validation: drafts may be invalid, but
    only the publish gate promotes them."""
    exp = db.session.get(Experience, exp_id)
    if not exp:
        return jsonify(err(C.ERR_NOT_FOUND, "experience not found")), 404
    p = request.get_json(force=True, silent=True) or {}
    d = p.get("definition", p)
    if not isinstance(d, dict) or "scenes" not in d:
        return jsonify(err(C.ERR_VALIDATION,
                           "definition.scenes required")), 400
    cref = canonicalize_scene_refs(d)
    exp.kind = "directed"
    if exp.status != "published":
        exp.status = "draft"
    exp.definition_dict = d
    db.session.commit()
    res = validate_definition(_compiled_definition(exp),
                              resolve=_resolvers())
    return jsonify(ok({"experience": exp.to_dict(),
                       "canonicalized": [
                           {"where": w, "from": o, "to": n}
                           for w, o, n in cref["rewrites"]],
                       "ambiguous": [{"where": w, "ref": r}
                                     for w, r in cref["ambiguous"]],
                       "errors": res["errors"],
                       "warnings": res["warnings"]}))


@bp.route("/api/<exp_id>/definition", methods=["GET"])
def api_definition_get(exp_id):
    exp = db.session.get(Experience, exp_id)
    if not exp:
        return jsonify(err(C.ERR_NOT_FOUND, "experience not found")), 404
    return jsonify(ok({"definition": exp.definition_dict,
                       "published": exp.published_dict,
                       "version": exp.version or 0}))


@bp.route("/api/<exp_id>/repair-scene-refs", methods=["POST"])
def api_repair_scene_refs(exp_id):
    """Non-destructively repair scene transition references in the draft
    definition: display-name and case-variant refs are rewritten to
    canonical scene ids; unresolvable refs are reported untouched."""
    exp = db.session.get(Experience, exp_id)
    if not exp:
        return jsonify(err(C.ERR_NOT_FOUND, "experience not found")), 404
    d = exp.definition_dict
    if not d.get("scenes"):
        return jsonify(err(C.ERR_VALIDATION,
                           "experience has no scene definition")), 400
    cref = canonicalize_scene_refs(d)
    if cref["rewrites"]:
        exp.definition_dict = d
        db.session.commit()
        log_event("experience_updated",
                  f"{exp.name}: {len(cref['rewrites'])} scene "
                  f"reference(s) repaired",
                  data={"experience_id": exp.id,
                        "rewrites": cref["rewrites"]})
    res = validate_definition(_compiled_definition(exp),
                              resolve=_resolvers())
    return jsonify(ok({
        "changed": bool(cref["rewrites"]),
        "rewrites": [{"where": w, "from": o, "to": n}
                     for w, o, n in cref["rewrites"]],
        "ambiguous": [{"where": w, "ref": r}
                      for w, r in cref["ambiguous"]],
        "missing": [{"where": w, "ref": r}
                    for w, r in cref["missing"]],
        "errors": res["errors"], "warnings": res["warnings"],
        "experience": exp.to_dict()}))


@bp.route("/api/<exp_id>/publish", methods=["POST"])
def api_publish(exp_id):
    """Validate -> bump version -> store published definition -> deploy."""
    exp = db.session.get(Experience, exp_id)
    if not exp:
        return jsonify(err(C.ERR_NOT_FOUND, "experience not found")), 404
    if exp.status == "archived":
        return jsonify(err(C.ERR_VALIDATION, "experience archived")), 400
    # Imported drafts carry unresolved-dependency markers — re-verify
    # (assets may have arrived since) before allowing publish.
    draft = exp.definition_dict or {}
    if draft.get("_import_unresolved"):
        still = _unresolved_still_missing(draft)
        if still:
            return jsonify(err(
                C.ERR_VALIDATION,
                "unresolved import dependencies: " + "; ".join(still),
                {"unresolved": draft["_import_unresolved"]})), 400
        draft.pop("_import_unresolved", None)
        exp.definition_dict = draft
        db.session.commit()
    exp.kind = "directed"
    version = (exp.version or 0) + 1
    defn = _compiled_definition(exp, version=version)
    res = validate_definition(defn, resolve=_resolvers())
    if res["errors"]:
        return jsonify(err(C.ERR_VALIDATION,
                           "; ".join(res["errors"][:6]),
                           {"errors": res["errors"],
                            "warnings": res["warnings"]})), 400
    # retain last 5 published versions for rollback
    history = json.loads(exp.history or "[]")
    if exp.published_definition:
        history.append({"version": exp.version,
                        "definition": exp.published_dict})
    exp.history = json.dumps(history[-5:])
    exp.version = version
    exp.published_definition = json.dumps(defn)
    exp.status = "published"
    db.session.commit()
    # deploy to target runtime if requested/possible
    p = request.get_json(force=True, silent=True) or {}
    deployed, sync = None, "pending"
    device, sel_err = resolve_runtime_device(p.get("device_id"))
    if sel_err:
        code, msg = sel_err
        return jsonify(err(code, msg)), \
            404 if code == "not_found" else 422
    if device:
        try:
            r = get_adapter(device).deploy_definition(defn)
            deployed = r.get("data", r)
            sync = "synced" if r.get("ok", True) else "failed"
        except (DeviceError, AttributeError) as e:
            sync = "failed"
            deployed = {"error": str(e)}
    exp.sync_state = sync
    db.session.commit()
    log_event("experience_executed",
              f"{exp.name} published as v{version}",
              device_id=device.id if device else None,
              data={"experience_id": exp.id, "version": version,
                    "warnings": res["warnings"]})
    return jsonify(ok({"experience": exp.to_dict(),
                       "version": version, "sync_state": sync,
                       "deployed": deployed,
                       "warnings": res["warnings"]}))


@bp.route("/api/<exp_id>/rollback", methods=["POST"])
def api_rollback(exp_id):
    exp = db.session.get(Experience, exp_id)
    if not exp:
        return jsonify(err(C.ERR_NOT_FOUND, "experience not found")), 404
    history = json.loads(exp.history or "[]")
    if not history:
        return jsonify(err(C.ERR_NOT_FOUND, "no prior version")), 404
    prev = history.pop()
    exp.history = json.dumps(history)
    exp.published_definition = json.dumps(prev["definition"])
    exp.version = prev["version"]
    exp.status = "published"
    exp.sync_state = "pending"
    db.session.commit()
    return jsonify(ok({"experience": exp.to_dict(),
                       "version": exp.version}))


@bp.route("/api/<exp_id>/archive", methods=["POST"])
def api_archive(exp_id):
    exp = db.session.get(Experience, exp_id)
    if not exp:
        return jsonify(err(C.ERR_NOT_FOUND, "experience not found")), 404
    exp.status = "archived"
    db.session.commit()
    return jsonify(ok({"experience": exp.to_dict()}))


@bp.route("/api/<exp_id>/launch", methods=["POST"])
def api_launch(exp_id):
    """Deploy published definition (if needed) + start on the device."""
    exp = db.session.get(Experience, exp_id)
    if not exp or exp.status != "published":
        return jsonify(err(C.ERR_VALIDATION,
                           "experience must be published first")), 400
    p = request.get_json(force=True, silent=True) or {}
    device, sel_err = resolve_runtime_device(p.get("device_id"))
    if sel_err:
        code, msg = sel_err
        return jsonify(err(code, msg)),             404 if code == "not_found" else 422
    ad = get_adapter(device)
    try:
        r = ad.deploy_definition(exp.published_dict)
        if not r.get("ok", True):
            return jsonify(r), 400
        res = ad.director_start(experience_id=exp.id,
                                scene_id=p.get("scene_id"))
    except (DeviceError, AttributeError) as e:
        return jsonify(err("device_error", str(e))), 502
    if not res.get("ok", True):
        return jsonify(res), 400
    log_event("experience_executed",
              f"{exp.name} v{exp.version} launched",
              device_id=device.id,
              data={"experience_id": exp.id})
    return jsonify(ok({"launched": exp.id,
                       "runtime": res.get("data", res)})), 202


@bp.route("/api/monitor", methods=["GET"])
def api_monitor():
    """Execution Monitor snapshot — runtime + director state."""
    p = request.args
    device, sel_err = resolve_runtime_device(p.get("device_id"))
    if sel_err:
        code, msg = sel_err
        return jsonify(err(code, msg)),             404 if code == "not_found" else 422
    if (device.device_type or "runtime") != "runtime":
        return jsonify(err("unsupported_device",
                           "monitor requires a runtime device — "
                           f"'{device.name}' is a lighting controller")), 422
    ad = get_adapter(device)
    try:
        st = ad.status()
        ds = ad.director_status()
        ev = ad.events(limit=30)
        audio = ad.audio_status() if hasattr(ad, "audio_status") else {}
    except (DeviceError, AttributeError) as e:
        return jsonify(err("device_error", str(e))), 502
    return jsonify(ok({"device": {"id": device.id, "name": device.name,
                                  "mode": device.mode},
                       "runtime": st.get("data", st),
                       "director": ds.get("data", ds).get("director"),
                       "events": ev.get("data", ev).get("events", []),
                       "audio": audio.get("data", audio).get("audio")}))


@bp.route("/api/monitor/<action>", methods=["POST"])
def api_monitor_action(action):
    if action not in ("start", "abort", "depart", "estop", "event"):
        return jsonify(err(C.ERR_NOT_FOUND, "unknown action")), 404
    p = request.get_json(force=True, silent=True) or {}
    device, sel_err = resolve_runtime_device(p.get("device_id"))
    if sel_err:
        code, msg = sel_err
        return jsonify(err(code, msg)),             404 if code == "not_found" else 422
    if (device.device_type or "runtime") != "runtime":
        return jsonify(err("unsupported_device",
                           "monitor requires a runtime device — "
                           f"'{device.name}' is a lighting controller")), 422
    ad = get_adapter(device)
    try:
        if action == "start":
            r = ad.director_start(experience_id=p.get("experience_id"),
                                  scene_id=p.get("scene_id"))
        elif action == "abort":
            r = ad.director_abort()
        elif action == "depart":
            r = ad.director_depart()
        elif action == "estop":
            r = ad.director_estop(p.get("reason", "studio e-stop"))
        else:
            r = ad.director_event(p.get("event") or {})
    except (DeviceError, AttributeError) as e:
        return jsonify(err("device_error", str(e))), 502
    return jsonify(r)


# -- Rehearsal Mode (isolated; simulated subsystems only) ---------------------

@bp.route("/api/rehearse", methods=["POST"])
def api_rehearse_start():
    p = request.get_json(force=True, silent=True) or {}
    exp = db.session.get(Experience, p.get("experience_id") or "")
    if not exp:
        return jsonify(err(C.ERR_NOT_FOUND, "experience not found")), 404
    defn = (exp.published_dict if p.get("published")
            else _compiled_definition(exp))
    res = validate_definition(defn)
    if res["errors"]:
        return jsonify(err(C.ERR_VALIDATION,
                           "; ".join(res["errors"][:5]))), 400
    s = rehearsal_manager.create(
        defn, scene_id=p.get("scene_id"),
        unavailable=p.get("unavailable") or [],
        rng_seed=p.get("seed", 1))
    try:
        out = s.start()
    except Exception as e:
        rehearsal_manager.close(s.id)
        return jsonify(err("rehearsal_error", str(e))), 400
    return jsonify(ok({"session": s.id, "started": out,
                       "simulated": True})), 201


@bp.route("/api/rehearse/<sid>/<action>", methods=["POST"])
def api_rehearse_action(sid, action):
    s = rehearsal_manager.get(sid)
    if not s:
        return jsonify(err(C.ERR_NOT_FOUND, "session not found")), 404
    p = request.get_json(force=True, silent=True) or {}
    if action == "tick":
        return jsonify(ok({"snapshot": s.tick(p.get("dt_ms", 100))}))
    if action == "inject":
        return jsonify(ok(s.inject(p.get("event") or {})))
    if action == "pause":
        s.paused = True
        return jsonify(ok({"paused": True}))
    if action == "resume":
        s.paused = False
        return jsonify(ok({"paused": False}))
    if action == "subsystem":
        s.set_available(p.get("name"), bool(p.get("available", True)))
        return jsonify(ok({"subsystem": p.get("name"),
                           "available": p.get("available", True)}))
    if action == "abort":
        return jsonify(ok(s.director.abort("rehearsal abort") or
                          {"aborted": False}))
    if action == "stop":
        s.director.shutdown()
        rehearsal_manager.close(s.id)
        return jsonify(ok({"closed": sid}))
    return jsonify(err(C.ERR_NOT_FOUND, "unknown action")), 404


@bp.route("/api/rehearse/<sid>/state", methods=["GET"])
def api_rehearse_state(sid):
    s = rehearsal_manager.get(sid)
    if not s:
        return jsonify(err(C.ERR_NOT_FOUND, "session not found")), 404
    return jsonify(ok({"snapshot": s.director.snapshot(),
                       "clock_s": s.clock, "paused": s.paused,
                       "simulated": True}))


@bp.route("/api/rehearse/<sid>/log", methods=["GET"])
def api_rehearse_log(sid):
    s = rehearsal_manager.get(sid)
    if not s:
        return jsonify(err(C.ERR_NOT_FOUND, "session not found")), 404
    return jsonify(ok({"events": s.log(
        limit=int(request.args.get("limit", 200)),
        severity=request.args.get("severity"),
        etype=request.args.get("type")), "simulated": True}))


# =============================================================================
# Experience Packages — portable JSON import/export (v0.7+)
# =============================================================================

import re
import time
import uuid
from pathlib import Path

from shared.experience_package import (
    PACKAGE_JSON_SCHEMA, PACKAGE_VERSION, analyze_package,
    build_package, collect_asset_refs, parse_package)

# staged imports awaiting explicit user confirmation (token -> payload);
# TTL-guarded, in-memory only — nothing is written before confirm.
_staged_imports = {}
_STAGED_TTL_S = 1800


def _package_resolvers():
    def asset_by_name(name):
        if not name:
            return None
        m = MediaAsset.query.filter_by(name=name).first() \
            or db.session.get(MediaAsset, name)
        if not m:
            return None
        d = m.to_dict()
        d["asset_id"] = m.id
        return d
    r = _resolvers()
    r["asset_by_name"] = asset_by_name
    return r


def _unresolved_still_missing(draft):
    """Re-verify an imported draft's unresolved marker — dependencies
    may have arrived since import."""
    res = _package_resolvers()
    refs = collect_asset_refs(draft)
    missing = []
    for aid in sorted(refs["asset_ids"]):
        if not res["asset"](aid) and not res["asset_by_name"](aid):
            missing.append(f"asset {aid}")
    for clip in sorted(refs["clips"]):
        if not res["asset_by_name"](clip):
            missing.append(f"clip {clip}")
    for cap in (draft.get("_import_unresolved") or {}).get(
            "capabilities") or []:
        if not res["capability"](cap):
            missing.append(f"capability {cap}")
    return missing


def _prune_staged():
    now = time.time()
    for tok in [t for t, s in _staged_imports.items()
                if now - s["at"] > _STAGED_TTL_S]:
        _staged_imports.pop(tok, None)


@bp.route("/api/package/schema", methods=["GET"])
def api_package_schema():
    """Machine-readable JSON Schema — downloadable for external
    authoring tools."""
    return jsonify(PACKAGE_JSON_SCHEMA)


@bp.route("/api/package/guide", methods=["GET"])
def api_package_guide():
    """The human-readable authoring guide (markdown)."""
    path = Path(__file__).resolve().parent.parent.parent / \
        "docs" / "experience-package-format.md"
    if not path.exists():
        return jsonify(err(C.ERR_NOT_FOUND,
                           "authoring guide not installed")), 404
    return path.read_text(), 200, {"Content-Type": "text/markdown"}


@bp.route("/api/<exp_id>/export", methods=["GET"])
def api_package_export(exp_id):
    """Export an experience (draft or published definition) as a
    portable package."""
    exp = db.session.get(Experience, exp_id)
    if not exp:
        return jsonify(err(C.ERR_NOT_FOUND, "experience not found")), 404
    from ..models import Character
    defn = exp.definition_dict or {}
    if request.args.get("which", "draft") == "published":
        # strip the compiled wrapper — packages carry the draft shape
        defn = {k: v for k, v in (exp.published_dict or {}).items()
                if k != "experience"} or defn
    char = None
    if exp.character_id:
        c = db.session.get(Character, exp.character_id)
        if c:
            char = {"id": c.id, "name": c.name,
                    "title": getattr(c, "title", "") or "",
                    "character_type":
                        getattr(c, "character_type", "") or "",
                    "signature_color":
                        getattr(c, "signature_color", "") or ""}

    def asset_lookup(aid):
        m = db.session.get(MediaAsset, aid)
        return m.to_dict() if m else None

    pkg = build_package(
        {"id": exp.id, "name": exp.name,
         "description": exp.description,
         "character_id": exp.character_id,
         "kind": exp.kind or "directed",
         "version": exp.version or 0,
         "tags": json.loads(exp.tags or "[]"),
         "intensity": exp.intensity},
        defn, character=char, asset_lookup=asset_lookup,
        version=exp.version or 0)
    body = json.dumps(pkg, indent=2)
    safe = re.sub(r"[^a-z0-9._-]+", "-", (exp.name or "exp").lower()) \
        .strip("-")
    return body, 200, {
        "Content-Type": "application/json",
        "Content-Disposition":
            f'attachment; filename="{safe}.mmpkg.json"'}


@bp.route("/api/package/import", methods=["POST"])
def api_package_import():
    """Stage an import: parse → schema + choreography validation →
    asset/capability resolution → conflict detection → preview.
    Writes NOTHING — confirm is a separate explicit step."""
    _prune_staged()
    text = None
    f = request.files.get("file")
    if f:
        text = f.read().decode("utf-8", "replace")
    else:
        p = request.get_json(force=True, silent=True)
        if isinstance(p, dict) and p.get("package"):
            pkg = p["package"]
            text = json.dumps(pkg)
        else:
            text = request.get_data(as_text=True)
    pkg, e = parse_package(text or "")
    if e:
        return jsonify(err(C.ERR_VALIDATION, e)), 400
    report = analyze_package(pkg, resolve=_package_resolvers())
    if report["errors"]:
        return jsonify(err(C.ERR_VALIDATION,
                           "; ".join(report["errors"]),
                           {"errors": report["errors"],
                            "warnings": report["warnings"]})), 400

    # conflict detection — same package id or same name already exists
    exp_meta = pkg.get("experience") or {}
    conflicts = {}
    if exp_meta.get("id"):
        hit = db.session.get(Experience, exp_meta["id"])
        if hit:
            conflicts["id"] = {"experience_id": hit.id,
                               "name": hit.name, "status": hit.status}
    name_hit = Experience.query.filter_by(
        name=exp_meta.get("name")).first()
    if name_hit and name_hit.id != (conflicts.get("id") or {}).get(
            "experience_id"):
        conflicts["name"] = {"experience_id": name_hit.id,
                             "name": name_hit.name,
                             "status": name_hit.status}

    token = uuid.uuid4().hex[:16]
    _staged_imports[token] = {"pkg": pkg, "report": report,
                              "at": time.time()}
    return jsonify(ok({"token": token, "summary": report["summary"],
                       "warnings": report["warnings"],
                       "unresolved": report["unresolved"],
                       "conflicts": conflicts,
                       "can_import": True}))


@bp.route("/api/package/import/confirm", methods=["POST"])
def api_package_import_confirm():
    """Commit a staged import — transactional, draft-only, never
    published. modes: new | revision | cancel."""
    p = request.get_json(force=True, silent=True) or {}
    tok = p.get("token")
    staged = _staged_imports.pop(tok, None)
    if not staged:
        return jsonify(err(C.ERR_NOT_FOUND,
                           "import preview expired or unknown")), 404
    mode = p.get("mode", "new")
    if mode == "cancel":
        return jsonify(ok({"cancelled": True}))
    pkg, report = staged["pkg"], staged["report"]
    if report["errors"] or not report["definition"]:
        return jsonify(err(C.ERR_VALIDATION,
                           "staged package failed validation — re-run "
                           "import")), 400
    defn = report["definition"]
    exp_meta = pkg.get("experience") or {}
    unresolved = report["unresolved"]
    if unresolved["assets"] or unresolved["capabilities"]:
        defn = dict(defn)
        defn["_import_unresolved"] = unresolved
    from ..models import Character
    try:
        if mode == "revision":
            target = db.session.get(Experience, p.get("target_id") or
                                    exp_meta.get("id") or "")
            if not target:
                return jsonify(err(C.ERR_NOT_FOUND,
                                   "revision target not found")), 404
            if (target.status or "draft") == "published":
                return jsonify(err(
                    C.ERR_VALIDATION,
                    "target is published — import as new instead, or "
                    "unpublish first")), 409
            target.definition_dict = defn
            target.kind = "directed"
            target.sync_state = "pending"
            db.session.commit()
            log_event("experience_executed",
                      f"{target.name} draft replaced by package import",
                      data={"experience_id": target.id})
            return jsonify(ok({"experience": target.to_dict(),
                               "mode": "revision",
                               "unresolved": unresolved})), 201
        # mode == "new" — fresh draft, character bound only if present
        char_id = exp_meta.get("character_id")
        if char_id and not db.session.get(Character, char_id):
            char_id = None
        exp = Experience(
            name=p.get("name") or exp_meta.get("name") or
            "Imported experience",
            description=exp_meta.get("description") or "",
            character_id=char_id,
            kind="directed", status="draft",
            tags=json.dumps(exp_meta.get("tags") or []),
            intensity=exp_meta.get("intensity") or "standard")
        exp.definition_dict = defn
        db.session.add(exp)
        db.session.commit()
        log_event("experience_executed",
                  f"{exp.name} imported from package",
                  data={"experience_id": exp.id,
                        "unresolved": unresolved})
        return jsonify(ok({"experience": exp.to_dict(), "mode": "new",
                           "unresolved": unresolved,
                           "warnings": report["warnings"]})), 201
    except Exception as e:
        db.session.rollback()
        return jsonify(err(C.ERR_INTERNAL,
                           f"import failed, nothing written: {e}")), 500


# =============================================================================
# Production Reports — storyboard, script & technical cue sheet (v0.9)
# =============================================================================

@bp.route("/<exp_id>/report")
def report_page(exp_id):
    """Printable production report preview. Query params:
    type=storyboard|script|cuesheet  which=draft|published|auto
    paper=letter|a4  layout=standard|annotated|compact"""
    from shared.production_report import LAYOUTS, PAPERS, REPORT_TYPES
    from ..services.reports import report_for
    exp = db.session.get(Experience, exp_id)
    if not exp or (exp.kind or "sequence") != "directed":
        return render_template("placeholder.html", title="Not found",
                               description="Directed experience not found.",
                               planned=[]), 404
    rtype = request.args.get("type", "storyboard")
    if rtype not in REPORT_TYPES:
        rtype = "storyboard"
    which = request.args.get("which", "auto")
    if which not in ("auto", "draft", "published"):
        which = "auto"
    paper = request.args.get("paper", "letter")
    if paper not in PAPERS:
        paper = "letter"
    layout = request.args.get("layout", "annotated")
    if layout not in LAYOUTS:
        layout = "annotated"
    report = report_for(exp, which)
    return render_template(
        "report.html", report=report, rtype=rtype, which=which,
        paper=paper, layout=layout, paper_label=PAPERS[paper],
        report_types=REPORT_TYPES, _MISSING="not recorded")


@bp.route("/api/<exp_id>/report")
def api_report(exp_id):
    """The production report model as JSON — same data the printable
    views render."""
    from ..services.reports import report_for
    exp = db.session.get(Experience, exp_id)
    if not exp or (exp.kind or "sequence") != "directed":
        return jsonify(err(C.ERR_NOT_FOUND,
                           "directed experience not found")), 404
    which = request.args.get("which", "auto")
    if which not in ("auto", "draft", "published"):
        which = "auto"
    report = report_for(exp, which)
    # strip non-serializable helper keys
    for s in report["scenes"]:
        for r in s["cues"]:
            r.pop("_params", None)
    return jsonify(ok({"report": report}))


