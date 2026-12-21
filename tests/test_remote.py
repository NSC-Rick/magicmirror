"""Magic Mirror Remote (Sprint 1A) — mobile operator console.

Covers the sprint §10 matrix: console routes, session+CSRF auth,
unauthorized commands, API contracts used by the console, launch /
overlap / abort / dormant, audio effective readback, interaction
config + calibration lifecycle, uptime semantics, summoning reset and
unavailable-state honesty.
"""

import re
import time
from pathlib import Path

import pytest

AUTH = {"Authorization": "Bearer test-token"}
API = "/api/v1"


def _login(client, token="test-token"):
    return client.post("/remote/login", json={"token": token})


def _login_csrf(client):
    r = _login(client)
    assert r.status_code == 200
    assert r.get_json()["ok"] is True
    return r.get_json()["data"]["csrf"]


def _session_headers(client):
    """Login and return headers that pass remote_session_ok for
    mutating verbs (per-session CSRF)."""
    csrf = _login_csrf(client)
    return {"X-Remote-CSRF": csrf}


def _directed_def():
    """Minimal definition whose only cue waits on an event that never
    arrives — the experience stays active until aborted."""
    return {
        "experience": {"id": "exp1", "name": "Test Experience",
                       "version": 1, "entry_scene": "s1",
                       "activation": {"auto": False},
                       "capabilities_required": []},
        "scenes": [{"id": "s1", "stage": "engagement",
                    "completion": "all_cues_done",
                    "cues": [{"id": "c1",
                              "type": "control.wait_event",
                              "params": {"event": "never_fires"}}],
                    "transitions": []}],
    }


def _deploy(client, headers=AUTH):
    r = client.post(f"{API}/experiences/definition",
                    json={"definition": _directed_def()},
                    headers=headers)
    assert r.status_code == 200, r.get_json()
    return r


# -- console routes -----------------------------------------------------------


def test_remote_index_and_assets(runtime_client):
    for path in ("/remote", "/remote/", "/remote/static/index.html"):
        r = runtime_client.get(path)
        assert r.status_code == 200, path
        assert b"Magic Mirror" in r.data
    for asset in ("console.js", "console.css"):
        r = runtime_client.get(f"/remote/static/{asset}")
        assert r.status_code == 200, asset
    assert runtime_client.get(
        "/remote/static/nope.txt").status_code == 404


def test_remote_security_headers(runtime_client):
    r = runtime_client.get("/remote/")
    assert r.headers.get("X-Frame-Options") == "DENY"
    assert r.headers.get("X-Content-Type-Options") == "nosniff"
    csp = r.headers.get("Content-Security-Policy", "")
    assert "default-src 'self'" in csp
    assert "connect-src 'self'" in csp


def test_token_never_in_served_assets(runtime_client):
    """§4 — the API token must not appear in anything we serve."""
    for path in ("/remote/", "/remote/static/console.js",
                 "/remote/static/console.css",
                 "/remote/static/index.html"):
        r = runtime_client.get(path)
        assert b"test-token" not in r.data, path


def test_remote_session_probe_unauthenticated(runtime_client):
    r = runtime_client.get("/remote/session")
    assert r.status_code == 200
    assert r.get_json()["data"]["authenticated"] is False


# -- auth: login / session / CSRF ---------------------------------------------


def test_login_bad_token_rejected(runtime_client):
    r = _login(runtime_client, token="wrong")
    assert r.status_code == 401
    assert r.get_json()["ok"] is False


def test_login_ok_issues_session_and_csrf(runtime_client):
    csrf = _login_csrf(runtime_client)
    assert csrf and len(csrf) >= 20
    r = runtime_client.get("/remote/session")
    d = r.get_json()["data"]
    assert d["authenticated"] is True
    assert d["csrf"] == csrf
    assert d["device_id"] == "test-mirror"


def test_logout_clears_session(runtime_client):
    csrf = _login_csrf(runtime_client)
    r = runtime_client.post("/remote/logout",
                            headers={"X-Remote-CSRF": csrf})
    assert r.status_code == 200
    r = runtime_client.get("/remote/session")
    assert r.get_json()["data"]["authenticated"] is False
    # session no longer authorizes the API
    r = runtime_client.get(f"{API}/status")
    assert r.status_code == 401


