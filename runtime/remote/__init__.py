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

An optional "remember this device" login additionally issues a
revocable ``mm_remember`` credential cookie (HttpOnly, Path=/remote).
The server persists only a hash of the credential plus an api_token
fingerprint in ``media_dir/remote_credentials.json`` — rotation
invalidates remembered devices, logout revokes them server-side, and
the raw API token is never persisted or logged.

``/api/v1`` accepts that session cookie as an alternate credential
(see api.py ``auth()``); mutating verbs additionally require the
``X-Remote-CSRF`` header, so ambient-cookie cross-origin requests
cannot drive operational commands. Assets are public but contain no
secrets — every operational call is authenticated.

All console data/commands go through the existing ``/api/v1``
contract — the console is a client of the same REST surface Studio
uses. No business logic is duplicated here.
"""

import hashlib
import hmac
import json
import logging
import os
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

_REMEMBER_COOKIE = "mm_remember"
# cap stored credentials so repeated logins can't grow the file
_REMEMBER_MAX = 8


class _RememberStore:
    """Persistent 'remember this device' credentials — a JSON file in
    media_dir (same persistent volume as health.db; survives runtime
    restarts and Pi reboots). Only a SHA-256 hash of the credential
    secret is stored — the secret itself exists solely in the
    browser's HttpOnly cookie. Each entry also carries a fingerprint
    of the api_token at issue time, so credential rotation silently
    invalidates every remembered session."""

    def __init__(self, path):
        self._path = Path(path)

    def _load(self):
        try:
            return json.loads(self._path.read_text()).get("entries") \
                or {}
        except FileNotFoundError:
            return {}
        except Exception as e:
            log.warning("remember-store unreadable (%s) — ignoring", e)
            return {}

    def _save(self, entries):
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_name(self._path.name + ".tmp")
            tmp.write_text(json.dumps({"v": 1, "entries": entries}))
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass        # best-effort perms (Windows/dev)
            os.replace(tmp, self._path)
        except OSError as e:
            log.warning("remember-store write failed: %s", e)

    def issue(self, token_fp, days):
        now = time.time()
        entries = {k: v for k, v in self._load().items()
                   if v.get("exp", 0) > now}
        while len(entries) >= _REMEMBER_MAX:
            oldest = min(entries,
                         key=lambda k: entries[k].get("iat", 0))
            entries.pop(oldest, None)
        rid = secrets.token_hex(8)
        secret = secrets.token_urlsafe(32)
        entries[rid] = {
            "h": hashlib.sha256(secret.encode()).hexdigest(),
            "fp": token_fp,
            "iat": now,
            "exp": now + days * 86400}
        self._save(entries)
        return rid, secret

    def validate(self, rid, secret, token_fp):
        entries = self._load()
        e = entries.get(rid)
        if not e:
            return False
        if e.get("exp", 0) <= time.time() or e.get("fp") != token_fp:
            # expired OR api_token rotated — the credential is dead
            entries.pop(rid, None)
            self._save(entries)
            return False
        return hmac.compare_digest(
            e.get("h") or "",
            hashlib.sha256(secret.encode()).hexdigest())

    def revoke(self, rid):
        entries = self._load()
        if entries.pop(rid, None) is not None:
            self._save(entries)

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
    _store = _RememberStore(
        Path(runtime.config.media_dir) / "remote_credentials.json")

    def _correlation():
        return request.headers.get("X-Correlation-ID") or \
            new_correlation_id()

    def _remote_enabled():
        rcfg = dict(getattr(runtime.config, "remote", {}) or {})
        return rcfg.get("enabled", True)

    def _remember_days():
        rcfg = dict(getattr(runtime.config, "remote", {}) or {})
        return int(rcfg.get("remember_days", 30))

    def _token_fp():
        return hashlib.sha256(
            ("mm-remember-fp|" + runtime.config.api_token)
            .encode()).hexdigest()

    def _remember_cred():
        c = request.cookies.get(_REMEMBER_COOKIE) or ""
        rid, _, secret = c.partition(".")
        return (rid, secret) if rid and secret else (None, None)

    def _set_remember_cookie(resp, rid, secret, days):
        # HttpOnly + SameSite=Lax; Secure only when the request itself
        # arrived over HTTPS — the LAN deployment is plain HTTP and
        # a Secure cookie would never be stored there.
        resp.set_cookie(
            _REMEMBER_COOKIE, f"{rid}.{secret}",
            max_age=days * 86400, httponly=True, samesite="Lax",
            secure=bool(request.is_secure), path="/remote")

    def _clear_remember_cookie(resp):
        resp.set_cookie(_REMEMBER_COOKIE, "", max_age=0,
                        httponly=True, samesite="Lax", path="/remote")

    def _establish_session():
        session.clear()
        session.permanent = True
        session["remote_auth"] = True
        session["remote_csrf"] = secrets.token_urlsafe(24)
        session["remote_at"] = time.time()

    def _establish_remembered():
        """Re-create the operator session from a valid remembered
        credential — the session cookie still carries auth; the
        remember cookie only re-mints it."""
        rid, secret = _remember_cred()
        if not rid:
            return False
        if not _store.validate(rid, secret, _token_fp()):
            return False
        _establish_session()
        runtime.events.log(
            "remote_login", "operator console resumed "
            "(remembered device)",
            device_id=runtime.config.device_id,
            correlation_id=_correlation())
        return True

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
        _establish_session()
        runtime.events.log("remote_login", "operator console login",
                           device_id=runtime.config.device_id,
                           correlation_id=_correlation())
        resp = jsonify(ok({"authenticated": True,
                           "csrf": session["remote_csrf"],
                           "device_id": runtime.config.device_id},
                          _correlation()))
        if p.get("remember"):
            # opt-in persistent credential — server stores only a
            # hash; the raw API token is never persisted anywhere.
            rid, secret = _store.issue(_token_fp(), _remember_days())
            _set_remember_cookie(resp, rid, secret, _remember_days())
            runtime.events.log(
                "remote_remember",
                "remembered-device credential issued",
                device_id=runtime.config.device_id,
                correlation_id=_correlation())
        else:
            # unchecked login revokes any prior remembered device
            rid, _s = _remember_cred()
            if rid:
                _store.revoke(rid)
                _clear_remember_cookie(resp)
        return resp

    @bp.route("/logout", methods=["POST"])
    def logout():
        was = _authed()
        session.clear()
        resp = jsonify(ok({"authenticated": False}, _correlation()))
        # server-side revocation — deleting the cookie alone would
        # leave the credential usable until expiry
        rid, _s = _remember_cred()
        if rid:
            _store.revoke(rid)
            _clear_remember_cookie(resp)
        if was:
            runtime.events.log("remote_logout", "operator console logout",
                               device_id=runtime.config.device_id,
                               correlation_id=_correlation())
        return resp

    @bp.route("/session", methods=["GET"])
    def session_info():
        """Auth probe + console bootstrap — the ONLY endpoint that hands
        the CSRF token back to the page (same-origin JSON, never in the
        served markup)."""
        rid = None
        if not _authed():
            rid, _s = _remember_cred()
            if not (rid and _establish_remembered()):
                resp = jsonify(ok({"authenticated": False},
                                  _correlation()))
                if rid:
                    # stale/expired/rotated credential — retire cookie
                    _clear_remember_cookie(resp)
                return resp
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
