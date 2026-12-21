"""Remote graceful shutdown — auth/CSRF, idempotence, launch inhibition,
ordered teardown, owned-process cleanup, report flush, OS power-off
mocking (tests must NEVER power off the host)."""

import json
import re
import subprocess
import sys
import threading
import time

import pytest

AUTH = {"Authorization": "Bearer test-token"}
API = "/api/v1"

# a no-op child on any platform (Windows CI included) — the power-off
# command is ALWAYS injected; nothing here calls the real shutdown.
PY_OK = [sys.executable, "-c", "pass"]
PY_FAIL = [sys.executable, "-c", "import sys; sys.exit(3)"]


@pytest.fixture()
def rt_app(tmp_path):
    from runtime.config import Config as RuntimeConfig
    from runtime.main import create_app as create_runtime_app
    cfg = RuntimeConfig({
        "device_id": "test-mirror",
        "api_token": "test-token",
        "media_dir": str(tmp_path / "rt_media"),
        "log_file": str(tmp_path / "logs" / "rt.log"),
        "player": "null",
        "state_timeouts": {},
    })
    app = create_runtime_app(cfg)
    return app, app.test_client()


def _fast_shutdown(app, cmd=None):
    """Install a test-speed coordinator — no ack grace, real steps."""
    from runtime.system_shutdown import SystemShutdown
    app.ctx.system_shutdown = SystemShutdown(
        app.ctx, poweroff_cmd=cmd or PY_OK, ack_grace_s=0.0,
        teardown_budget_s=8.0, poweroff_timeout_s=5.0)
    return app.ctx.system_shutdown


def _wait_stage(ss, want, timeout=20):
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        if ss.snapshot()["stage"] in want:
            return True
        time.sleep(0.05)
    return False


def _event_kinds(app):
    return [e["event_type"] for e in app.ctx.events.list(100)]


def _login_csrf(client):
    r = client.post("/remote/login", json={"token": "test-token"})
    assert r.status_code == 200
    return r.get_json()["data"]["csrf"]


# -- auth + CSRF enforcement ---------------------------------------------------

def test_shutdown_requires_auth(rt_app):
    app, client = rt_app
    assert client.post(f"{API}/system/shutdown", json={}).status_code == 401
    # ambient session cookie without CSRF must not drive it either
    _login_csrf(client)
    assert client.post(f"{API}/system/shutdown", json={}).status_code == 401
    assert client.post(f"{API}/system/shutdown", json={},
                       headers={"X-Remote-CSRF": "bogus"}).status_code == 401


def test_shutdown_via_bearer_token(rt_app):
    app, client = rt_app
    _fast_shutdown(app)
    r = client.post(f"{API}/system/shutdown", json={}, headers=AUTH)
    assert r.status_code == 202
    d = r.get_json()["data"]
    assert d["shutdown"] == "accepted"
    assert d["requested"]["source"] == "api"


def test_shutdown_via_remote_session_with_csrf(rt_app):
    app, client = rt_app
    ss = _fast_shutdown(app)
    csrf = _login_csrf(client)
    r = client.post(f"{API}/system/shutdown", json={},
                    headers={"X-Remote-CSRF": csrf})
    assert r.status_code == 202
    assert r.get_json()["data"]["requested"]["source"] == "remote_console"
    assert _wait_stage(ss, ("done", "failed"))


def test_shutdown_status_endpoint(rt_app):
    app, client = rt_app
    ss = _fast_shutdown(app)
    client.post(f"{API}/system/shutdown", json={}, headers=AUTH)
    r = client.get(f"{API}/system/shutdown/status", headers=AUTH)
    d = r.get_json()["data"]["shutdown"]
    assert d["pending"] is True and d["requested"]["reason"]
    # /status embeds the same snapshot for the console
    r = client.get(f"{API}/status", headers=AUTH)
    assert r.get_json()["data"]["shutdown"]["pending"] is True


# -- idempotence ---------------------------------------------------------------