def test_api_requires_auth(runtime_client):
    for method, path in (
            ("get", "/status"), ("get", "/diagnostics"),
            ("post", "/playback/stop"),
            ("post", "/interaction/calibrate"),
            ("post", "/speech/groups/reset"),
            ("post", "/experiences/start")):
        r = getattr(runtime_client, method)(f"{API}{path}", json={})
        assert r.status_code == 401, (method, path)


def test_session_read_requests_authorized(runtime_client):
    _login_csrf(runtime_client)
    for path in ("/status", "/diagnostics", "/health",
                 "/interaction/status", "/interaction/config"):
        r = runtime_client.get(f"{API}{path}")
        assert r.status_code == 200, path


def test_session_mutating_requires_csrf(runtime_client):
    """Ambient session cookie alone must not drive commands."""
    _login_csrf(runtime_client)
    r = runtime_client.post(f"{API}/playback/stop", json={})
    assert r.status_code == 401
    r = runtime_client.post(f"{API}/playback/stop", json={},
                            headers={"X-Remote-CSRF": "bogus"})
    assert r.status_code == 401


def test_session_mutating_with_csrf_authorized(runtime_client):
    h = _session_headers(runtime_client)
    r = runtime_client.post(f"{API}/playback/stop", json={},
                            headers=h)
    assert r.status_code == 200
    assert r.get_json()["data"]["stopped"] is True


def test_session_csrf_cross_origin_rejected(runtime_client):
    """A forged cross-site request carrying the cookie + a valid CSRF
    header but a foreign Origin must still fail."""
    h = _session_headers(runtime_client)
    r = runtime_client.post(
        f"{API}/playback/stop", json={},
        headers={**h, "Origin": "http://evil.example"})
    assert r.status_code == 401


def test_bearer_token_still_works(runtime_client):
    """Existing token auth is unchanged — Studio does not break."""
    r = runtime_client.get(f"{API}/status", headers=AUTH)
    assert r.status_code == 200
    r = runtime_client.post(f"{API}/playback/stop", json={},
                            headers=AUTH)
    assert r.status_code == 200


# -- experiences list + launch -------------------------------------------------


def test_experiences_list_empty(runtime_client):
    r = runtime_client.get(f"{API}/experiences", headers=AUTH)
    assert r.status_code == 200
    assert r.get_json()["data"]["experiences"] == []


def test_experiences_list_after_deploy(runtime_client):
    _deploy(runtime_client)
    r = runtime_client.get(f"{API}/experiences", headers=AUTH)
    exps = r.get_json()["data"]["experiences"]
    assert len(exps) == 1
    e = exps[0]
    assert e["id"] == "exp1"
    assert e["name"] == "Test Experience"
    assert e["director_armed"] is True


def test_launch_and_overlap_rejected(runtime_client):
    _deploy(runtime_client)
    r = runtime_client.post(f"{API}/experiences/start",
                            json={"experience_id": "exp1",
                                  "source": "remote"},
                            headers=AUTH)
    assert r.status_code == 202, r.get_json()
    assert r.get_json()["data"]["exp_id"] == "exp1"
    # overlapping launch must be refused, not queued
    r = runtime_client.post(f"{API}/experiences/start",
                            json={"experience_id": "exp1"},
                            headers=AUTH)
    assert r.status_code == 409
    assert r.get_json()["error"]["code"] == "busy"
    # cleanup
    runtime_client.post(f"{API}/experiences/abort", json={},
                        headers=AUTH)


def test_launch_via_session_and_provenance(runtime_client):
    """Remote launch carries trigger.source=remote into the event
    record so reports can distinguish console launches."""
    h = _session_headers(runtime_client)
    _deploy(runtime_client, headers=h)
    r = runtime_client.post(f"{API}/experiences/start",
                            json={"experience_id": "exp1",
                                  "source": "remote"},
                            headers=h)
    assert r.status_code == 202
    # provenance recorded on the started event
    r = runtime_client.get(f"{API}/events?limit=50", headers=h)
    evts = r.get_json()["data"]["events"]
    started = [e for e in evts
               if e["event_type"] == "experience_started"]
    assert started, "experience_started event missing"
    trig = (started[-1].get("data") or {}).get("trigger") or {}
    assert trig.get("source") == "remote"
    runtime_client.post(f"{API}/experiences/abort", json={}, headers=h)


