import json
import os
import uuid

from flask import (
    Blueprint, jsonify, render_template, request, send_file,
)

from ..extensions import db
from ..models import Character, CharacterResponse, ExperienceStep, MediaAsset
from ..services import media_inspect
from ..services.adapter import (
    get_adapter, default_device, resolve_runtime_device)
from ..services.device_client import DeviceError
from ..services.events import log_event
from ..services.storage import get_storage, safe_filename, sha256_file
from shared import constants as C
from shared.schemas import ok, err


bp = Blueprint("media", __name__)

EXT_TO_TYPE = {}
for t, exts in C.ALLOWED_UPLOAD_EXTENSIONS.items():
    for e in exts:
        EXT_TO_TYPE[e] = t


def _detect_type(ext):
    return EXT_TO_TYPE.get(ext, "video")


def _serialize(asset):
    return asset.to_dict()


# -- pages ------------------------------------------------------------------

@bp.route("/")
def library_page():
    from ..models import Device
    assets = MediaAsset.query.order_by(MediaAsset.uploaded_at.desc()).all()
    characters = Character.query.filter_by(status="active").all()
    runtimes = [d for d in Device.query.order_by(Device.name).all()
                if (d.device_type or "runtime") == "runtime"]
    return render_template(
        "media.html", assets=assets, characters=characters,
        categories=C.MEDIA_CATEGORIES, asset_types=C.ASSET_TYPES,
        runtime_devices=runtimes,
    )


@bp.route("/file/<asset_id>")
def serve_file(asset_id):
    asset = db.session.get(MediaAsset, asset_id)
    if not asset:
        return "not found", 404
    path = get_storage().path_for(asset.storage_path)
    if not os.path.exists(path):
        return "file missing", 404
    return send_file(path, mimetype=asset.mime_type or None)


@bp.route("/raw/<path:key>")
def serve_raw(key):
    """Serve a stored blob by key (character portraits, reference sheets)."""
    try:
        path = get_storage().path_for(key)
    except Exception:
        return "invalid key", 400
    if not os.path.exists(path):
        return "not found", 404
    return send_file(path)


# -- JSON API ---------------------------------------------------------------

def _runtime_deployed_ids(device):
    """Asset ids present on the device's index — the same authoritative
    deployment check the Control Center uses. Returns None when the
    runtime is unreachable (status unknown, not 'not deployed')."""
    if not device:
        return None
    try:
        return {e.get("asset_id") for e in
                get_adapter(device).assets()
                .get("data", {}).get("assets", [])}
    except DeviceError:
        return None


@bp.route("/api", methods=["GET"])
def api_list():
    q = MediaAsset.query
    char_id = request.args.get("character_id")
    category = request.args.get("category")
    asset_type = request.args.get("asset_type")
    search = request.args.get("q", "").strip()
    if char_id:
        q = q.filter_by(character_id=char_id)
    if category:
        q = q.filter_by(category=category)
    if asset_type:
        q = q.filter_by(asset_type=asset_type)
    assets = q.order_by(MediaAsset.uploaded_at.desc()).all()
    if search:
        s = search.lower()
        assets = [a for a in assets
                  if s in (a.name or "").lower()
                  or s in (a.original_filename or "").lower()
                  or s in " ".join(a.tags_list).lower()]
    deployed_ids = _runtime_deployed_ids(default_device())
    out = []
    for a in assets:
        d = _serialize(a)
        d["deployed"] = (None if deployed_ids is None
                         else a.id in deployed_ids)
        out.append(d)
    return jsonify(ok({"assets": out,
                       "runtime": {"reachable": deployed_ids is not None}}))