def test_duplicate_shutdown_is_idempotent(rt_app):
    app, client = rt_app
    ss = _fast_shutdown(app, cmd=PY_FAIL)   # keep worker busy on failure
    r1 = client.post(f"{API}/system/shutdown",
                     json={"reason": "first"}, headers=AUTH)
    assert r1.status_code == 202
    r2 = client.post(f"{API}/system/shutdown",
                     json={"reason": "second"}, headers=AUTH)
    assert r2.status_code == 200                      # not an error
    d = r2.get_json()["data"]
    assert d["duplicate"] is True and d["accepted"] is False
    assert d["requested"]["reason"] == "first"        # original wins
    assert _wait_stage(ss, ("done", "failed"))
    # only ONE request was ever accepted
    req = [e for e in app.ctx.events.list(100)
           if e["event_type"] == "shutdown_requested"]
    assert len(req) == 1


# -- launch inhibition ---------------------------------------------------------

def test_new_launches_rejected_during_shutdown(rt_app):
    app, client = rt_app
    _fast_shutdown(app)
    client.post(f"{API}/system/shutdown", json={}, headers=AUTH)
    assert client.post(f"{API}/playback/play", json={"asset_id": "x"},
                       headers=AUTH).status_code == 409
    r = client.post(f"{API}/experiences/start",
                    json={"experience_id": "x"}, headers=AUTH)
    assert r.status_code == 409
    assert r.get_json()["error"]["code"] == "shutdown_pending"
    r = client.post(f"{API}/experiences/execute",
                    json={"experience": {"id": "e", "steps": []}},
                    headers=AUTH)
    assert r.status_code == 409


def test_director_and_voice_activation_inhibited(rt_app):
    """Engine-level gate — voice activation funnels through
    director.start, so blocking it blocks summoning too."""
    app, client = rt_app
    _fast_shutdown(app)
    client.post(f"{API}/system/shutdown", json={}, headers=AUTH)
    from runtime.experience_director import DirectorError
    with pytest.raises(DirectorError) as ei:
        app.ctx.director.start("anything")
    assert ei.value.code == "shutdown_pending"
    res = app.ctx._speech_activation("anything", {"rule_id": "r1"})
    assert res["outcome"] == "rejected"
    assert res["reason"] == "shutdown_pending"
    with pytest.raises(RuntimeError, match="shutdown"):
        app.ctx.sequences.execute({"id": "x", "steps": []})


# -- lifecycle -----------------------------------------------------------------

def test_shutdown_while_dormant_orders_events(rt_app):
    app, client = rt_app
    ss = _fast_shutdown(app)
    r = client.post(f"{API}/system/shutdown",
                    json={"reason": "op test"}, headers=AUTH)
    assert r.status_code == 202
    assert _wait_stage(ss, ("done", "failed"))
    kinds = _event_kinds(app)
    assert kinds.index("shutdown_requested") < \
        kinds.index("shutdown_accepted") < \
        kinds.index("os_shutdown_requested")
    assert "shutdown_experience_terminated" in kinds
    assert "playback_cleanup" in kinds
    assert "report_flush" in kinds
    assert ss.snapshot()["stage"] == "done"


def test_shutdown_during_playback(rt_app):
    """A live play must be torn down: ctx.shutdown runs the media/audio
    steps — observe they executed, not that hardware did anything."""
    app, client = rt_app
    _fast_shutdown(app)
    # simulating active playback state without real video
    app.ctx.media.tracker.status = "active"
    r = client.post(f"{API}/system/shutdown", json={}, headers=AUTH)
    assert r.status_code == 202
    ss = app.ctx.system_shutdown
    assert _wait_stage(ss, ("done", "failed"))
    res = app.ctx._shutdown_results
    assert res.get("media") == "ok" and res.get("audio") == "ok"


def test_shutdown_during_speech(rt_app):
    app, client = rt_app
    _fast_shutdown(app)
    # speech engine exists (test fixture) — shutdown must not wedge on it
    r = client.post(f"{API}/system/shutdown", json={}, headers=AUTH)
    assert r.status_code == 202
    ss = app.ctx.system_shutdown
    assert _wait_stage(ss, ("done", "failed"))
    assert "speech" in app.ctx._shutdown_results