def test_abort_and_dormant(runtime_client):
    _deploy(runtime_client)
    runtime_client.post(f"{API}/experiences/start",
                        json={"experience_id": "exp1"}, headers=AUTH)
    r = runtime_client.get(f"{API}/experiences/director",
                           headers=AUTH)
    assert r.get_json()["data"]["director"]["state"] == "running"
    r = runtime_client.post(f"{API}/experiences/abort", json={},
                            headers=AUTH)
    assert r.status_code == 200
    r = runtime_client.get(f"{API}/experiences/director",
                           headers=AUTH)
    assert r.get_json()["data"]["director"]["state"] == "idle"
    # dormant is reachable during/after operation
    r = runtime_client.post(f"{API}/playback/black", json={},
                            headers=AUTH)
    assert r.status_code == 200
    assert r.get_json()["data"]["state"] == "DORMANT"


def test_launch_unknown_experience(runtime_client):
    r = runtime_client.post(f"{API}/experiences/start",
                            json={"experience_id": "ghost"},
                            headers=AUTH)
    assert r.status_code in (400, 404)


# -- audio readback ------------------------------------------------------------


def test_volume_apply_and_effective_readback(runtime_client):
    r = runtime_client.post(f"{API}/playback/volume",
                            json={"volume": 42}, headers=AUTH)
    assert r.status_code == 200
    st = runtime_client.get(f"{API}/status", headers=AUTH).get_json()[
        "data"]
    assert st["volume"] == 42                    # media bus level
    assert "volume_effective" in st              # player-level readback
    au = runtime_client.get(f"{API}/audio/status",
                            headers=AUTH).get_json()["data"]
    assert "master" in au["audio"]            # master bus readback
    assert "player_pct" in (au["audio"].get("media_link") or {})


def test_volume_out_of_range_rejected(runtime_client):
    r = runtime_client.post(f"{API}/playback/volume",
                            json={"volume": 140}, headers=AUTH)
    assert r.status_code == 400


# -- interaction config + calibration ------------------------------------------


def test_interaction_config_apply_and_readback(runtime_client):
    r = runtime_client.post(f"{API}/interaction/config",
                            json={"sensitivity": 45,
                                  "min_speech_ms": 400,
                                  "end_silence_ms": 1200,
                                  "response_timeout_s": 12},
                            headers=AUTH)
    assert r.status_code == 200, r.get_json()
    d = r.get_json()["data"]
    assert d.get("applied"), "applied settings missing from response"
    cfg = runtime_client.get(f"{API}/interaction/config",
                             headers=AUTH).get_json()["data"]["config"]
    assert cfg["sensitivity"] == 45
    assert cfg["min_speech_ms"] == 400
    assert cfg["end_silence_ms"] == 1200
    assert cfg["response_timeout_s"] == 12


def test_interaction_config_invalid_rejected(runtime_client):
    r = runtime_client.post(f"{API}/interaction/config",
                            json={"sensitivity": 999}, headers=AUTH)
    assert r.status_code == 400


def test_interaction_status_shape(runtime_client):
    r = runtime_client.get(f"{API}/interaction/status", headers=AUTH)
    assert r.status_code == 200
    st = r.get_json()["data"]["interaction"]
    for key in ("calibrating", "state"):
        assert key in st, key


def test_calibration_lifecycle_and_cancel(runtime_client):
    # reject while a session could be active is engine-guarded; start
    # a long window so cancel deterministically lands mid-calibration
    r = runtime_client.post(f"{API}/interaction/calibrate",
                            json={"seconds": 30, "timeout_s": 60},
                            headers=AUTH)
    assert r.status_code == 202, r.get_json()
    assert r.get_json()["data"]["calibrating"] is True
    # overlap refused
    r = runtime_client.post(f"{API}/interaction/calibrate",
                            json={"seconds": 30}, headers=AUTH)
    assert r.status_code == 409
    # status reflects calibrating state
    st = runtime_client.get(f"{API}/interaction/status",
                            headers=AUTH).get_json()["data"]
    assert st["interaction"]["calibrating"] is True
    # cancel accepted; ambient floor preserved
    r = runtime_client.post(f"{API}/interaction/calibrate/cancel",
                            json={}, headers=AUTH)
    assert r.status_code == 200
    assert r.get_json()["data"]["cancelled"] is True
    st = runtime_client.get(f"{API}/interaction/status",
                            headers=AUTH).get_json()["data"]
    assert st["interaction"]["calibrating"] is False


