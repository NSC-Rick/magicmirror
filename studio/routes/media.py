import json
import os
import time as _time
import uuid
from datetime import datetime, timezone

from flask import (
    Blueprint, jsonify, render_template, request, send_file,
)

from ..extensions import db
from ..models import (
    Character, CharacterResponse, Experience, ExperienceStep, MediaAsset,
)
from ..services import media_inspect
from ..services.adapter import (
    get_adapter, resolve_runtime_device, selected_device)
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

def _runtime_deployed_map(device):
    """{asset_id: checksum_sha256|None} for assets on the device's index —
    the same authoritative deployment check the Control Center uses,
    extended with content identity so Studio can flag a deployed copy
    that is an older revision. None when the runtime is unreachable."""
    if not device:
        return None
    try:
        return {e.get("asset_id"): (e.get("checksum_sha256")
                                   or (e.get("meta") or {})
                                   .get("checksum_sha256"))
                for e in get_adapter(device).assets()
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
    deployed_map = _runtime_deployed_map(selected_device())
    out = []
    for a in assets:
        d = _serialize(a)
        deployed = None if deployed_map is None else a.id in deployed_map
        d["deployed"] = deployed
        # studio-vs-runtime deployment status: a deployed copy whose
        # checksum differs from Studio's current revision is stale and
        # needs an explicit transfer — never auto-synced
        d["deployed_stale"] = (
            bool(deployed) and deployed_map is not None
            and bool(a.checksum_sha256)
            and deployed_map.get(a.id) is not None
            and deployed_map[a.id] != a.checksum_sha256)
        out.append(d)
    return jsonify(ok({"assets": out,
                       "runtime": {"reachable": deployed_map is not None}}))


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


def _mono():
    return _time.monotonic()


def _reconcile_deployed(adapter, asset):
    """After a failed transfer, ask the device whether it already holds
    this asset's CURRENT revision (checksum match). A lost response is
    not a lost deployment — reconcile before reporting failure."""
    try:
        entries = (adapter.assets() or {}).get("data", {}).get("assets", [])
    except DeviceError:
        return False
    for e in entries:
        if e.get("asset_id") != asset.id:
            continue
        on_dev = e.get("checksum_sha256") or (e.get("meta") or {}).get(
            "checksum_sha256")
        return bool(on_dev) and on_dev == asset.checksum_sha256
    return False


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
        # revision identity — lets the runtime index + Run Reports pin
        # the exact content a cue played (P2 asset integrity)
        "version": asset.version or 1,
        "checksum_sha256": asset.checksum_sha256,
    }


def _references(asset_id):
    """All local references to an asset: character responses, legacy
    sequence steps AND directed-experience definitions (draft and
    published — asset refs live inside the compiled scene JSON, which is
    what the confirmed delete-then-reimport defect slipped past).
    Returns counts plus per-dependent detail for operator review."""
    from shared.experience_package import collect_asset_refs
    responses = CharacterResponse.query.filter_by(
        media_asset_id=asset_id).count()
    steps = sum(1 for s in ExperienceStep.query.all()
                if s.params_dict.get("asset_id") == asset_id)
    dependents = []
    for exp in Experience.query.all():
        hit = {"draft": False, "published": False}
        try:
            if asset_id in collect_asset_refs(
                    exp.definition_dict)["asset_ids"]:
                hit["draft"] = True
            if asset_id in collect_asset_refs(
                    exp.published_dict)["asset_ids"]:
                hit["published"] = True
        except Exception:
            continue
        if hit["draft"] or hit["published"]:
            dependents.append({
                "experience_id": exp.id, "name": exp.name,
                "status": exp.status or "draft",
                "in_draft": hit["draft"],
                "in_published": hit["published"]})
    return {"responses": responses, "experience_steps": steps,
            "experiences": dependents,
            "total": responses + steps + len(dependents)}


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
        device = selected_device()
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
    device = selected_device()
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
    # Referential integrity: refuse deletion while anything references the
    # asset — responses, sequence steps, or directed definitions (draft or
    # published). The dependents are returned so the operator can reassign
    # or retire them; there is no force-delete — use /replace to ship a
    # revised file under the same asset identity instead.
    refs = _references(asset.id)
    if refs["total"]:
        dep_names = [d["name"] for d in refs["experiences"]]
        body = err(
            C.ERR_CONFLICT,
            f"asset is referenced by {refs['responses']} response(s), "
            f"{refs['experience_steps']} experience step(s)"
            + (f" and {len(dep_names)} experience definition(s): "
               + ", ".join(dep_names[:6]) if dep_names else "")
            + " — reassign or retire the dependents, or use "
              "/replace to publish a new revision under the same id")
        body["error"]["details"] = {"references": refs}
        return jsonify(body), 409
    get_storage().delete(asset.storage_path)
    db.session.delete(asset)
    db.session.commit()
    return jsonify(ok({"deleted": asset_id}))


