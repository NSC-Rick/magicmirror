"""Magic Mirror Remote — mobile operator console (Sprint 1A).

Hosted by the Runtime's existing Flask app at ``/remote`` — no extra
server process, no database, no build step. Serves a lightweight
HTML/CSS/JS console for operating an already-deployed mirror from an
iPhone or other browser on the trusted LAN.

Authentication (§4)
-------------------
The operator authenticates ONCE with the device API token at
``POST /remote/login``. The token is compared server-side with
``hmac.compare_digest`` and is NEVER embedded in served HTML/JS. On
success a signed Flask session cookie is issued (the app secret is
derived from ``api_token``, so sessions survive restarts and rotate
with the credential) together with a per-session CSRF token.

``/api/v1`` accepts that session cookie as an alternate credential
(see api.py ``auth()``); mutating verbs additionally require the
``X-Remote-CSRF`` header, so ambient-cookie cross-origin requests
cannot drive operational commands. Assets are public but contain no
secrets — every operational call is authenticated.

All console data/commands go through the existing ``/api/v1``
contract — the console is a client of the same REST surface Studio
uses. No business logic is duplicated here.
"""

import hmac
import logging
import secrets
import time
from pathlib import Path

from flask import (Blueprint, jsonify, request, send_from_directory,
                   session)

from shared import constants as C
from shared.schemas import ok, err, new_correlation_id

log = logging.getLogger("runtime.remote")

_STATIC = Path(__file__).resolve().parent / "static"

# login brute-force guard — LAN-only credential, still throttled
_FAIL_LIMIT = 5
_FAIL_WINDOW_S = 300.0
_LOCKOUT_S = 60.0

_SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    # console assets are self-hosted only — no CDN/fonts/scripts
    "Content-Security-Policy":
        "default-src 'self'; img-src 'self' data:; "
        "style-src 'self'; script-src 'self'; connect-src 'self'; "
        "font-src 'self'; form-action 'self'; frame-ancestors 'none'; "
        "base-uri 'self'",
}


def create_remote(runtime):
    """runtime: a RuntimeContext (see runtime/main.py)."""
    bp = Blueprint("remote", __name__, url_prefix="/remote")
    _failures = {}  # ip -> [first_fail_ts, count, locked_until]

    def _correlation():
        return request.headers.get("X-Correlation-ID") or \
            new_correlation_id()

    def _remote_enabled():
        rcfg = dict(getattr(runtime.config, "remote", {}) or {})
        return rcfg.get("enabled", True)

    def _throttled(ip):
        f = _failures.get(ip)
        return bool(f and f[2] and time.time() < f[2])

    def _record_fail(ip):
        now = time.time()
        f = _failures.get(ip) or [now, 0, None]
        if now - f[0] > _FAIL_WINDOW_S:
            f = [now, 0, None]
        f[1] += 1
        if f[1] >= _FAIL_LIMIT:
            f[2] = now + _LOCKOUT_S
            log.warning("remote login lockout for %s (%d fails)", ip, f[1])
        _failures[ip] = f

    def _authed():
        return bool(session.get("remote_auth"))

    @bp.after_request
    def _secure(resp):
        for k, v in _SECURITY_HEADERS.items():
            resp.headers.setdefault(k, v)
        return resp

    @bp.before_request
    def _enabled_gate():
        if not _remote_enabled():
            return jsonify(err("remote_disabled",
                               "remote console disabled in config",
                               _correlation())), 404
        return None

    # -- pages & assets -----------------------------------------------------

    @bp.route("/")
    @bp.route("")
    def index():
        return send_from_directory(_STATIC, "index.html")

    @bp.route("/static/<path:fname>")
    def assets(fname):
        resp = send_from_directory(_STATIC, fname)
        # assets are static + public; keep them fresh, never cached
        # across runtime upgrades (no tokens inside — safe to serve)
        resp.headers["Cache-Control"] = "no-cache"
        return resp

    # -- session ------------------------------------------------------------

    @bp.route("/login", methods=["POST"])
    def login():
        """Operator login — the device API token acts as the console
        passphrase. Rate-limited; session + CSRF tokens issued on
        success. The token itself is never echoed back."""
        ip = request.remote_addr or "?"
        if _throttled(ip):
            return jsonify(err("locked_out",
                               "too many attempts — try again shortly",
                               _correlation())), 429
        p = request.get_json(force=True, silent=True) or {}
        token = p.get("token") or ""
        if not (token and hmac.compare_digest(
                token, runtime.config.api_token)):
            _record_fail(ip)
            return jsonify(err(C.ERR_UNAUTHORIZED,
                               "invalid operator credential",
                               _correlation())), 401
        _failures.pop(ip, None)
        session.clear()
        session.permanent = True
        session["remote_auth"] = True
        session["remote_csrf"] = secrets.token_urlsafe(24)
        session["remote_at"] = time.time()
        runtime.events.log("remote_login", "operator console login",
                           device_id=runtime.config.device_id,
                           correlation_id=_correlation())
        return jsonify(ok({"authenticated": True,
                           "csrf": session["remote_csrf"],
                           "device_id": runtime.config.device_id},
                          _correlation()))

    @bp.route("/logout", methods=["POST"])
    def logout():
        was = _authed()
        session.clear()
        if was:
            runtime.events.log("remote_logout", "operator console logout",
                               device_id=runtime.config.device_id,
                               correlation_id=_correlation())
        return jsonify(ok({"authenticated": False}, _correlation()))

    @bp.route("/session", methods=["GET"])
    def session_info():
        """Auth probe + console bootstrap — the ONLY endpoint that hands
        the CSRF token back to the page (same-origin JSON, never in the
        served markup)."""
        if not _authed():
            return jsonify(ok({"authenticated": False}, _correlation()))
        return jsonify(ok({
            "authenticated": True,
            "csrf": session["remote_csrf"],
            "device_id": runtime.config.device_id,
            "device_name": getattr(runtime.config, "device_name", None),
        }, _correlation()))

    return bp


def remote_session_ok():
    """Cookie-credential check used by api_v1.auth() — True when the
    caller carries a valid operator session. Mutating verbs require the
    per-session CSRF header AND a same-origin signal where the browser
    provides one (Origin / Sec-Fetch-Site), so a foreign page cannot
    ride the ambient session cookie."""
    if not session.get("remote_auth"):
        return False
    if request.method not in ("POST", "PUT", "DELETE"):
        return True
    if not hmac.compare_digest(
            request.headers.get("X-Remote-CSRF") or "",
            session.get("remote_csrf") or ""):
        return False
    origin = (request.headers.get("Origin") or "").rstrip("/")
    if origin and origin != request.host_url.rstrip("/"):
        return False
    sfs = request.headers.get("Sec-Fetch-Site")
    if sfs and sfs not in ("same-origin", "same-site", "none"):
        return False
    return True