def test_report_flush_event_on_shutdown(rt_app):
    app, client = rt_app
    _fast_shutdown(app)
    called = []
    orig = app.ctx.reports.shutdown
    app.ctx.reports.shutdown = lambda: (called.append(1), orig())[1]
    client.post(f"{API}/system/shutdown", json={}, headers=AUTH)
    ss = app.ctx.system_shutdown
    assert _wait_stage(ss, ("done", "failed"))
    assert called, "reports.shutdown never ran"
    ev = [e for e in app.ctx.events.list(100)
          if e["event_type"] == "report_flush"]
    assert ev and "flushed" in ev[-1]["message"]


def test_cleanup_step_timeout_marked_abandoned(rt_app):
    """A wedged cleanup step is abandoned inside its cap — the
    coordinator reports failure honestly, never claims success."""
    app, client = rt_app
    ss = _fast_shutdown(app)
    app.ctx.animations.suspend = lambda on: time.sleep(30)
    client.post(f"{API}/system/shutdown", json={}, headers=AUTH)
    assert _wait_stage(ss, ("done", "failed"))
    res = app.ctx._shutdown_results
    assert res["animations"] == "abandoned"


def test_os_command_failure_reported(rt_app):
    app, client = rt_app
    ss = _fast_shutdown(app, cmd=PY_FAIL)
    client.post(f"{API}/system/shutdown", json={}, headers=AUTH)
    assert _wait_stage(ss, ("done", "failed"))
    assert ss.snapshot()["stage"] == "failed"
    assert ss.snapshot()["os_error"]
    kinds = _event_kinds(app)
    assert "os_shutdown_failed" in kinds
    assert "os_shutdown_requested" not in kinds


def test_os_command_missing_reported_not_success(rt_app):
    app, client = rt_app
    ss = _fast_shutdown(app, cmd=["/nonexistent/shutdown", "-h", "now"])
    client.post(f"{API}/system/shutdown", json={}, headers=AUTH)
    assert _wait_stage(ss, ("done", "failed"))
    assert ss.snapshot()["stage"] == "failed"
    assert "command unavailable" in ss.snapshot()["os_error"]


def test_poweroff_argv_is_fixed(rt_app):
    """No user input may reach the OS command — the argv is a constant."""
    from runtime.system_shutdown import POWEROFF_CMD
    assert POWEROFF_CMD[0].endswith("sudo")
    assert "-n" in POWEROFF_CMD                    # never prompts
    assert POWEROFF_CMD[-2:] == ["-h", "now"]


# -- owned-process registry (the orphaned-cvlc fix) -----------------------------

def test_owned_process_sweep_terminates_children(tmp_path):
    from runtime.owned_procs import OwnedProcessRegistry
    reg = OwnedProcessRegistry()
    p = reg.track(subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"]),
        "cvlc-play")
    res = reg.sweep(grace_s=2.0)
    assert p.poll() is not None                    # actually terminated
    assert res["terminated"] or res["killed"]


def test_sweep_never_touches_untracked_processes(tmp_path):
    from runtime.owned_procs import OwnedProcessRegistry
    reg = OwnedProcessRegistry()
    own = reg.track(subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"]), "mine")
    other = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        reg.sweep(grace_s=2.0)
        assert own.poll() is not None
        assert other.poll() is None              # unrelated survives
    finally:
        other.kill()
        other.wait()


def test_sweep_escalates_sigterm_ignorers(tmp_path):
    from runtime.owned_procs import OwnedProcessRegistry
    reg = OwnedProcessRegistry()
    if sys.platform == "win32":
        pytest.skip("SIGTERM-ignoring semantics differ on Windows")
    p = reg.track(subprocess.Popen(
        [sys.executable, "-c",
         "import signal,time; signal.signal(signal.SIGTERM,"
         "signal.SIG_IGN); time.sleep(60)"]), "stubborn")
    res = reg.sweep(grace_s=0.5)
    assert p.poll() is not None
    assert res["killed"]