@bp.route("/api/upload", methods=["POST"])
def api_upload():
    f = request.files.get("file")
    if not f or not f.filename:
        return jsonify(err(C.ERR_VALIDATION, "no file provided")), 400

    original = safe_filename(f.filename)
    ext = "." + original.rsplit(".", 1)[-1].lower() if "." in original else ""
    if ext not in C.ALLOWED_EXTENSIONS:
        return jsonify(err(
            C.ERR_VALIDATION,
            f"unsupported file type '{ext}'; allowed: "
            + ", ".join(sorted(C.ALLOWED_EXTENSIONS)),
        )), 400

    asset_id = uuid.uuid4().hex
    key = f"{asset_id}{ext}"
    storage = get_storage()
    storage.save_stream(f.stream, key)
    path = storage.path_for(key)

    checksum = sha256_file(path)
    size = os.path.getsize(path)
    meta = media_inspect.inspect(path)

    character_id = request.form.get("character_id") or None
    if character_id and not db.session.get(Character, character_id):
        character_id = None

    tags = request.form.get("tags", "")
    try:
        tags_list = json.loads(tags) if tags.startswith("[") else \
            [t.strip() for t in tags.split(",") if t.strip()]
    except ValueError:
        tags_list = []

    asset = MediaAsset(
        id=asset_id,
        character_id=character_id,
        name=request.form.get("name") or original,
        description=request.form.get("description", ""),
        asset_type=request.form.get("asset_type") or _detect_type(ext),
        category=request.form.get("category", ""),
        original_filename=f.filename,
        file_ext=ext,
        mime_type=f.mimetype or "",
        file_size=size,
        duration_sec=meta["duration_sec"],
        width=meta["width"],
        height=meta["height"],
        orientation=meta["orientation"],
        codec=meta["codec"],
        audio_codec=meta["audio_codec"],
        frame_rate=meta["frame_rate"],
        aspect_ratio=meta["aspect_ratio"],
        has_audio=meta["has_audio"],
        loop_eligible=request.form.get("loop_eligible", "true") != "false",
        storage_path=key,
        checksum_sha256=checksum,
    )
    asset.tags_list = tags_list
    db.session.add(asset)
    db.session.commit()
    log_event("asset_upload", f"asset uploaded: {asset.name}",
              data={"asset_id": asset.id, "size": size})
    return jsonify(ok({"asset": _serialize(asset)})), 201


# -- editing + runtime metadata sync ------------------------------------------

# Fields that live in the on-device asset index meta — a change to any of
# these on a deployed asset requires a metadata sync (no file retransfer).
SYNC_FIELDS = ("name", "category", "character_id", "enabled",
               "loop_eligible", "asset_type", "audio_bus",
               "default_gain", "is_dialogue")
AUDIO_EDIT_FIELDS = ("sample_rate", "channels")


def _meta_payload(asset):
    return {
        "name": asset.name,
        "category": asset.category or "",
        "character_id": asset.character_id or "",
        "enabled": bool(asset.enabled),
        "loop_eligible": bool(asset.loop_eligible),
        "asset_type": asset.asset_type,
        "audio_bus": asset.audio_bus or "",
        "default_gain": asset.default_gain
        if asset.default_gain is not None else 100,
        "is_dialogue": bool(asset.is_dialogue),
        "duration_sec": asset.duration_sec,
    }


def _references(asset_id):
    """Local references (responses + experience steps) — surfaced to the
    operator as a warning when reassigning the asset."""
    responses = CharacterResponse.query.filter_by(
        media_asset_id=asset_id).count()
    steps = sum(1 for s in ExperienceStep.query.all()
                if s.params_dict.get("asset_id") == asset_id)
    return {"responses": responses, "experience_steps": steps,
            "total": responses + steps}


def _sync_to_runtime(asset, device):
    """Push meta to the device if the asset is deployed. Returns
    (state, detail): 'synced' acked | 'pending' needs retry | 'local'."""
    try:
        adapter = get_adapter(device)
        deployed = {e.get("asset_id") for e in
                    adapter.assets().get("data", {}).get("assets", [])}
        if asset.id not in deployed:
            return "local", {"device": device.name, "deployed": False}
        result = adapter.update_asset_meta(asset.id, _meta_payload(asset))
        if result.get("ok") is False:
            return "pending", {
                "device": device.name,
                "error": (result.get("error") or {}).get(
                    "message", "sync rejected")}
        return "synced", {
            "device": device.name,
            "reconciled": (result.get("data") or {}).get("reconciled", [])}
    except DeviceError as e:
        return "pending", {"device": device.name, "error": str(e)}


@bp.route("/api/<asset_id>")
def api_get(asset_id):
    asset = db.session.get(MediaAsset, asset_id)
    if not asset:
        return jsonify(err(C.ERR_NOT_FOUND, "asset not found")), 404
    return jsonify(ok({"asset": _serialize(asset),
                       "references": _references(asset.id)}))