# -- uptime semantics ------------------------------------------------------------


def test_status_uptime_is_runtime_process(runtime_client):
    r = runtime_client.get(f"{API}/status", headers=AUTH)
    d = r.get_json()["data"]
    assert d["uptime_sec"] >= 0
    assert abs(d["started_at"] - time.time()) < 600
    # /health agrees on the same process clock
    h = runtime_client.get(f"{API}/health", headers=AUTH).get_json()[
        "data"]
    assert h["uptime_sec"] >= d["uptime_sec"] - 1


# -- summoning sequence ---------------------------------------------------------


def test_speech_groups_status_and_reset(runtime_client):
    r = runtime_client.get(f"{API}/speech/groups", headers=AUTH)
    assert r.status_code == 200
    assert "groups" in r.get_json()["data"]
    r = runtime_client.post(f"{API}/speech/groups/reset", json={},
                            headers=AUTH)
    assert r.status_code == 200
    assert r.get_json()["data"]["reset"] is True


def test_speech_groups_reset_via_session(runtime_client):
    h = _session_headers(runtime_client)
    r = runtime_client.post(f"{API}/speech/groups/reset",
                            json={}, headers=h)
    assert r.status_code == 200


# -- honest disconnected / unavailable states ------------------------------------


def test_status_reports_optional_components(runtime_client):
    """/status must not 500 when optional engines are absent; the
    console renders 'unavailable' from None fields."""
    r = runtime_client.get(f"{API}/status", headers=AUTH)
    assert r.status_code == 200
    d = r.get_json()["data"]
    assert "speech" in d            # None or health dict — never 500
    assert "interaction" in d       # health dict or honest fields
    ih = d["interaction"]
    for key in ("simulated", "capturing", "connected"):
        assert key in ih, key


def test_reports_listing_contract(runtime_client):
    r = runtime_client.get(f"{API}/reports", headers=AUTH)
    assert r.status_code == 200
    assert "reports" in r.get_json()["data"]


# -- console.js <-> runtime contract integration --------------------------------
#
# Sprint 1A commissioning defect: a missing renderSpeech() killed every
# panel rendered after it — the suite passed because nothing exercised
# the frontend against real routes. These tests bind console.js calls
# to the live Flask url_map and response envelopes.

_STATIC = Path(__file__).resolve().parent.parent / \
    "runtime" / "remote" / "static"


def _console_calls():
    """Every literal api()/cmd() path in console.js + its method
    (cmd is always POST; api defaults to GET)."""
    src = (_STATIC / "console.js").read_text(encoding="utf-8")
    calls = [(m.group(1), "GET")
             for m in re.finditer(r'\bapi\("([^"]+)"', src)]
    calls += [(m.group(1), "POST")
              for m in re.finditer(r'\bcmd\("([^"]+)"', src)]
    return calls


def test_console_referenced_routes_exist(runtime_client):
    """Every path console.js fetches must resolve on the real app —
    a frontend/backend route drift fails here, not on the iPhone."""
    adapter = runtime_client.application.url_map.bind("")
    rules = runtime_client.application.url_map
    for path, method in _console_calls():
        path = path.split("?")[0]
        full = API + path
        try:
            adapter.match(full, method=method)
        except Exception:
            # dynamic segments (e.g. "/reports/" + id) — accept when a
            # registered rule extends the literal prefix
            assert any(r.rule.startswith(full.rstrip("/") + "/")
                       or r.rule == full for r in
                       rules.iter_rules()), (method, full)


def test_console_renderers_all_defined():
    """renderX(...) call sites must have a function definition — the
    missing renderSpeech() defect class."""
    src = (_STATIC / "console.js").read_text(encoding="utf-8")
    called = set(re.findall(r'\b(render[A-Z]\w+)\(', src))
    defined = set(re.findall(r'function\s+(render[A-Z]\w+)\s*\(', src))
    assert called - defined == set(), \
        f"called but undefined: {sorted(called - defined)}"


def test_console_dom_ids_exist():
    """Every $("id") console.js touches must exist in index.html."""
    src = (_STATIC / "console.js").read_text(encoding="utf-8")
    html = (_STATIC / "index.html").read_text(encoding="utf-8")
    used = set(re.findall(r'\$\("([A-Za-z0-9_]+)"\)', src))
    have = set(re.findall(r'id="([^"]+)"', html))
    assert used - have == set(), \
        f"missing element ids: {sorted(used - have)}"


