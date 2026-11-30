import json
import os
import uuid

from flask import (
    Blueprint, jsonify, render_template, request, send_file,
)

from ..extensions import db
from ..models import Character, CharacterResponse, ExperienceStep, MediaAsset
from ..services import media_inspect
from ..services.adapter import get_adapter, default_device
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
    assets = MediaAsset.query.order_by(MediaAsset.uploaded_at.desc()).all()
    characters = Character.query.filter_by(status="active").all()
    return render_template(
        "media.html", assets=assets, characters=characters,
        categories=C.MEDIA_CATEGORIES, asset_types=C.ASSET_TYPES,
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
    return jsonify(ok({"assets": [_serialize(a) for a in assets]}))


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


@bp.route("/api/<asset_id>", methods=["PUT", "PATCH"])
def api_update(asset_id):
    asset = db.session.get(MediaAsset, asset_id)
    if not asset:
        return jsonify(err(C.ERR_NOT_FOUND, "asset not found")), 404
    p = request.get_json(force=True, silent=True) or {}
    for f in ("name", "description", "category", "asset_type", "enabled",
              "loop_eligible", "character_id"):
        if f in p:
            setattr(asset, f, p[f])
    if "tags" in p:
        asset.tags_list = p["tags"] or []
    db.session.commit()
    return jsonify(ok({"asset": _serialize(asset)}))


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
    device = None
    if p.get("device_id"):
        from ..models import Device
        device = db.session.get(Device, p["device_id"])
    device = device or default_device()
    if not device:
        return jsonify(err(C.ERR_NOT_FOUND, "no target device")), 404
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
        log_event("api_error", f"transfer failed: {e}", severity="error",
                  device_id=device.id)
        return jsonify(err(e.code, str(e))), 502
    log_event("checksum_verified", f"asset {asset.id} transferred to {device.name}",
              device_id=device.id, data={"asset_id": asset.id})
    return jsonify(ok({"transferred": asset.id, "runtime": result.get("data", {})}))


@bp.route("/api/<asset_id>/play", methods=["POST"])
def api_play(asset_id):
    asset = db.session.get(MediaAsset, asset_id)
    if not asset:
        return jsonify(err(C.ERR_NOT_FOUND, "asset not found")), 404
    p = request.get_json(force=True, silent=True) or {}
    device = None
    if p.get("device_id"):
        from ..models import Device
        device = db.session.get(Device, p["device_id"])
    device = device or default_device()
    if not device:
        return jsonify(err(C.ERR_NOT_FOUND, "no target device")), 404
    try:
        result = get_adapter(device).play(
            asset_id=asset.id, loop=bool(p.get("loop", False)),
            media_type=asset.asset_type,
        )
    except DeviceError as e:
        return jsonify(err(e.code, str(e))), 502
    log_event("playback_started", f"remote play: {asset.name}",
              device_id=device.id, data={"asset_id": asset.id})
    return jsonify(ok({"played": asset.id, "runtime": result.get("data", {})}))
