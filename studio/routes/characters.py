import re
import uuid

from flask import Blueprint, jsonify, render_template, request
from werkzeug.utils import secure_filename

from ..extensions import db
from ..models import Character, CharacterResponse, MediaAsset
from ..services.events import log_event
from ..services.storage import get_storage, safe_filename
from shared import constants as C
from shared.schemas import ok, err, require_fields

bp = Blueprint("characters", __name__)

CHARACTER_FIELDS = [
    "name", "title", "character_type", "description", "personality",
    "backstory", "appearance", "purpose", "signature_color",
    "voice_provider", "voice_id", "rendering_mode",
]


def _slugify(name):
    slug = re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")
    return slug or uuid.uuid4().hex[:8]


def _apply_fields(char, payload):
    for f in CHARACTER_FIELDS:
        if f in payload:
            setattr(char, f, payload[f])
    if "capabilities" in payload:
        char.capabilities_list = payload["capabilities"] or []
    if "acoustic_profile" in payload:
        char.acoustic_profile_dict = payload["acoustic_profile"] or {}


# -- pages ------------------------------------------------------------------

@bp.route("/")
def list_page():
    chars = Character.query.order_by(Character.name).all()
    return render_template("characters.html", characters=chars)


@bp.route("/<char_id>")
def detail_page(char_id):
    char = db.session.get(Character, char_id)
    if not char:
        return render_template("placeholder.html", title="Not found",
                               description="Character does not exist.",
                               planned=[]), 404
    assets = MediaAsset.query.filter_by(character_id=char_id).all()
    responses = CharacterResponse.query.filter_by(character_id=char_id).all()
    return render_template(
        "character_detail.html", character=char, assets=assets,
        responses=responses,
        response_categories=C.RESPONSE_CATEGORIES,
        rendering_modes=C.RENDERING_MODES,
        media_categories=C.MEDIA_CATEGORIES,
        audio_buses=C.AUDIO_BUSES,
        audio_categories=C.AUDIO_CATEGORIES,
    )


# -- JSON API ---------------------------------------------------------------

@bp.route("/api", methods=["GET"])
def api_list():
    chars = Character.query.order_by(Character.name).all()
    return jsonify(ok({"characters": [c.to_dict() for c in chars]}))


@bp.route("/api", methods=["POST"])
def api_create():
    payload = request.get_json(force=True, silent=True) or {}
    missing = require_fields(payload, ["name"])
    if missing:
        return jsonify(err(C.ERR_VALIDATION, f"missing: {', '.join(missing)}")), 400
    char = Character(id=_slugify(payload["name"]))
    _apply_fields(char, payload)
    db.session.add(char)
    db.session.commit()
    log_event("character_selected", f"character created: {char.id}")
    return jsonify(ok({"character": char.to_dict()})), 201


@bp.route("/api/<char_id>", methods=["PUT", "PATCH"])
def api_update(char_id):
    char = db.session.get(Character, char_id)
    if not char:
        return jsonify(err(C.ERR_NOT_FOUND, "character not found")), 404
    _apply_fields(char, request.get_json(force=True, silent=True) or {})
    db.session.commit()
    return jsonify(ok({"character": char.to_dict()}))


@bp.route("/api/<char_id>/duplicate", methods=["POST"])
def api_duplicate(char_id):
    src = db.session.get(Character, char_id)
    if not src:
        return jsonify(err(C.ERR_NOT_FOUND, "character not found")), 404
    copy = Character(id=_slugify(f"{src.name}-copy"))
    data = src.to_dict()
    data["name"] = f"{src.name} (copy)"
    _apply_fields(copy, data)
    copy.status = "active"
    db.session.add(copy)
    db.session.commit()
    return jsonify(ok({"character": copy.to_dict()})), 201