def test_console_poll_endpoints_all_ok(runtime_client):
    """The exact GET set the console polls must return ok envelopes
    against a real runtime — no mocks."""
    for path in ("/status", "/experiences/director",
                 "/system/lifecycle", "/diagnostics",
                 "/interaction/status", "/speech/status",
                 "/audio/status", "/experiences",
                 "/speech/groups", "/speech/rules",
                 "/speech/sequences",
                 "/reports?limit=8", "/network/status", "/characters"):
        r = runtime_client.get(f"{API}{path}", headers=AUTH)
        assert r.status_code == 200, path
        assert r.get_json().get("ok") is True, path


# -- sequence-kind launch path (parallel to the director path) --------------------


def test_sequence_experience_listed_and_launched(runtime_client):
    """Studio deploys classic sequence exps via /experiences/deploy and
    runs them via /experiences/execute — the launcher must reach both."""
    runtime_client.post(f"{API}/experiences/deploy",
                        json={"experience": {
                            "id": "seq1", "name": "Seq Test",
                            "steps": []}},
                        headers=AUTH)
    r = runtime_client.get(f"{API}/experiences", headers=AUTH)
    exps = {e["id"]: e for e in r.get_json()["data"]["experiences"]}
    assert exps["seq1"]["kind"] == "sequence"
    r = runtime_client.post(f"{API}/experiences/execute",
                            json={"experience_id": "seq1"},
                            headers=AUTH)
    assert r.status_code == 202
    assert r.get_json()["data"]["executing"] == "seq1"
    r = runtime_client.post(f"{API}/experiences/stop", json={},
                            headers=AUTH)
    assert r.status_code == 200


# -- remember-this-device persistent credential -------------------------------


def _mk_remote_client(tmp_path, token="test-token", subdir="m"):
    """A FRESH runtime app sharing media_dir with siblings — restart
    persistence is exercised by building a second instance over the
    same credential store."""
    from runtime.config import Config as RuntimeConfig
    from runtime.main import create_app as create_runtime_app
    cfg = RuntimeConfig({
        "device_id": "test-mirror",
        "api_token": token,
        "media_dir": str(tmp_path / "media"),
        "log_file": str(tmp_path / "logs" / f"rt-{subdir}.log"),
        "player": "null",
        "state_timeouts": {},
    })
    return create_runtime_app(cfg).test_client()


def _remember_value(resp):
    for sc in resp.headers.getlist("Set-Cookie"):
        m = re.search(r"mm_remember=([^;]*)", sc)
        if m:
            return m.group(1), sc
    return None, ""


def _give_remember(client, val):
    """Hand the client jar the credential cookie — scoped Path=/remote
    exactly as the browser received it."""
    client.set_cookie("mm_remember", val, domain="localhost",
                      path="/remote")


def _drop_session(client):
    """Simulate the session cookie expiring / Safari restart — the
    remember probe must stand alone without a live session."""
    client.delete_cookie("session", domain="localhost")


def _store_path(tmp_path):
    return tmp_path / "media" / "remote_credentials.json"


def test_remember_login_issues_cookie_and_store(tmp_path):
    c = _mk_remote_client(tmp_path)
    r = c.post("/remote/login",
               json={"token": "test-token", "remember": True})
    assert r.status_code == 200
    val, sc = _remember_value(r)
    assert val and "." in val
    assert "HttpOnly" in sc and "SameSite=Lax" in sc
    assert "Path=/remote" in sc and "Max-Age=" in sc
    # plain-HTTP deployment — no Secure flag (documented limitation)
    assert "Secure" not in sc
    # store file holds only hashes — neither the cookie secret nor the
    # API token may be persisted in plaintext
    blob = _store_path(tmp_path).read_text()
    assert "test-token" not in blob
    assert val.split(".")[1] not in blob


def test_login_without_remember_no_cookie(tmp_path):
    c = _mk_remote_client(tmp_path)
    r = c.post("/remote/login", json={"token": "test-token"})
    assert r.status_code == 200
    val, _ = _remember_value(r)
    assert val is None
    assert not _store_path(tmp_path).exists()