@bp.route("/api/<asset_id>", methods=["PUT", "PATCH"])
def api_update(asset_id):
    asset = db.session.get(MediaAsset, asset_id)
    if not asset:
        return jsonify(err(C.ERR_NOT_FOUND, "asset not found")), 404
    p = request.get_json(force=True, silent=True) or {}

    # -- validation ----------------------------------------------------------
    if "name" in p and not str(p["name"]).strip():
        return jsonify(err(C.ERR_VALIDATION, "name required")), 400
    if "category" in p:
        cat = (p["category"] or "").strip()
        if cat and cat not in C.MEDIA_CATEGORIES:
            return jsonify(err(C.ERR_VALIDATION,
                               f"unknown category '{cat}'")), 400
        p["category"] = cat
    if "character_id" in p:
        cid = p["character_id"] or None
        if cid and not db.session.get(Character, cid):
            return jsonify(err(C.ERR_VALIDATION, "unknown character")), 400
        p["character_id"] = cid
    if "asset_type" in p and p["asset_type"] not in C.ASSET_TYPES:
        return jsonify(err(C.ERR_VALIDATION,
                           f"unknown asset_type '{p['asset_type']}'")), 400
    if "audio_bus" in p and p["audio_bus"] and \
            p["audio_bus"] not in C.AUDIO_BUSES:
        return jsonify(err(C.ERR_VALIDATION,
                           f"unknown audio bus '{p['audio_bus']}'")), 400
    if "default_gain" in p and not \
            (0 <= int(p["default_gain"]) <= 200):
        return jsonify(err(C.ERR_VALIDATION,
                           "default_gain must be 0-200")), 400

    changed = {f for f in SYNC_FIELDS if f in p
               and getattr(asset, f) != p[f]}
    for f in SYNC_FIELDS:
        if f in p:
            setattr(asset, f, p[f])
    for f in AUDIO_EDIT_FIELDS:
        if f in p:
            setattr(asset, f, p[f])
    if "description" in p:
        asset.description = p["description"]
    if "tags" in p:
        asset.tags_list = p["tags"] or []

    refs = _references(asset.id)
    warnings = []
    if refs["total"] and changed & {"category", "character_id"}:
        warnings.append(
            f"asset is referenced by {refs['responses']} response(s) and "
            f"{refs['experience_steps']} experience step(s) — reassignment "
            "may affect existing experiences")

    sync_state, sync_detail = asset.sync_state or "local", {}
    if changed:
        device = default_device()
        if device:
            sync_state, sync_detail = _sync_to_runtime(asset, device)
        else:
            sync_state = "local"
        asset.sync_state = sync_state
    db.session.commit()
    return jsonify(ok({
        "asset": _serialize(asset),
        "sync": {"state": sync_state, **sync_detail},
        "references": refs,
        "warnings": warnings,
    }))


@bp.route("/api/<asset_id>/sync", methods=["POST"])
def api_sync(asset_id):
    """Retry metadata sync for an asset marked pending (or re-push after a
    device comes back online). Never reports success without device ack."""
    asset = db.session.get(MediaAsset, asset_id)
    if not asset:
        return jsonify(err(C.ERR_NOT_FOUND, "asset not found")), 404
    device = default_device()
    if not device:
        return jsonify(err(C.ERR_NOT_FOUND, "no target device")), 404
    state, detail = _sync_to_runtime(asset, device)
    asset.sync_state = state
    db.session.commit()
    return jsonify(ok({"asset": _serialize(asset),
                       "sync": {"state": state, **detail}}))


@bp.route("/api/<asset_id>/refresh-meta", methods=["POST"])
def api_refresh_meta(asset_id):
    """Re-run technical inspection on the stored file — recovers duration /
    resolution for assets uploaded while ffprobe was unavailable."""
    asset = db.session.get(MediaAsset, asset_id)
    if not asset:
        return jsonify(err(C.ERR_NOT_FOUND, "asset not found")), 404
    path = get_storage().path_for(asset.storage_path)
    if not os.path.exists(path):
        return jsonify(err(C.ERR_ASSET_MISSING, "local file missing")), 410
    meta = media_inspect.inspect(path)
    for f in ("duration_sec", "width", "height", "orientation", "has_audio",
              "codec", "audio_codec", "frame_rate", "aspect_ratio"):
        if meta.get(f) is not None:
            setattr(asset, f, meta[f])
    try:
        asset.file_size = os.path.getsize(path)
    except OSError:
        pass
    db.session.commit()
    return jsonify(ok({"asset": _serialize(asset),
                       "inspectable": media_inspect.ffprobe_available()}))


