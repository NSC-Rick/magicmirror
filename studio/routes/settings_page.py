from flask import Blueprint, current_app, jsonify, render_template

from shared.schemas import ok
from shared import constants as C

bp = Blueprint("settings", __name__)

SAFE_KEYS = [
    "ENV", "STORAGE_BACKEND", "STORAGE_DIR", "MAX_UPLOAD_MB",
    "DEVICE_TIMEOUT", "HOST", "PORT", "SQLALCHEMY_DATABASE_URI",
]


def _safe_config():
    cfg = {}
    for k in SAFE_KEYS:
        v = current_app.config.get(k)
        if k == "SQLALCHEMY_DATABASE_URI":
            # redact credentials portion of the URL
            v = str(v).split("@")[-1] if "@" in str(v) else str(v)
        cfg[k] = v
    return cfg


@bp.route("/")
def page():
    return render_template("settings.html", config=_safe_config(),
                           version=C.VERSION)


@bp.route("/api")
def api():
    return jsonify(ok({"config": _safe_config(), "version": C.VERSION}))