def test_remembered_session_resumes_after_restart(tmp_path):
    """Reboot survival: a SECOND app instance over the same media_dir
    must accept the credential and mint a fresh session+CSRF."""
    c1 = _mk_remote_client(tmp_path, subdir="a")
    r = c1.post("/remote/login",
                json={"token": "test-token", "remember": True})
    val, _ = _remember_value(r)
    c2 = _mk_remote_client(tmp_path, subdir="b")   # simulated reboot
    _give_remember(c2, val)
    r = c2.get("/remote/session")
    d = r.get_json()["data"]
    assert d["authenticated"] is True
    assert d["csrf"] and len(d["csrf"]) >= 20
    # the re-minted session now authorizes the API on its own
    r = c2.get(f"{API}/status")
    assert r.status_code == 200


def test_remembered_session_csrf_still_required(tmp_path):
    """A remembered session must not relax mutating-verb protection."""
    c = _mk_remote_client(tmp_path)
    r = c.post("/remote/login",
               json={"token": "test-token", "remember": True})
    csrf = r.get_json()["data"]["csrf"]
    r = c.post(f"{API}/playback/stop", json={})
    assert r.status_code == 401
    r = c.post(f"{API}/playback/stop", json={},
               headers={"X-Remote-CSRF": csrf})
    assert r.status_code == 200


def test_remember_expired_denied(tmp_path):
    c = _mk_remote_client(tmp_path)
    import hashlib as hl
    from runtime.remote import _RememberStore
    store = _RememberStore(_store_path(tmp_path))
    fp = hl.sha256(
        b"mm-remember-fp|test-token").hexdigest()
    rid, secret = store.issue(fp, days=-1)   # expired at issue
    _give_remember(c, f"{rid}.{secret}")
    r = c.get("/remote/session")
    assert r.get_json()["data"]["authenticated"] is False
    # stale credential cookie is retired on the response
    _, sc = _remember_value(r)
    assert "Max-Age=0" in sc


def test_remember_forged_secret_denied(tmp_path):
    c = _mk_remote_client(tmp_path)
    r = c.post("/remote/login",
               json={"token": "test-token", "remember": True})
    val, _ = _remember_value(r)
    rid = val.split(".")[0]
    _drop_session(c)
    _give_remember(c, f"{rid}.forged")
    r = c.get("/remote/session")
    assert r.get_json()["data"]["authenticated"] is False


def test_logout_revokes_remembered_credential(tmp_path):
    c = _mk_remote_client(tmp_path)
    r = c.post("/remote/login",
               json={"token": "test-token", "remember": True})
    val, _ = _remember_value(r)
    _give_remember(c, val)
    r = c.post("/remote/logout")
    assert r.status_code == 200
    # server-side entry deleted — the same cookie no longer resumes
    _drop_session(c)
    _give_remember(c, val)
    r = c.get("/remote/session")
    assert r.get_json()["data"]["authenticated"] is False


def test_unchecked_login_revokes_prior_remember(tmp_path):
    c = _mk_remote_client(tmp_path)
    r = c.post("/remote/login",
               json={"token": "test-token", "remember": True})
    val, _ = _remember_value(r)
    _give_remember(c, val)
    c.post("/remote/login", json={"token": "test-token"})
    _drop_session(c)
    _give_remember(c, val)
    r = c.get("/remote/session")
    assert r.get_json()["data"]["authenticated"] is False


def test_token_rotation_invalidates_remember(tmp_path):
    c1 = _mk_remote_client(tmp_path, token="old-token", subdir="a")
    r = c1.post("/remote/login",
                json={"token": "old-token", "remember": True})
    val, _ = _remember_value(r)
    c2 = _mk_remote_client(tmp_path, token="new-token", subdir="b")
    _give_remember(c2, val)
    r = c2.get("/remote/session")
    assert r.get_json()["data"]["authenticated"] is False


def test_session_cookie_survives_restart_when_token_stable(tmp_path):
    """Baseline guarantee: with a configured api_token the signing key
    is stable, so even non-remembered sessions survive restarts."""
    c1 = _mk_remote_client(tmp_path, subdir="a")
    r = c1.post("/remote/login", json={"token": "test-token"})
    sess = None
    for sc in r.headers.getlist("Set-Cookie"):
        m = re.search(r"session=([^;]*)", sc)
        if m:
            sess = m.group(1)
    assert sess
    c2 = _mk_remote_client(tmp_path, subdir="b")
    c2.set_cookie("session", sess, domain="localhost")
    r = c2.get("/remote/session")
    assert r.get_json()["data"]["authenticated"] is True