@bp.route("/api/<asset_id>", methods=["DELETE"])
def api_delete(asset_id):
    asset = db.session.get(MediaAsset, asset_id)
    if not asset:
        return jsonify(err(C.ERR_NOT_FOUND, "asset not found")), 404
    # Dependency validation: responses and experience steps referencing it.
    refs = CharacterResponse.query.filter_by(media_asset_id=asset_id).count()
    steps = [s for s in ExperienceStep.query.all()
             if s.params_dict.get("asset_id") == asset_id]
    if refs or steps:
        return jsonify(err(
            C.ERR_CONFLICT,
            f"asset is referenced by {refs} response(s) and "
            f"{len(steps)} experience step(s)",
        )), 409
    get_storage().delete(asset.storage_path)
    db.session.delete(asset)
    db.session.commit()
    return jsonify(ok({"deleted": asset_id}))


@bp.route("/api/<asset_id>/transfer", methods=["POST"])
def api_transfer(asset_id):
    asset = db.session.get(MediaAsset, asset_id)
    if not asset:
        return jsonify(err(C.ERR_NOT_FOUND, "asset not found")), 404
    p = request.get_json(force=True, silent=True) or {}
    device, sel_err = resolve_runtime_device(p.get("device_id"))
    if sel_err:
        return jsonify(err(*sel_err)), 404 if sel_err[0] == "not_found" else 422
    path = get_storage().path_for(asset.storage_path)
    if not os.path.exists(path):
        return jsonify(err(C.ERR_ASSET_MISSING, "local file missing")), 410
    try:
        result = get_adapter(device).upload_asset(path, {
            "asset_id": asset.id,
            "name": asset.name,
            "asset_type": asset.asset_type,
            "category": asset.category,
            "character_id": asset.character_id or "",
            "width": asset.width or "",
            "height": asset.height or "",
            "duration_ms": int(asset.duration_sec * 1000) if asset.duration_sec else "",
            "checksum_sha256": asset.checksum_sha256,
        })
    except DeviceError as e:
        log_event("api_error",
                  f"transfer to {device.name} failed: {e}",
                  severity="error", device_id=device.id)
        return jsonify(err(e.code,
                           f"transfer to {device.name} failed: {e}")), 502
    log_event("checksum_verified", f"asset {asset.id} transferred to {device.name}",
              device_id=device.id, data={"asset_id": asset.id})
    # the upload ack shipped current metadata with the file — the asset's
    # meta-sync bookkeeping is genuinely fresh now
    asset.sync_state = "synced"
    db.session.commit()
    return jsonify(ok({"transferred": asset.id,
                       "device": {"id": device.id, "name": device.name},
                       "runtime": result.get("data", {})}))


@bp.route("/api/<asset_id>/play", methods=["POST"])
def api_play(asset_id):
    asset = db.session.get(MediaAsset, asset_id)
    if not asset:
        return jsonify(err(C.ERR_NOT_FOUND, "asset not found")), 404
    p = request.get_json(force=True, silent=True) or {}
    device, sel_err = resolve_runtime_device(p.get("device_id"))
    if sel_err:
        return jsonify(err(*sel_err)), 404 if sel_err[0] == "not_found" else 422
    try:
        result = get_adapter(device).play(
            asset_id=asset.id, loop=bool(p.get("loop", False)),
            media_type=asset.asset_type,
        )
    except DeviceError as e:
        return jsonify(err(e.code,
                           f"play on {device.name} failed: {e}")), 502
    log_event("playback_started", f"remote play on {device.name}: {asset.name}",
              device_id=device.id, data={"asset_id": asset.id})
    return jsonify(ok({"played": asset.id,
                       "device": {"id": device.id, "name": device.name},
                       "runtime": result.get("data", {})}))