# -- explicit revision workflow -----------------------------------------------
#
# Replacing a file used to mean delete + re-import, which minted a NEW
# asset_id and silently orphaned every cue referencing the old one (the
# R0092–R0098 defect: published experiences kept playing stale content,
# editors showed "none selected"). /replace ships revised content under
# the SAME identity — every reference keeps working; the prior file is
# archived so /rollback can restore it. Published experiences on the
# runtime are untouched until an explicit transfer/deploy — Studio never
# destructive-syncs content.


def _archive_revision(asset, storage):
    """Move the current stored file aside as a retained revision blob."""
    old_key = asset.storage_path
    old_path = storage.path_for(old_key)
    if not old_key or not os.path.exists(old_path):
        return None
    rev_key = f"{asset.id}.rev{asset.version or 1}{asset.file_ext or ''}"
    os.replace(old_path, storage.path_for(rev_key))
    return rev_key


def _restore_revision(storage, asset, rev_key, failed_key):
    """Undo a failed replace: drop the partial upload and move the
    archived revision back to the asset's persisted storage_path so the
    original asset and metadata are left fully intact."""
    try:
        storage.delete(failed_key)
    except Exception:
        pass
    if rev_key:
        try:
            os.replace(storage.path_for(rev_key),
                       storage.path_for(asset.storage_path))
        except OSError:
            pass


def _revision_entry(asset, storage_key):
    return {
        "version": asset.version or 1,
        "storage_key": storage_key,
        "checksum_sha256": asset.checksum_sha256,
        "original_filename": asset.original_filename,
        "duration_sec": asset.duration_sec,
        "file_size": asset.file_size,
        "replaced_at": datetime.now(timezone.utc).isoformat(),
    }


@bp.route("/api/<asset_id>/replace", methods=["POST"])
def api_replace(asset_id):
    """Upload revised file content for an existing asset. Identity,
    references and published definitions are preserved; version bumps,
    checksum/meta refresh, and the prior file is retained for rollback."""
    asset = db.session.get(MediaAsset, asset_id)
    if not asset:
        return jsonify(err(C.ERR_NOT_FOUND, "asset not found")), 404
    f = request.files.get("file")
    if not f or not f.filename:
        return jsonify(err(C.ERR_VALIDATION, "no file provided")), 400
    original = safe_filename(f.filename)
    ext = "." + original.rsplit(".", 1)[-1].lower() if "." in original else ""
    if ext not in C.ALLOWED_EXTENSIONS:
        return jsonify(err(C.ERR_VALIDATION,
                           f"unsupported file type '{ext}'")), 400
    if asset.file_ext and ext != asset.file_ext:
        return jsonify(err(
            C.ERR_VALIDATION,
            f"revision must keep the same container type "
            f"('{asset.file_ext}'), got '{ext}' — retire and re-import "
            "for a different format")), 400

    storage = get_storage()
    rev_key = _archive_revision(asset, storage)
    key = f"{asset.id}{ext or asset.file_ext or ''}"
    try:
        storage.save_stream(f.stream, key)
        path = storage.path_for(key)
        checksum = sha256_file(path)
        size = os.path.getsize(path)
        meta = media_inspect.inspect(path)
    except Exception:
        # a failed replace must leave the original asset intact
        _restore_revision(storage, asset, rev_key, key)
        raise

    history = asset.revisions
    history.append(_revision_entry(asset, rev_key))
    asset.revision_history = json.dumps(history[-5:])
    asset.version = (asset.version or 1) + 1
    asset.storage_path = key
    asset.original_filename = f.filename
    asset.name = request.form.get("name") or asset.name
    asset.checksum_sha256 = checksum
    asset.file_size = size
    for f_, v in (("duration_sec", meta["duration_sec"]),
                  ("width", meta["width"]), ("height", meta["height"]),
                  ("orientation", meta["orientation"]),
                  ("codec", meta["codec"]),
                  ("audio_codec", meta["audio_codec"]),
                  ("frame_rate", meta["frame_rate"]),
                  ("aspect_ratio", meta["aspect_ratio"]),
                  ("has_audio", meta["has_audio"])):
        if v is not None:
            setattr(asset, f_, v)
    # content changed — a deployed copy is stale until retransferred
    refs = _references(asset.id)
    asset.sync_state = "pending"
    try:
        db.session.commit()
    except Exception:
        # persist failure after the file swap — roll back the row AND
        # restore the archived file so storage_path still resolves
        db.session.rollback()
        _restore_revision(storage, asset, rev_key, key)
        raise
    log_event("asset_replaced",
              f"asset {asset.name} replaced as rev {asset.version}",
              data={"asset_id": asset.id, "version": asset.version,
                    "checksum_sha256": checksum,
                    "references": refs["total"]})
    return jsonify(ok({
        "asset": _serialize(asset),
        "references": refs,
        "sync": {"state": "pending",
                 "detail": "content revision — retransfer to deploy"},
        "warnings": [
            f"asset is referenced by {refs['total']} dependent(s) — "
            "published experiences adopt this revision only after an "
            "explicit transfer/deploy"] if refs["total"] else [],
    }))


