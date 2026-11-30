"""Magic Mirror Runtime — versioned REST API (v1).

Authenticated with a bearer token configured on the device. All handlers
validate input, emit structured responses and return correlation IDs.
Command deduplication rejects replayed X-Command-ID values for 60s.

The API exposes device control only — never OS shell access.
"""

import time
from functools import wraps

from flask import Blueprint, Flask, g, jsonify, request

from shared import constants as C
from shared.schemas import ok, err, require_fields, new_correlation_id


def create_api(runtime):
    """runtime: a RuntimeContext (see runtime/main.py)."""
    bp = Blueprint("api_v1", __name__, url_prefix="/api/v1")
    _seen_commands = {}  # command_id -> expiry

    def _correlation():
        return request.headers.get("X-Correlation-ID") or new_correlation_id()

    @bp.before_request
    def auth():
        token = request.headers.get("Authorization", "")
        expected = f"Bearer {runtime.config.api_token}"
        if token != expected:
            return jsonify(err(C.ERR_UNAUTHORIZED, "invalid or missing token",
                               _correlation())), 401
        # Duplicate-command protection (mutating verbs only)
        if request.method in ("POST", "PUT", "DELETE"):
            cmd_id = request.headers.get("X-Command-ID")
            if cmd_id:
                now = time.time()
                for k, exp in list(_seen_commands.items()):
                    if exp < now:
                        del _seen_commands[k]
                if cmd_id in _seen_commands:
                    return jsonify(err(C.ERR_DUPLICATE_COMMAND,
                                       "command already processed",
                                       _correlation())), 409
                _seen_commands[cmd_id] = now + 60

    def respond(data, status=200):
        return jsonify(ok(data, _correlation())), status

    def fail(code, message, status=400):
        runtime.events.log("api_error", f"{code}: {message}",
                           severity="warning", correlation_id=_correlation())
        return jsonify(err(code, message, _correlation())), status

    # -- introspection ------------------------------------------------------

    @bp.route("/health")
    def health():
        return respond({
            "status": "ok",
            "runtime": C.RUNTIME_NAME,
            "version": C.VERSION,
            "device_id": runtime.config.device_id,
            "uptime_sec": runtime.diag()["uptime_sec"],
        })

    @bp.route("/status")
    def status():
        snap = runtime.sm.snapshot()
        return respond({**snap,
                        "active_character_id": runtime.active_character,
                        "current_asset": runtime.media.current,
                        "volume": runtime.media.volume,
                        "experience_running": runtime.sequences.running_id,
                        "simulated": False})

    @bp.route("/diagnostics")
    def diagnostics():
        return respond({**runtime.diag(),
                        "state": runtime.sm.state,
                        "backend": runtime.media.backend.name,
                        "config": runtime.config.to_safe_dict()})

    @bp.route("/capabilities")
    def capabilities():
        return respond({
            "playback": ["video", "audio", "image"],
            "volume_control": True,
            "experiences": True,
            "simulated_events": True,
            "restart": True,
            "backend": runtime.media.backend.name,
            "orientation": runtime.config.orientation,
        })

    @bp.route("/events")
    def events():
        limit = min(int(request.args.get("limit", 100)), 500)
        return respond({"events": runtime.events.list(limit)})

    # -- assets --------------------------------------------------------------

    @bp.route("/assets")
    def assets():
        return respond({"assets": runtime.assets.list()})

    @bp.route("/assets/<asset_id>")
    def asset_detail(asset_id):
        entry = runtime.assets.get(asset_id)
        if not entry:
            return fail(C.ERR_NOT_FOUND, "asset not found", 404)
        return respond(entry)

    @bp.route("/assets/upload", methods=["POST"])
    def asset_upload():
        f = request.files.get("file")
        if not f or not f.filename:
            return fail(C.ERR_VALIDATION, "no file")
        meta = request.form.to_dict()
        asset_id = meta.get("asset_id") or new_correlation_id()
        checksum = meta.pop("checksum_sha256", None)
        try:
            path, digest, size = runtime.assets.store(
                f.stream, asset_id, f.filename, meta=meta, checksum=checksum)
        except ValueError as e:
            return fail(C.ERR_CHECKSUM_MISMATCH, str(e), 422)
        runtime.events.log("checksum_verified",
                           f"asset {asset_id} stored ({size} bytes)",
                           correlation_id=_correlation())
        return respond({"asset_id": asset_id, "checksum_sha256": digest,
                        "size": size, "checksum_verified": True}, 201)

    # -- playback -------------------------------------------------------------

    @bp.route("/playback/play", methods=["POST"])
    def play():
        p = request.get_json(force=True, silent=True) or {}
        path = None
        if p.get("asset_id"):
            path = runtime.assets.path_for(p["asset_id"])
            if not path:
                return fail(C.ERR_ASSET_MISSING,
                            f"asset {p['asset_id']} not on device", 404)
        elif p.get("path"):
            # Restrict ad-hoc paths to the media dir — no arbitrary file reads.
            path = runtime.assets.media_dir / p["path"]
            if not str(path).startswith(str(runtime.assets.media_dir)):
                return fail(C.ERR_VALIDATION, "invalid path")
            if not path.exists():
                return fail(C.ERR_ASSET_MISSING, "file not found", 404)
        else:
            return fail(C.ERR_VALIDATION, "asset_id or path required")
        runtime.play_media(str(path), loop=bool(p.get("loop")),
                           media_type=p.get("media_type"),
                           label=p.get("asset_id") or p.get("path"),
                           corr=_correlation())
        return respond({"playing": runtime.media.current,
                        "state": runtime.sm.state})

    @bp.route("/playback/stop", methods=["POST"])
    def playback_stop():
        runtime.stop_playback()
        return respond({"stopped": True, "state": runtime.sm.state})

    @bp.route("/playback/black", methods=["POST"])
    def playback_black():
        runtime.go_dormant()
        return respond({"state": runtime.sm.state, "black": True})

    @bp.route("/playback/volume", methods=["POST"])
    def volume():
        p = request.get_json(force=True, silent=True) or {}
        try:
            level = int(p.get("volume"))
            if not (0 <= level <= 100):
                raise ValueError
        except (TypeError, ValueError):
            return fail(C.ERR_VALIDATION, "volume must be an integer 0-100")
        runtime.media.set_volume(level)
        runtime.events.log("playback_stopped", f"volume set to {level}",
                           correlation_id=_correlation())
        return respond({"volume": runtime.media.volume})

    # -- character -------------------------------------------------------------

    @bp.route("/character/select", methods=["POST"])
    def character_select():
        p = request.get_json(force=True, silent=True) or {}
        char_id = p.get("character_id")
        if not char_id:
            return fail(C.ERR_VALIDATION, "character_id required")
        runtime.active_character = char_id
        runtime.events.log("character_selected",
                           f"active character {char_id}",
                           correlation_id=_correlation())
        return respond({"active_character_id": char_id})

    # -- experiences -----------------------------------------------------------

    @bp.route("/experiences/deploy", methods=["POST"])
    def exp_deploy():
        p = request.get_json(force=True, silent=True) or {}
        exp = p.get("experience")
        if not exp or not exp.get("id"):
            return fail(C.ERR_VALIDATION, "experience with id required")
        runtime.experiences[exp["id"]] = exp
        runtime.save_experiences()
        runtime.events.log("experience_executed",
                           f"experience deployed: {exp.get('name', exp['id'])}",
                           correlation_id=_correlation())
        return respond({"deployed": exp["id"]})

    @bp.route("/experiences/execute", methods=["POST"])
    def exp_execute():
        p = request.get_json(force=True, silent=True) or {}
        exp = p.get("experience") or \
            runtime.experiences.get(p.get("experience_id"))
        if not exp:
            return fail(C.ERR_NOT_FOUND, "experience not deployed", 404)
        if runtime.sequences.running:
            return fail(C.ERR_BUSY, "an experience is already running", 409)
        try:
            runtime.sequences.execute(exp)
        except RuntimeError as e:
            return fail(C.ERR_BUSY, str(e), 409)
        runtime.events.log("experience_executed",
                           f"experience executing: {exp.get('id')}",
                           correlation_id=_correlation())
        return respond({"executing": exp["id"]}, 202)

    @bp.route("/experiences/stop", methods=["POST"])
    def exp_stop():
        runtime.sequences.stop()
        runtime.events.log("playback_stopped", "experience stopped",
                           correlation_id=_correlation())
        return respond({"stopped": True})

    # -- simulated events --------------------------------------------------------

    @bp.route("/events/simulate", methods=["POST"])
    def simulate():
        p = request.get_json(force=True, silent=True) or {}
        missing = require_fields(p, ["event"])
        if missing:
            return fail(C.ERR_VALIDATION, "event name required")
        result = runtime.handle_simulated_event(p["event"],
                                                p.get("params", {}),
                                                _correlation())
        return respond(result)

    # -- system ----------------------------------------------------------------

    @bp.route("/system/restart", methods=["POST"])
    def restart():
        runtime.request_restart()
        return respond({"restarting": True}, 202)

    return bp
