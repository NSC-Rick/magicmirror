"""Magic Mirror Runtime — versioned REST API (v1).

Authenticated with a bearer token configured on the device. All handlers
validate input, emit structured responses and return correlation IDs.
Command deduplication rejects replayed X-Command-ID values for 60s.

The API exposes device control only — never OS shell access.
"""

import time

from flask import Blueprint, Response, jsonify, request, session

from shared import constants as C
from shared.schemas import ok, err, require_fields, new_correlation_id


class _CountingInput:
    """Wraps environ['wsgi.input'] — counts body bytes actually consumed
    so a failed/truncated upload reports how far the transfer got."""
    __slots__ = ("_raw", "n")

    def __init__(self, raw):
        self._raw = raw
        self.n = 0

    def read(self, n=-1):
        b = self._raw.read(n)
        if b:
            self.n += len(b)
        return b

    def readline(self, *a):
        b = self._raw.readline(*a)
        if b:
            self.n += len(b)
        return b

    def readlines(self, *a):
        lines = self._raw.readlines(*a)
        self.n += sum(len(l) for l in lines)
        return lines

    def __iter__(self):
        return iter(self._raw)

    def close(self):
        return self._raw.close()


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
            # Magic Mirror Remote session cookie — the operator logged
            # in at /remote/login; mutating calls additionally carry
            # the per-session CSRF header (see remote_session_ok).
            from .remote import remote_session_ok
            if not remote_session_ok():
                return jsonify(err(C.ERR_UNAUTHORIZED,
                                   "invalid or missing token",
                                   _correlation())), 401
        if request.method in ("POST", "PUT", "DELETE"):
            runtime._last_command = {
                "method": request.method, "path": request.path,
                "time": time.time(),
                "correlation_id": _correlation()}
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
                        # runtime-process uptime on the monotonic boot
                        # clock — the same contract Studio's dashboard
                        # uptime card reads (s.uptime_sec)
                        "uptime_sec": round(
                            time.monotonic() - runtime._boot_mono, 1),
                        "started_at": getattr(runtime, "_boot_wall", None),
                        "active_character_id": runtime.active_character,
                        "current_asset": runtime.media.current,
                        # slider semantics: the character_media bus level
                        # (what /playback/volume writes); volume_effective
                        # is the master×bus level pushed to the player
                        "volume": runtime.audio.buses.get(
                            C.AUDIO_BUS_MEDIA, {}).get("volume"),
                        "volume_effective": runtime.media.volume,
                        "experience_running": runtime.sequences.running_id,
                        "shutdown": runtime.system_shutdown.snapshot(),
                        "playback": runtime.media.playback_status(),
                        "maintenance": runtime.maintenance,
                        "animation": runtime.animations.status(),
                        "esp32": runtime.esp32.status() if runtime.esp32 else None,
                        "audio": {"backend": runtime.audio.backend.name,
                                  "simulated": runtime.audio.simulated,
                                  "instances": len(runtime.audio._instances)},
                        "interaction": runtime.interaction.health(),
                        # optional component — None means the engine
                        # failed init; surface it, don't 500 the poll
                        "speech": (runtime.speech.health()
                                   if runtime.speech else None),
                        "black_probe":
                            (runtime.black_probe.snapshot()
                             if getattr(runtime, "black_probe", None)
                             else {"enabled": False}),
                        "simulated": False})

    @bp.route("/diagnostics")
    def diagnostics():
        return respond({**runtime.diag(),
                        "state": runtime.sm.state,
                        "maintenance": runtime.maintenance,
                        "backend": runtime.media.backend.name,
                        "playback": runtime.media.playback_status(),
                        "display": runtime.display_status(),
                        "last_command": runtime._last_command,
                        "esp32": runtime.esp32.status() if runtime.esp32 else None,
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
            "display": True,
            "animation": True,
            "maintenance": True,
            "screenshot": bool(runtime.config.screenshot_enabled),
            "esp32": bool(runtime.esp32),
            "scaling_modes": C.SCALING_MODES,
            "animation_categories": C.ANIMATION_CATEGORIES,
            "media_categories": C.MEDIA_CATEGORIES,
            "category_trigger": True,
            "playback_options": {
                "loop": True,
                "end_black": True,
                "hold_frame": runtime.media.backend.supports_hold_frame,
            },
            "transition_types": C.TRANSITION_TYPES,
            "audio": {
                "backend": runtime.audio.backend.name,
                "simulated": runtime.audio.simulated,
                "buses": C.AUDIO_BUSES,
                "ducking": True,
                "groups": True,
                "output_devices": runtime.audio.backend.output_devices(),
            },
            "interaction": {
                "version": C.INTERACTION_CONTRACT_VERSION,
                "provider": runtime.interaction.provider.name,
                "simulated": runtime.interaction.provider.simulated,
                "devices": runtime.interaction.provider.devices(),
                "states": C.INTERACTION_STATES,
                "events": C.INTERACTION_EVENTS,
            },
            "speech": {
                "version": C.SPEECH_CONTRACT_VERSION,
                "enabled": runtime.speech.health()["enabled"]
                           if runtime.speech else False,
                "provider": (runtime.speech.provider.name
                             if runtime.speech else None),
                "simulated": (runtime.speech.provider.simulated
                              if runtime.speech else None),
                "modes": C.SPEECH_MODES,
                "match_strategies": C.SPEECH_MATCH_STRATEGIES,
                "events": C.SPEECH_EVENTS,
            },
        })

    @bp.route("/events")
    def events():
        limit = min(int(request.args.get("limit", 100)), 500)
        return respond({"events": runtime.events.list(limit)})

    # -- System Health & Diagnostics (SHDE) ---------------------------------

    def _health():
        if runtime.health is None:
            return fail("health_disabled",
                        "diagnostic engine disabled in config", 503)
        return None

    @bp.route("/health/system")
    def health_system():
        e = _health()
        if e:
            return e
        return respond(runtime.health.overview())

    @bp.route("/health/subsystems")
    def health_subsystems():
        e = _health()
        if e:
            return e
        return respond({
            "subsystems": [runtime.health.record(s)
                           for s in runtime.health._providers]})

    @bp.route("/health/subsystems/<sub_id>")
    def health_subsystem(sub_id):
        e = _health()
        if e:
            return e
        # subsystem ids contain ':' — allow the raw form and provider list
        rec = runtime.health.record(sub_id)
        if rec is None:
            return fail(C.ERR_NOT_FOUND,
                        f"unknown subsystem '{sub_id}'", 404)
        return respond({"subsystem": rec})

    @bp.route("/health/events")
    def health_events():
        e = _health()
        if e:
            return e
        since = request.args.get("since")
        return respond({"events": runtime.health.events(
            limit=min(int(request.args.get("limit", 100)), 500),
            subsystem_id=request.args.get("subsystem"),
            device_id=request.args.get("device"),
            severity=request.args.get("severity"),
            event_type=request.args.get("type"),
            since=float(since) if since else None)})

    @bp.route("/health/faults")
    def health_faults():
        e = _health()
        if e:
            return e
        lifecycle = request.args.get("lifecycle")
        return respond({"faults": runtime.health.faults(
            lifecycle=lifecycle.split(",") if lifecycle else
            ("detected", "confirmed", "active"))})

    @bp.route("/health/metrics/<sub_id>/<metric>")
    def health_metrics(sub_id, metric):
        e = _health()
        if e:
            return e
        since = request.args.get("since")
        return respond({"subsystem_id": sub_id, "metric": metric,
                        "points": runtime.health.metrics(
                            sub_id, metric,
                            since=float(since) if since else None,
                            limit=min(int(request.args.get("limit", 200)),
                                      1000))})

    @bp.route("/health/snapshot")
    def health_snapshot():
        e = _health()
        if e:
            return e
        snap = runtime.health.snapshot(runtime_info={
            "runtime": C.RUNTIME_NAME, "version": C.VERSION,
            "device_id": runtime.config.device_id,
            "state": runtime.sm.state,
            "config": runtime.config.to_safe_dict()})
        return respond(snap)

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

    @bp.route("/assets/<asset_id>/meta", methods=["PATCH", "POST"])
    def asset_meta_update(asset_id):
        p = request.get_json(force=True, silent=True) or {}
        meta = p.get("meta") or p
        result = runtime.update_asset_meta(asset_id, meta, _correlation())
        if result is None:
            return fail(C.ERR_NOT_FOUND, "asset not found", 404)
        return respond(result)

    @bp.route("/assets/upload", methods=["POST"])
    def asset_upload():
        corr = _correlation()
        t0 = time.monotonic()
        stage = "receive"
        # Wrap wsgi.input so a truncated/stalled body reports exactly
        # how many bytes the server consumed before failing.
        counted = None
        raw_in = request.environ.get("wsgi.input")
        if raw_in is not None:
            counted = _CountingInput(raw_in)
            request.environ["wsgi.input"] = counted
        # Arrival is logged BEFORE the multipart body is touched —
        # headers are already parsed, so a body that stalls or dies
        # mid-transfer still leaves a diagnosable 'start' entry with no
        # matching 'complete' (the 13:49 read-timeout incident was
        # invisible precisely because nothing logged request arrival).
        runtime.events.log(
            "asset_upload_start", "asset upload request received",
            correlation_id=corr,
            data={"content_length": request.content_length,
                  "remote": request.remote_addr})
        try:
            # request.files/request.form lazy-parse the whole body —
            # the receive window ends when this returns.
            f = request.files.get("file")
            meta = request.form.to_dict()
        except Exception as e:
            import traceback
            runtime.events.log(
                "asset_upload_failed",
                f"upload body parse failed: "
                f"{type(e).__name__}: {e}",
                severity="warning", correlation_id=corr,
                data={"stage": stage,
                      "exception_class": type(e).__name__,
                      "bytes_consumed": counted.n if counted else None,
                      "content_length": request.content_length,
                      "elapsed_s": round(time.monotonic() - t0, 3),
                      "traceback": traceback.format_exc()[-800:]})
            raise
        if not f or not f.filename:
            return fail(C.ERR_VALIDATION, "no file")
        t_received = time.monotonic()
        asset_id = meta.get("asset_id") or new_correlation_id()
        checksum = meta.pop("checksum_sha256", None)
        try:
            expected_size = int(meta.pop("file_size", "") or "") or None
        except (TypeError, ValueError):
            expected_size = None
        runtime.events.log(
            "asset_upload_body",
            f"upload body received for {asset_id}",
            correlation_id=corr,
            data={"asset_id": asset_id, "filename": f.filename,
                  "bytes": counted.n if counted else
                           request.content_length,
                  "receive_s": round(t_received - t0, 3)})
        if not runtime.assets.begin_upload(asset_id):
            return fail(C.ERR_CONFLICT,
                        f"upload already in progress for {asset_id}",
                        409)
        try:
            stage = "validate"
            path, digest, size = runtime.assets.store(
                f.stream, asset_id, f.filename, meta=meta,
                checksum=checksum, expected_size=expected_size)
        except ValueError as e:
            runtime.events.log(
                "asset_upload_failed", f"upload validation failed: {e}",
                severity="warning", correlation_id=corr,
                data={"asset_id": asset_id, "stage": stage,
                      "elapsed_s": round(time.monotonic() - t0, 3)})
            return fail(C.ERR_CHECKSUM_MISMATCH, str(e), 422)
        except OSError as e:
            runtime.events.log(
                "asset_upload_failed", f"upload store failed: {e}",
                severity="error", correlation_id=corr,
                data={"asset_id": asset_id, "stage": "store",
                      "elapsed_s": round(time.monotonic() - t0, 3)})
            return fail(C.ERR_INTERNAL, f"store failed: {e}", 500)
        finally:
            runtime.assets.end_upload(asset_id)
        t_done = time.monotonic()
        runtime.events.log(
            "asset_upload_complete",
            f"asset {asset_id} stored ({size} bytes, checksum verified)",
            correlation_id=corr,
            data={"asset_id": asset_id, "filename": f.filename,
                  "bytes": size, "checksum_verified": True,
                  "receive_s": round(t_received - t0, 3),
                  "validate_s": round(t_done - t_received, 3),
                  "total_s": round(t_done - t0, 3)})
        # bake-mode deployments warm this asset's canvas at deploy time
        # rather than mid-scene on first play — a no-op otherwise.
        runtime.media.prebake_canvases(
            [{"path": path, "meta": meta, "asset_id": asset_id}])
        return respond({"asset_id": asset_id, "checksum_sha256": digest,
                        "size": size, "checksum_verified": True}, 201)

    # -- playback -------------------------------------------------------------

    @bp.route("/system/shutdown", methods=["POST"])
    def system_shutdown():
        """Operator power-off — validated here (bearer token OR remote
        session + CSRF, enforced by the blueprint auth gate), coordinated
        by SystemShutdown on a worker so this ack returns long before
        the OS is asked to power off. Idempotent: repeats while pending
        report the in-flight request instead of failing."""
        p = request.get_json(force=True, silent=True) or {}
        reason = str(p.get("reason") or "operator request")[:200]
        source = ("remote_console" if session.get("remote_auth")
                  else "api")
        res = runtime.system_shutdown.request(reason=reason,
                                              source=source)
        if res.get("already_pending"):
            # idempotent acknowledgement — not an error
            return respond({"shutdown": "pending",
                            "accepted": False,
                            "duplicate": True,
                            "requested": res["requested"]})
        return respond({"shutdown": "accepted",
                        "requested": res["requested"]}, 202)

    @bp.route("/system/shutdown/status", methods=["GET"])
    def system_shutdown_status():
        return respond({"shutdown": runtime.system_shutdown.snapshot()})

    @bp.route("/playback/play", methods=["POST"])
    def play():
        if runtime.shutdown_pending:
            return fail("shutdown_pending",
                        "system shutdown in progress", 409)
        p = request.get_json(force=True, silent=True) or {}
        path = None
        meta = {}
        label = None
        asset_id = None
        if p.get("asset_id"):
            entry = runtime.assets.get(p["asset_id"])
            path = runtime.assets.path_for(p["asset_id"])
            if not path:
                return fail(C.ERR_ASSET_MISSING,
                            f"asset {p['asset_id']} not on device", 404)
            meta = (entry or {}).get("meta", {})
            label = meta.get("name") or (entry or {}).get("filename")
            asset_id = p["asset_id"]
        elif p.get("path"):
            # Restrict ad-hoc paths to the media dir — no arbitrary file reads.
            path = runtime.assets.media_dir / p["path"]
            if not str(path).startswith(str(runtime.assets.media_dir)):
                return fail(C.ERR_VALIDATION, "invalid path")
            if not path.exists():
                return fail(C.ERR_ASSET_MISSING, "file not found", 404)
            label = p["path"]
        else:
            return fail(C.ERR_VALIDATION, "asset_id or path required")
        es = getattr(runtime.media.backend, "executor_state",
                     lambda: {})()
        if es.get("fatal"):
            # Queuing against a deadlocked executor would report
            # 'starting' forever — reject so Studio sees the truth.
            return fail("media_executor_stalled",
                        f"media executor deadlocked in "
                        f"'{es.get('fatal_cmd')}' — supervised restart "
                        "in progress", 503)
        runtime.play_media(str(path), loop=bool(p.get("loop")),
                           media_type=p.get("media_type"),
                           label=label, asset_id=asset_id, meta=meta,
                           corr=_correlation())
        return respond({"playing": runtime.media.current,
                        "playback": runtime.media.playback_status(),
                        "state": runtime.sm.state})

    @bp.route("/playback/stop", methods=["POST"])
    def playback_stop():
        runtime.stop_playback()
        return respond({"stopped": True, "state": runtime.sm.state})

    @bp.route("/playback/black", methods=["POST"])
    def playback_black():
        result = runtime.go_dormant() or {}
        return respond({"state": runtime.sm.state,
                        "black": result.get("black", True),
                        "surface": result.get("surface")})

    @bp.route("/playback/volume", methods=["POST"])
    def volume():
        """Operator volume = character_media bus level. The AudioEngine
        mixer is the single writer to the player — effective output is
        master × bus × duck, applied identically to manual and directed
        playback."""
        p = request.get_json(force=True, silent=True) or {}
        try:
            level = int(p.get("volume"))
            if not (0 <= level <= 100):
                raise ValueError
        except (TypeError, ValueError):
            return fail(C.ERR_VALIDATION, "volume must be an integer 0-100")
        runtime.audio.set_volume(C.AUDIO_BUS_MEDIA, level)
        runtime.events.log("playback_volume",
                           f"media bus volume set to {level}",
                           correlation_id=_correlation())
        return respond({"bus": C.AUDIO_BUS_MEDIA, "level": level,
                        "volume": level,
                        "effective": runtime.media.volume})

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

    @bp.route("/experiences", methods=["GET"])
    def exp_list():
        """Published experience catalog — id/name/character/kind plus
        launch-readiness metadata. Read-only adapter (Sprint 1A): Studio
        kept its own catalog so a device-side listing never existed;
        the remote console (and any local operator) needs it."""
        armed = set(getattr(runtime.director, "_defs", None) or {})
        out = []
        for eid, exp in (runtime.experiences or {}).items():
            if not isinstance(exp, dict):
                continue
            info = exp.get("experience") \
                if isinstance(exp.get("experience"), dict) else exp
            out.append({
                "id": eid,
                "name": info.get("name") or eid,
                "character_id": info.get("character_id"),
                "version": info.get("version"),
                "kind": info.get("kind") or
                        ("directed" if exp.get("scenes") else "sequence"),
                "auto": bool((info.get("activation") or {}).get("auto")),
                "tags": info.get("tags") or [],
                "scenes": len(exp.get("scenes") or []),
                "director_armed": eid in armed,
            })
        out.sort(key=lambda e: (e["name"] or "").lower())
        return respond({"experiences": out})

    @bp.route("/experiences/execute", methods=["POST"])
    def exp_execute():
        p = request.get_json(force=True, silent=True) or {}
        exp = p.get("experience") or \
            runtime.experiences.get(p.get("experience_id"))
        if not exp:
            return fail(C.ERR_NOT_FOUND, "experience not deployed", 404)
        if runtime.shutdown_pending:
            return fail("shutdown_pending",
                        "system shutdown in progress", 409)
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
        runtime.director.abort("experience stop requested")
        runtime.events.log("playback_stopped", "experience stopped",
                           correlation_id=_correlation())
        return respond({"stopped": True})

    # -- Experience Director (directed definitions) -------------------------------

    @bp.route("/experiences/definition", methods=["POST"])
    def exp_deploy_directed():
        """Deploy a published directed definition (Experience->Scenes->Cues).
        Structural validation only; Studio validates references at publish."""
        p = request.get_json(force=True, silent=True) or {}
        d = p.get("definition")
        if not d:
            return fail(C.ERR_VALIDATION, "definition required")
        from .experience_director import DirectorError
        try:
            res = runtime.director.deploy(d)
        except DirectorError as e:
            return fail(e.code, str(e), 400 if e.code != "busy" else 409)
        runtime.experiences[d["experience"]["id"]] = d
        runtime.save_experiences()
        return respond(res)

    @bp.route("/experiences/director", methods=["GET"])
    def exp_director_status():
        return respond({"director": runtime.director.snapshot()})

    @bp.route("/experiences/start", methods=["POST"])
    def exp_director_start():
        p = request.get_json(force=True, silent=True) or {}
        from .experience_director import DirectorError
        try:
            res = runtime.director.start(
                p.get("experience_id"), scene_id=p.get("scene_id"),
                auto=bool(p.get("auto")),
                trigger={"kind": "auto" if p.get("auto") else "api",
                         # trigger provenance — "remote" marks
                         # remote-console launches in Run Reports
                         "source": ("remote" if p.get("source") == "remote"
                                    else "experiences/start")})
        except DirectorError as e:
            return fail(e.code, str(e),
                        409 if e.code in ("busy", "shutdown_pending")
                        else 400)
        return respond(res, 202)

    @bp.route("/experiences/abort", methods=["POST"])
    def exp_director_abort():
        res = runtime.director.abort("operator abort")
        return respond(res or {"aborted": False})

    @bp.route("/experiences/depart", methods=["POST"])
    def exp_director_depart():
        return respond(runtime.director.depart())

    @bp.route("/experiences/estop", methods=["POST"])
    def exp_director_estop():
        p = request.get_json(force=True, silent=True) or {}
        res = runtime.director.emergency_stop(p.get("reason", "api e-stop"))
        return respond(res or {"estop": True})

    @bp.route("/experiences/event", methods=["POST"])
    def exp_director_event():
        """Inject a normalized experience event (sensors, subsystem acks,
        manual triggers)."""
        p = request.get_json(force=True, silent=True) or {}
        if not p.get("type"):
            return fail(C.ERR_VALIDATION, "event.type required")
        p.setdefault("source", "api")
        res = runtime.director.handle_event(p)
        return respond(res)

    # -- AudioEngine ----------------------------------------------------------

    @bp.route("/audio/status", methods=["GET"])
    def audio_status():
        snap = runtime.audio.snapshot()
        # Applied player volume — closes the diagnostics loop
        # (requested → bus → effective → applied).
        try:
            snap.setdefault("media_link", {})["player_pct"] = \
                runtime.media.volume
        except Exception:
            pass
        return respond({"audio": snap})

    @bp.route("/audio/play", methods=["POST"])
    def audio_play():
        """Direct playback — manual ops supersede the active experience's
        audio the same way manual video does (they abort the exec)."""
        p = request.get_json(force=True, silent=True) or {}
        path = p.get("path")
        aid = p.get("asset_id")
        if aid and not path:
            path = runtime.assets.path_for(aid)
        if not path:
            return fail(C.ERR_VALIDATION, "asset_id or path required")
        try:
            inst = runtime.audio.play(
                source=path, bus=p.get("bus", C.AUDIO_BUS_SFX),
                asset_id=aid, loop=bool(p.get("loop")),
                gain=p.get("gain", 100),
                duration_s=p.get("duration_s"),
                fade_in_ms=p.get("fade_in_ms", 0),
                dialogue=bool(p.get("dialogue")),
                owner="api")
        except Exception as e:
            return fail("audio_error", str(e), 502)
        return respond({"instance": inst.id, "bus": inst.bus,
                        "simulated": runtime.audio.simulated}, 202)

    @bp.route("/audio/stop", methods=["POST"])
    def audio_stop():
        p = request.get_json(force=True, silent=True) or {}
        n = runtime.audio.stop(inst_id=p.get("instance"),
                               bus=p.get("bus"),
                               fade_out_ms=p.get("fade_out_ms", 0))
        return respond({"stopped": n})

    @bp.route("/audio/stop_all", methods=["POST"])
    def audio_stop_all():
        return respond({"stopped": runtime.audio.stop_all()})

    @bp.route("/audio/volume", methods=["POST"])
    def audio_volume():
        p = request.get_json(force=True, silent=True) or {}
        try:
            runtime.audio.set_volume(p.get("bus", C.AUDIO_BUS_MASTER),
                                     p.get("level", 60))
        except Exception as e:
            return fail(C.ERR_VALIDATION, str(e))
        return respond({"bus": p.get("bus", C.AUDIO_BUS_MASTER),
                        "level": p.get("level", 60)})

    @bp.route("/audio/mute", methods=["POST"])
    def audio_mute():
        p = request.get_json(force=True, silent=True) or {}
        try:
            runtime.audio.set_mute(p.get("bus", C.AUDIO_BUS_MASTER),
                                   bool(p.get("muted", True)))
        except Exception as e:
            return fail(C.ERR_VALIDATION, str(e))
        return respond({"bus": p.get("bus", C.AUDIO_BUS_MASTER),
                        "muted": bool(p.get("muted", True))})

    @bp.route("/audio/solo", methods=["POST"])
    def audio_solo():
        p = request.get_json(force=True, silent=True) or {}
        try:
            runtime.audio.set_solo(p.get("bus"),
                                   bool(p.get("soloed", True)))
        except Exception as e:
            return fail(C.ERR_VALIDATION, str(e))
        return respond({"bus": p.get("bus"),
                        "soloed": bool(p.get("soloed", True))})

    @bp.route("/audio/ducking", methods=["POST"])
    def audio_ducking():
        p = request.get_json(force=True, silent=True) or {}
        runtime.audio.set_ducking(p)
        return respond({"ducking": runtime.audio.duck_policy})

    @bp.route("/audio/av_sync", methods=["POST"])
    def audio_av_sync():
        """Lip-sync calibration — video leads embedded audio by this
        many ms (compensation applied at arm time). Persisted."""
        p = request.get_json(force=True, silent=True) or {}
        try:
            ms = runtime.set_av_sync_ms(int(p.get("ms", 0)))
        except Exception as e:
            return fail(C.ERR_VALIDATION, str(e))
        return respond({"av_sync_ms": ms})

    @bp.route("/audio/test", methods=["POST"])
    def audio_test():
        """Short test tone/clip on a chosen bus — explicit user action."""
        p = request.get_json(force=True, silent=True) or {}
        bus = p.get("bus", C.AUDIO_BUS_SFX)
        if bus not in C.AUDIO_BUSES or bus == C.AUDIO_BUS_MASTER:
            return fail(C.ERR_VALIDATION, f"unknown bus '{bus}'")
        path = p.get("path")
        aid = p.get("asset_id")
        if aid and not path:
            path = runtime.assets.path_for(aid)
        if not path:
            return fail(C.ERR_VALIDATION,
                        "test needs a real asset_id/path — no tones "
                        "are fabricated", 422)
        try:
            inst = runtime.audio.play(source=path, bus=bus, asset_id=aid,
                                      duration_s=p.get("duration_s", 3),
                                      owner="api-test")
        except Exception as e:
            return fail("audio_error", str(e), 502)
        return respond({"instance": inst.id, "bus": bus,
                        "simulated": runtime.audio.simulated}, 202)

    # -- sink-queue diagnostics (long-uptime AV-sync, P1B/P1C) ------------

    @bp.route("/audio/output", methods=["GET"])
    def audio_output_info():
        """Output-stream identity + queue/backlog evidence — pipe
        occupancy, ALSA kernel delay, stream age, write pacing."""
        return respond({"output": runtime.audio.output_info()})

    @bp.route("/audio/output/reopen", methods=["POST"])
    def audio_output_reopen():
        """P1B isolation lever — rebuild the aplay stream without a
        runtime restart. Refused while sources are live (idle only)."""
        res = runtime.audio.reopen_audio_output()
        runtime.events.log("audio_output_reopen",
                           "diagnostic output stream reopen",
                           correlation_id=_correlation(), data=res)
        if not res.get("reopened"):
            return fail("conflict", res.get("reason", "reopen failed"),
                        409)
        return respond(res)

    @bp.route("/audio/queue_cap", methods=["GET", "POST"])
    def audio_queue_cap():
        """Bounded-queue regulator knob (ms). 0=off (default = unchanged
        behavior). Live-only — deliberately not persisted."""
        if request.method == "POST":
            p = request.get_json(force=True, silent=True) or {}
            res = runtime.audio.set_sink_queue_cap(p.get("ms", 0))
            if res.get("error"):
                return fail(C.ERR_VALIDATION, res["error"])
            runtime.events.log("audio_queue_cap",
                               "sink queue cap changed",
                               correlation_id=_correlation(), data=res)
            return respond(res)
        return respond({"sink_queue_cap_ms":
                        runtime.audio.sink_queue_cap_ms})

    # -- Guest Interaction Engine (GIE) --------------------------------------

    @bp.route("/interaction/status", methods=["GET"])
    def interaction_status():
        return respond({"interaction": runtime.interaction.status()})

    @bp.route("/interaction/devices", methods=["GET"])
    def interaction_devices():
        return respond({"devices": runtime.interaction.provider.devices(),
                        "provider": runtime.interaction.provider.name,
                        "simulated":
                            runtime.interaction.provider.simulated})

    @bp.route("/interaction/config", methods=["GET", "POST"])
    def interaction_config():
        if request.method == "GET":
            return respond({"config":
                            dict(runtime.interaction._cfg)})
        p = request.get_json(force=True, silent=True) or {}
        res = runtime.interaction.update_config(p)
        if res.get("errors"):
            return fail(C.ERR_VALIDATION, "; ".join(res["errors"]))
        runtime.events.log("interaction_config",
                           "interaction config updated",
                           correlation_id=_correlation(),
                           data=res.get("applied"))
        return respond(res)

    @bp.route("/interaction/arm", methods=["POST"])
    def interaction_arm():
        p = request.get_json(force=True, silent=True) or {}
        return respond(runtime.interaction.arm(p), 202)

    @bp.route("/interaction/cancel", methods=["POST"])
    def interaction_cancel():
        return respond(runtime.interaction.cancel("api"))

    @bp.route("/interaction/calibrate", methods=["POST"])
    def interaction_calibrate():
        """Ambient noise calibration — engine-orchestrated so the
        accepted floor flows through update_config and PERSISTS (R0103:
        provider-level calibrate dropped the result at restart, leaving
        threshold = -60 + margin). Async; progress/terminal events land
        as interaction.calibration_* in the journal."""
        p = request.get_json(force=True, silent=True) or {}
        try:
            secs = float(p.get("seconds", 2.0))
        except (TypeError, ValueError):
            return fail(C.ERR_VALIDATION, "seconds must be numeric")
        r = runtime.interaction.calibrate(
            {"seconds": secs,
             "retries": int(p.get("retries", 0)),
             "timeout_s": float(p.get("timeout_s", 15.0))})
        if not r.get("calibrating"):
            return fail("calibration_rejected",
                        r.get("reason") or "rejected", 409)
        return respond(r, 202)

    @bp.route("/interaction/calibrate/cancel", methods=["POST"])
    def interaction_calibrate_cancel():
        return respond(
            runtime.interaction.cancel_calibration("api"))

    @bp.route("/interaction/simulate", methods=["POST"])
    def interaction_simulate():
        """Simulation controls — only functional on the simulated
        provider; honest 422 on physical capture."""
        p = request.get_json(force=True, silent=True) or {}
        prov = runtime.interaction.provider
        if not getattr(prov, "simulated", False):
            return fail("not_simulated",
                        "simulation controls need the simulated "
                        "provider", 422)
        action = p.get("action")
        fns = {"speech": lambda: prov.simulate_speech(
                   ms=int(p.get("ms", 800)),
                   level_dbfs=float(p.get("level_dbfs", -30.0))),
               "silence": lambda: prov.simulate_silence(
                   ms=int(p.get("ms", 2000))),
               "response": lambda: prov.simulate_response(
                   speech_ms=int(p.get("speech_ms", 800)),
                   trail_ms=int(p.get("trail_ms", 1800))),
               "timeout": prov.simulate_timeout,
               "failure": lambda: prov.inject_failure(
                   p.get("error", "simulated device failure"))}
        fn = fns.get(action)
        if not fn:
            return fail(C.ERR_VALIDATION,
                        f"action must be one of {sorted(fns)}")
        return respond({"simulated": True, **fn()})

    # -- Speech Recognition Engine (v0.8) ------------------------------------

    def _speech():
        """Optional component — failed init degrades readiness but
        must not turn every speech endpoint into an unhandled 500."""
        if runtime.speech is None:
            return fail(C.ERR_UNSUPPORTED,
                        "speech engine unavailable", 503)
        return None

    @bp.route("/speech/status", methods=["GET"])
    def speech_status():
        e = _speech()
        if e:
            return e
        return respond({"speech": runtime.speech.status()})

    @bp.route("/speech/config", methods=["GET", "POST"])
    def speech_config():
        e = _speech()
        if e:
            return e
        if request.method == "GET":
            return respond({"config": dict(runtime.speech._cfg)})
        p = request.get_json(force=True, silent=True) or {}
        res = runtime.speech.update_config(p)
        if res.get("errors"):
            return fail(C.ERR_VALIDATION, "; ".join(res["errors"]))
        runtime.events.log("speech_config", "speech config updated",
                           correlation_id=_correlation(),
                           data=res.get("applied"))
        return respond(res)

    @bp.route("/speech/models", methods=["GET"])
    def speech_models():
        e = _speech()
        if e:
            return e
        from .speech import discover_models
        cfg = runtime.speech._cfg
        from .speech.providers import default_models_dir
        return respond({
            "models": discover_models(cfg.get("models_dir")
                                      or default_models_dir()),
            "active_model": runtime.speech.provider.status()
                            .get("model_path"),
            "provider": runtime.speech.provider.name,
            "vosk_installed": runtime.speech.provider.status()
                              .get("vosk_installed")})

    @bp.route("/speech/mode", methods=["POST"])
    def speech_mode():
        e = _speech()
        if e:
            return e
        p = request.get_json(force=True, silent=True) or {}
        res = runtime.speech.set_mode(p.get("mode"))
        if res.get("error"):
            return fail(C.ERR_VALIDATION, res["error"])
        runtime.events.log("speech_mode", f"speech mode -> {res['mode']}",
                           correlation_id=_correlation(),
                           data={"mode": res["mode"]})
        return respond(res)

    @bp.route("/speech/rules", methods=["GET", "PUT", "POST"])
    def speech_rules():
        e = _speech()
        if e:
            return e
        if request.method == "GET":
            return respond({"rules": runtime.speech.rules()})
        p = request.get_json(force=True, silent=True) or {}
        if request.method == "PUT":
            res = runtime.speech.set_rules(p.get("rules") or [])
        else:
            res = runtime.speech.upsert_rule(p.get("rule") or p)
        if res.get("errors"):
            return fail(C.ERR_VALIDATION, "; ".join(res["errors"]))
        runtime.events.log("speech_rules", "voice activation rules "
                           "updated", correlation_id=_correlation())
        return respond(res)

    @bp.route("/speech/rules/<rule_id>", methods=["DELETE"])
    def speech_rule_delete(rule_id):
        e = _speech()
        if e:
            return e
        res = runtime.speech.delete_rule(rule_id)
        if not res.get("deleted"):
            return fail(C.ERR_NOT_FOUND, f"rule '{rule_id}' not found",
                        404)
        return respond(res)

    @bp.route("/speech/test", methods=["POST"])
    def speech_test():
        """Dry-run activation rules against supplied text — diagnostics
        only, never launches an experience."""
        e = _speech()
        if e:
            return e
        p = request.get_json(force=True, silent=True) or {}
        text = p.get("text")
        if not text:
            return fail(C.ERR_VALIDATION, "text required")
        return respond(runtime.speech.test_match(text))

    @bp.route("/speech/control", methods=["POST"])
    def speech_control():
        """clear_transcript | clear_journal | reset (recognizer buffer)."""
        e = _speech()
        if e:
            return e
        p = request.get_json(force=True, silent=True) or {}
        action = p.get("action")
        if action == "clear_transcript":
            return respond(runtime.speech.clear_transcripts())
        if action == "clear_journal":
            return respond(runtime.speech.clear_journal())
        if action == "reset":
            runtime.speech.provider.reset()
            return respond({"reset": True})
        return fail(C.ERR_VALIDATION,
                    "action must be clear_transcript|clear_journal|reset")

    @bp.route("/speech/simulate", methods=["POST"])
    def speech_simulate():
        """Scripted transcript injection — simulated provider only."""
        e = _speech()
        if e:
            return e
        p = request.get_json(force=True, silent=True) or {}
        prov = runtime.speech.provider
        if not getattr(prov, "simulated", False):
            return fail("not_simulated",
                        "simulation controls need the simulated speech "
                        "provider", 422)
        action = p.get("action")
        if action == "partial":
            prov.feed_partial(p.get("text", ""))
            return respond({"simulated": True, "fed": "partial"})
        if action == "final":
            prov.feed_final(p.get("text", ""),
                            confidence=p.get("confidence"))
            return respond({"simulated": True, "fed": "final"})
        if action == "text":
            prov.feed_text(p.get("text", ""),
                           confidence=p.get("confidence", 0.9))
            return respond({"simulated": True, "fed": "text"})
        if action == "failure":
            return respond({"simulated": True,
                            **prov.inject_failure(
                                p.get("error",
                                      "simulated recognition failure"))})
        return fail(C.ERR_VALIDATION,
                    "action must be partial|final|text|failure")

    @bp.route("/speech/journal", methods=["GET"])
    def speech_journal():
        e = _speech()
        if e:
            return e
        limit = min(int(request.args.get("limit", 100)), 500)
        return respond({"events": runtime.speech.journal(limit)})

    @bp.route("/speech/groups", methods=["GET"])
    def speech_groups():
        """Encounter-sequence state — history, cooldowns, pending
        selections per group (P1b observability)."""
        e = _speech()
        if e:
            return e
        return respond({"groups": runtime.speech.group_status()})

    @bp.route("/speech/groups/reset", methods=["POST"])
    def speech_groups_reset():
        """Operator reset of encounter history — one group or all.
        Persists; restart preserves the reset."""
        e = _speech()
        if e:
            return e
        p = request.get_json(force=True, silent=True) or {}
        res = runtime.speech.reset_group_history(p.get("group_id"))
        if not res.get("reset") and res.get("reason") == "run_active":
            return fail("run_active",
                        "a sequence experience is in flight — abort it "
                        "before resetting progression", 409)
        runtime.events.log("speech_groups_reset",
                           "encounter history reset",
                           correlation_id=_correlation(),
                           data={"group_id": p.get("group_id")})
        return respond(res)

    @bp.route("/speech/sequences", methods=["GET", "PUT", "POST"])
    def speech_sequences():
        """Standalone summoning sequences — specs + live progression."""
        e = _speech()
        if e:
            return e
        if request.method == "GET":
            return respond({"sequences": runtime.speech.sequences()})
        p = request.get_json(force=True, silent=True) or {}
        if request.method == "PUT":
            res = runtime.speech.set_sequences(
                p.get("sequences") or [])
        else:
            res = runtime.speech.upsert_sequence(
                p.get("sequence") or p)
        if res.get("errors"):
            return fail(C.ERR_VALIDATION, "; ".join(res["errors"]))
        runtime.events.log("speech_sequences",
                           "summoning sequences updated",
                           correlation_id=_correlation())
        return respond(res)

    @bp.route("/speech/sequences/<sid>", methods=["DELETE"])
    def speech_sequence_delete(sid):
        e = _speech()
        if e:
            return e
        res = runtime.speech.delete_sequence(sid)
        if not res.get("deleted"):
            if res.get("reason") == "referenced":
                return fail("referenced",
                            f"sequence '{sid}' is referenced by voice "
                            f"rules {res.get('rules')} — retarget or "
                            "delete those rules first", 409)
            return fail(C.ERR_NOT_FOUND,
                        f"sequence '{sid}' not found", 404)
        return respond(res)

    @bp.route("/speech/sequences/reset", methods=["POST"])
    def speech_sequence_reset():
        """Reset one sequence's progression + cooldowns — same engine
        path as /speech/groups/reset; refuses while a run is active."""
        e = _speech()
        if e:
            return e
        p = request.get_json(force=True, silent=True) or {}
        res = runtime.speech.reset_group_history(
            p.get("sequence_id") or p.get("id"))
        if not res.get("reset") and res.get("reason") == "run_active":
            return fail("run_active",
                        "a sequence experience is in flight — abort it "
                        "before resetting progression", 409)
        return respond(res)

    @bp.route("/experiences/log", methods=["GET"])
    def exp_director_log():
        """Director-relevant execution log slice (bounded ring)."""
        limit = min(int(request.args.get("limit", 100)), 500)
        types = {"experience_requested", "experience_started",
                 "scene_entered", "scene_completed", "scene_transition",
                 "cue_started", "cue_completed", "cue_failed",
                 "experience_completed", "experience_aborted",
                 "experience_faulted", "presence_confirmed",
                 "presence_lost", "manual_override", "emergency_stop",
                 "state_transition", "playback_started",
                 "playback_completed", "playback_failed"}
        evts = [e for e in runtime.events.list(limit)
                if e.get("event_type") in types or
                e.get("source") == "director"]
        exec_id = request.args.get("exec_id")
        if exec_id:
            evts = [e for e in evts
                    if (e.get("data") or {}).get("exec_id") == exec_id
                    or e.get("correlation_id") == exec_id]
        return respond({"events": evts})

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

    # -- animation lifecycle ----------------------------------------------------

    @bp.route("/animation/state", methods=["POST"])
    def animation_state():
        p = request.get_json(force=True, silent=True) or {}
        target = p.get("state")
        if target not in C.RUNTIME_STATES:
            return fail(C.ERR_VALIDATION, "unknown state")
        if p.get("character_id"):
            runtime.active_character = p["character_id"]
        ok_, result = runtime.request_lifecycle_state(target, _correlation())
        if not ok_:
            return fail(C.ERR_INVALID_STATE, result, 409)
        return respond({"state": runtime.sm.state})

    @bp.route("/animation/category", methods=["POST"])
    def animation_category():
        """Control Center: trigger one clip in a canonical media category.
        Auto mode picks via the deployed profile's selection logic (or
        on-device assets tagged with the category); asset_id forces a
        specific clip (manual mode)."""
        p = request.get_json(force=True, silent=True) or {}
        category = p.get("category")
        if not category or category not in C.MEDIA_CATEGORIES:
            return fail(C.ERR_VALIDATION, "unknown category")
        if p.get("character_id"):
            runtime.active_character = p["character_id"]
        result = runtime.play_category(
            category, character_id=p.get("character_id"),
            asset_id=p.get("asset_id"), loop=bool(p.get("loop")),
            selection=p.get("selection"),
            corr=_correlation())
        if not result.get("triggered"):
            code = C.ERR_MAINTENANCE if "maintenance" in \
                (result.get("error") or "") else C.ERR_ASSET_MISSING
            return fail(code, result.get("error"), 409)
        return respond({**result,
                        "playback": runtime.media.playback_status(),
                        "state": runtime.sm.state})

    @bp.route("/characters/deploy", methods=["POST"])
    def char_deploy():
        p = request.get_json(force=True, silent=True) or {}
        profile = p.get("profile") or p
        try:
            deployed = runtime.animations.deploy_profile(profile)
        except ValueError as e:
            return fail(C.ERR_VALIDATION, str(e))
        runtime.save_profiles()
        runtime.events.log("character_selected",
                           f"animation profile deployed: "
                           f"{deployed['character_id']}",
                           correlation_id=_correlation())
        return respond({"deployed": deployed["character_id"]}, 201)

    @bp.route("/characters")
    def char_list():
        return respond({"profiles": runtime.animations.profiles,
                        "active_character_id": runtime.active_character})

    @bp.route("/characters/<cid>", methods=["DELETE"])
    def char_delete(cid):
        if runtime.animations.remove_profile(cid):
            runtime.save_profiles()
            return respond({"deleted": cid})
        return fail(C.ERR_NOT_FOUND, "profile not found", 404)

    # -- display management --------------------------------------------------------

    @bp.route("/display/status")
    def display_status():
        return respond(runtime.display_status())

    @bp.route("/display/config", methods=["GET", "POST"])
    def display_config():
        if request.method == "GET":
            return respond({"configured": runtime.media.display_cfg,
                            "detected": runtime.display_status()
                            .get("detected")})
        p = request.get_json(force=True, silent=True) or {}
        problems, applied = runtime.media.set_display_config(p)
        if problems:
            return fail(C.ERR_VALIDATION, "; ".join(problems))
        runtime.save_display_config()
        runtime.events.log(
            "display_config_changed", "display config applied",
            correlation_id=_correlation(),
            data={"config": {k: v for k, v in p.items()
                             if k in runtime.media.display_cfg},
                  "applied": applied})
        return respond({"configured": runtime.media.display_cfg,
                        "applied": applied})

    @bp.route("/display/prebake", methods=["POST"])
    def display_prebake():
        """Warm the canvas-bake cache for deployed assets — moves the
        first-play ffmpeg transcode to deploy time. Body: optional
        {"assets": [asset_id, ...]} to limit the set."""
        p = request.get_json(force=True, silent=True) or {}
        ids = set(p.get("assets") or [])
        assets = []
        for e in runtime.assets.list():
            if ids and e.get("asset_id") not in ids:
                continue
            path = runtime.assets.media_dir / e["key"]
            if not path.exists():
                continue
            assets.append({"path": path, "meta": e.get("meta") or {},
                           "asset_id": e.get("asset_id")})
        result = runtime.media.prebake_canvases(assets)
        runtime.events.log("display_prebake",
                           f"canvas prebake: {result.get('total', 0)} jobs",
                           correlation_id=_correlation(), data=result)
        return respond(result)

    @bp.route("/display/refresh", methods=["POST"])
    def display_refresh():
        """Re-probe display geometry without restarting — MM-005."""
        detection = runtime.media.refresh_display()
        runtime.events.log("display_refreshed",
                           f"display refresh via {detection.get('source')}",
                           correlation_id=_correlation(),
                           data=detection)
        return respond({"refreshed": bool(detection.get("width")),
                        "detection": detection,
                        "display": runtime.display_status()})

    @bp.route("/display/test", methods=["POST"])
    def display_test():
        """Render a real calibration pattern fullscreen, auto-restoring the
        safe black surface after `seconds`."""
        p = request.get_json(force=True, silent=True) or {}
        result = runtime.media.test_display(p.get("seconds"))
        if not result.get("tested"):
            return fail(C.ERR_CAPTURE_FAILED, result.get("error"), 500)
        runtime.events.log("display_test",
                           f"test pattern shown ({result.get('pattern')})",
                           correlation_id=_correlation(), data=result)
        return respond(result)

    @bp.route("/display/screenshot")
    def display_screenshot():
        if not runtime.config.screenshot_enabled:
            return fail(C.ERR_UNSUPPORTED, "screenshots disabled in config", 400)
        from . import screenshot
        try:
            png, meta = screenshot.capture(runtime.config.display_env)
        except screenshot.ScreenshotUnavailable as e:
            return fail(C.ERR_CAPTURE_FAILED, str(e), 503)
        runtime.events.log("screenshot_captured",
                           f"screenshot via {meta['method']}",
                           correlation_id=_correlation())
        from flask import Response
        resp = Response(png, mimetype="image/png")
        resp.headers["X-Capture-Method"] = meta["method"]
        resp.headers["X-Capture-Timestamp"] = str(meta["timestamp"])
        if meta.get("warning"):
            resp.headers["X-Capture-Warning"] = meta["warning"]
        return resp

    # -- maintenance --------------------------------------------------------------

    @bp.route("/system/maintenance", methods=["POST"])
    def maintenance_on():
        result = runtime.enter_maintenance(_correlation())
        return respond({"maintenance": True, "state": runtime.sm.state,
                        **result})

    @bp.route("/system/resume", methods=["POST"])
    def maintenance_off():
        result = runtime.exit_maintenance(_correlation())
        return respond({"maintenance": False, "state": runtime.sm.state,
                        **result})

    # -- esp32 -----------------------------------------------------------------

    @bp.route("/esp32/status")
    def esp32_status():
        if not runtime.esp32:
            return fail(C.ERR_UNSUPPORTED, "esp32 disabled", 400)
        return respond(runtime.esp32.status())

    @bp.route("/esp32/simulate", methods=["POST"])
    def esp32_simulate():
        if not runtime.esp32:
            return fail(C.ERR_UNSUPPORTED, "esp32 disabled", 400)
        p = request.get_json(force=True, silent=True) or {}
        try:
            entry = runtime.esp32.simulate_event(p.get("event"),
                                                 p.get("params"))
        except ValueError as e:
            return fail(C.ERR_VALIDATION, str(e))
        return respond({"event": entry, "state": runtime.sm.state})

    @bp.route("/esp32/command", methods=["POST"])
    def esp32_command():
        if not runtime.esp32:
            return fail(C.ERR_UNSUPPORTED, "esp32 disabled", 400)
        p = request.get_json(force=True, silent=True) or {}
        try:
            result = runtime.esp32.send(p.get("command"), zone=p.get("zone"),
                                        params=p.get("params"),
                                        corr=_correlation())
        except ValueError as e:
            return fail(C.ERR_VALIDATION, str(e))
        return respond(result)

    # -- system ----------------------------------------------------------------

    @bp.route("/system/restart", methods=["POST"])
    def restart():
        runtime.request_restart()
        return respond({"restarting": True}, 202)

    # -- operational resilience (v0.9) -------------------------------------------

    @bp.route("/system/readiness", methods=["GET"])
    def system_readiness():
        """Ordered component-init report + the ready gate: critical
        components must be ok/degraded; optional failures never block."""
        return respond(runtime.readiness_report())

    @bp.route("/system/lifecycle", methods=["GET"])
    def system_lifecycle():
        """Boot journal: uptime, restart count, last termination
        reason, heartbeat freshness, bounded history."""
        return respond({"lifecycle": runtime.lifecycle.status(),
                        "appliance": runtime.readiness_report()
                                     .get("appliance")})

    @bp.route("/network/status", methods=["GET"])
    def network_status():
        """NetworkManager connectivity: state, IP, wifi signal, outage
        tracking — observational only (NM owns reconnection)."""
        if runtime.network is None:
            return respond({"network": {"available": False,
                                        "connected": None,
                                        "state": "disabled"}})
        return respond({"network": runtime.network.summary()})

    # -- execution Run Reports (v0.10 observability) -----------------------------

    @bp.route("/reports", methods=["GET"])
    def reports_list():
        """Run history — filterable summaries + in-progress records."""
        rec = getattr(runtime, "reports", None)
        if rec is None:
            return respond({"reports": []})
        f = {k: request.args.get(k) for k in
             ("type", "outcome", "experience_id", "device_id",
              "since", "limit") if request.args.get(k)}
        return respond({"reports": rec.list(f)})

    @bp.route("/reports/active", methods=["GET"])
    def reports_active():
        rec = getattr(runtime, "reports", None)
        return respond({"active": rec.active() if rec else [],
                        "status": rec.status() if rec else None})

    @bp.route("/reports/<exec_id>", methods=["GET"])
    def reports_get(exec_id):
        rec = getattr(runtime, "reports", None)
        rep = rec.get(exec_id) if rec else None
        if rep is None:
            return fail("not_found", f"report {exec_id} not found", 404)
        return respond({"report": rep})

    @bp.route("/reports/<exec_id>/events.csv", methods=["GET"])
    def reports_csv(exec_id):
        rec = getattr(runtime, "reports", None)
        rep = rec.get(exec_id) if rec else None
        if rep is None:
            return fail("not_found", f"report {exec_id} not found", 404)
        from shared.execution_report import events_csv
        body = events_csv(rep)
        ex = rep.get("execution") or {}
        return Response(body, mimetype="text/csv", headers={
            "Content-Disposition":
                f"attachment; filename={ex.get('run_id') or exec_id}"
                f"-events.csv"})

    @bp.route("/reports/<exec_id>/report.pdf", methods=["GET"])
    def reports_pdf(exec_id):
        rec = getattr(runtime, "reports", None)
        rep = rec.get(exec_id) if rec else None
        if rep is None:
            return fail("not_found", f"report {exec_id} not found", 404)
        from shared.report_pdf import report_pdf_bytes, pdf_filename
        return Response(report_pdf_bytes(rep), mimetype="application/pdf",
                        headers={"Content-Disposition":
                                 f"attachment; filename="
                                 f"{pdf_filename(rep)}"})

    @bp.route("/reports/<exec_id>/observations", methods=["POST"])
    def reports_annotate(exec_id):
        """Operator observations — attached INSIDE the record so every
        export carries them."""
        rec = getattr(runtime, "reports", None)
        if rec is None:
            return fail("unavailable", "reporting disabled", 503)
        p = request.get_json(force=True, silent=True) or {}
        rep = rec.annotate(exec_id, p)
        if rep is None:
            return fail("not_found", f"report {exec_id} not found", 404)
        return respond({"report_id": exec_id,
                        "observations": rep.get("observations")})

    @bp.route("/reports/<exec_id>", methods=["DELETE"])
    def reports_delete(exec_id):
        rec = getattr(runtime, "reports", None)
        ok = rec.delete(exec_id) if rec else False
        return respond({"deleted": bool(ok)},
                       200 if ok else 404)

    return bp