@bp.route("/api/<char_id>/archive", methods=["POST"])
def api_archive(char_id):
    char = db.session.get(Character, char_id)
    if not char:
        return jsonify(err(C.ERR_NOT_FOUND, "character not found")), 404
    char.status = "archived" if char.status == "active" else "active"
    db.session.commit()
    return jsonify(ok({"status": char.status}))


@bp.route("/api/<char_id>", methods=["DELETE"])
def api_delete(char_id):
    char = db.session.get(Character, char_id)
    if not char:
        return jsonify(err(C.ERR_NOT_FOUND, "character not found")), 404
    used = MediaAsset.query.filter_by(character_id=char_id).count()
    if used:
        return jsonify(err(
            C.ERR_CONFLICT,
            f"character has {used} media asset(s); archive instead",
        )), 409
    db.session.delete(char)
    db.session.commit()
    return jsonify(ok({"deleted": char_id}))


@bp.route("/api/<char_id>/upload", methods=["POST"])
def api_upload_image(char_id):
    """Upload portrait or reference sheet image."""
    char = db.session.get(Character, char_id)
    if not char:
        return jsonify(err(C.ERR_NOT_FOUND, "character not found")), 404
    kind = request.form.get("kind", "portrait")
    f = request.files.get("file")
    if not f or not f.filename:
        return jsonify(err(C.ERR_VALIDATION, "no file provided")), 400
    ext = "." + f.filename.rsplit(".", 1)[-1].lower() if "." in f.filename else ""
    if ext not in {".png", ".jpg", ".jpeg", ".webp"}:
        return jsonify(err(C.ERR_VALIDATION, f"unsupported image type {ext}")), 400
    key = f"char_{char.id}_{kind}{ext}"
    get_storage().save_stream(f.stream, key)
    if kind == "reference":
        char.reference_sheet_path = key
    else:
        char.portrait_path = key
    db.session.commit()
    return jsonify(ok({"stored": key}))


# -- response library ---------------------------------------------------------

@bp.route("/api/<char_id>/responses", methods=["GET"])
def api_responses(char_id):
    rows = CharacterResponse.query.filter_by(character_id=char_id).all()
    return jsonify(ok({"responses": [r.to_dict() for r in rows]}))


@bp.route("/api/<char_id>/responses", methods=["POST"])
def api_response_create(char_id):
    if not db.session.get(Character, char_id):
        return jsonify(err(C.ERR_NOT_FOUND, "character not found")), 404
    p = request.get_json(force=True, silent=True) or {}
    category = p.get("category", "")
    if category not in C.RESPONSE_CATEGORIES:
        return jsonify(err(C.ERR_VALIDATION, "invalid category")), 400
    r = CharacterResponse(
        character_id=char_id, category=category,
        text=p.get("text", ""), media_asset_id=p.get("media_asset_id") or None,
        enabled=bool(p.get("enabled", True)),
    )
    db.session.add(r)
    db.session.commit()
    return jsonify(ok({"response": r.to_dict()})), 201


@bp.route("/api/responses/<rid>", methods=["PUT", "PATCH"])
def api_response_update(rid):
    r = db.session.get(CharacterResponse, rid)
    if not r:
        return jsonify(err(C.ERR_NOT_FOUND, "response not found")), 404
    p = request.get_json(force=True, silent=True) or {}
    if "category" in p and p["category"] not in C.RESPONSE_CATEGORIES:
        return jsonify(err(C.ERR_VALIDATION, "invalid category")), 400
    for f in ("category", "text", "media_asset_id", "enabled", "weight"):
        if f in p:
            setattr(r, f, p[f])
    db.session.commit()
    return jsonify(ok({"response": r.to_dict()}))


@bp.route("/api/responses/<rid>", methods=["DELETE"])
def api_response_delete(rid):
    r = db.session.get(CharacterResponse, rid)
    if not r:
        return jsonify(err(C.ERR_NOT_FOUND, "response not found")), 404
    db.session.delete(r)
    db.session.commit()
    return jsonify(ok({"deleted": rid}))