@bp.route("/api/<asset_id>/rollback", methods=["POST"])
def api_asset_rollback(asset_id):
    """Restore the most recent retained revision — swap the archived file
    back and roll the version/history forward honestly."""
    asset = db.session.get(MediaAsset, asset_id)
    if not asset:
        return jsonify(err(C.ERR_NOT_FOUND, "asset not found")), 404
    history = asset.revisions
    if not history:
        return jsonify(err(C.ERR_NOT_FOUND,
                           "no prior revision to restore")), 404
    prev = history[-1]
    storage = get_storage()
    rev_key = prev.get("storage_key")
    if not rev_key or not storage.exists(rev_key):
        return jsonify(err(C.ERR_ASSET_MISSING,
                           "retained revision file is no longer in "
                           "storage — rollback unavailable")), 410
    # current content becomes the newest history entry, then the
    # archived revision is swapped back in
    cur_key = _archive_revision(asset, storage)
    history[-1] = _revision_entry(asset, cur_key)
    os.replace(storage.path_for(rev_key),
               storage.path_for(asset.storage_path))
    path = storage.path_for(asset.storage_path)
    meta = media_inspect.inspect(path)
    history.append({**prev, "restored_from": prev["version"]})
    history[-2]["superseded_by"] = prev["version"]
    asset.revision_history = json.dumps(history[-5:])
    asset.version = (asset.version or 1) + 1
    asset.checksum_sha256 = sha256_file(path)
    asset.file_size = os.path.getsize(path)
    for f_, v in (("duration_sec", meta["duration_sec"]),
                  ("width", meta["width"]), ("height", meta["height"]),
                  ("orientation", meta["orientation"]),
                  ("codec", meta["codec"]),
                  ("audio_codec", meta["audio_codec"]),
                  ("frame_rate", meta["frame_rate"]),
                  ("aspect_ratio", meta["aspect_ratio"]),
                  ("has_audio", meta["has_audio"])):
        if v is not None:
            setattr(asset, f_, v)
    asset.sync_state = "pending"
    db.session.commit()
    log_event("asset_rollback",
              f"asset {asset.name} rolled back to rev {prev['version']}",
              data={"asset_id": asset.id, "version": asset.version,
                    "restored": prev["version"],
                    "checksum_sha256": asset.checksum_sha256})
    return jsonify(ok({"asset": _serialize(asset),
                       "restored_version": prev["version"],
                       "sync": {"state": "pending",
                                "detail": "rollback — retransfer to "
                                          "deploy"}}))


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
    adapter = get_adapter(device)
    corr = uuid.uuid4().hex[:12]
    t0 = _mono()
    log_event("asset_transfer", f"transfer started: {asset.name}",
              device_id=device.id,
              data={"asset_id": asset.id, "correlation_id": corr,
                    "bytes": asset.file_size,
                    "filename": asset.original_filename,
                    "version": asset.version or 1})
    try:
        result = adapter.upload_asset(path, {
            "asset_id": asset.id,
            "name": asset.name,
            "asset_type": asset.asset_type,
            "category": asset.category,
            "character_id": asset.character_id or "",
            "width": asset.width or "",
            "height": asset.height or "",
            "duration_ms": int(asset.duration_sec * 1000) if asset.duration_sec else "",
            "file_size": asset.file_size or "",
            "checksum_sha256": asset.checksum_sha256,
            "version": asset.version or 1,
        }, correlation_id=corr)
    except DeviceError as e:
        elapsed = round(_mono() - t0, 1)
        # The runtime may have stored the asset before the response was
        # lost (client timeout ≠ server failure) — reconcile against the
        # device index before reporting a definitive failure.
        rec = _reconcile_deployed(adapter, asset)
        log_event("api_error",
                  f"transfer to {device.name} failed: {e} "
                  f"(reconciled={rec})",
                  severity="error", device_id=device.id,
                  data={"asset_id": asset.id, "correlation_id": corr,
                        "elapsed_s": elapsed, "reconciled": rec,
                        "error": str(e)})
        if rec:
            asset.sync_state = "synced"
            db.session.commit()
            return jsonify(ok({
                "transferred": asset.id,
                "device": {"id": device.id, "name": device.name},
                "reconciled": True,
                "detail": "response lost but the runtime already holds "
                          "the current revision — marked deployed",
            }))
        return jsonify(err(e.code,
                           f"transfer to {device.name} failed: {e}")), 502
    elapsed = round(_mono() - t0, 1)
    log_event("checksum_verified", f"asset {asset.id} transferred to {device.name}",
              device_id=device.id,
              data={"asset_id": asset.id, "correlation_id": corr,
                    "elapsed_s": elapsed})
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
