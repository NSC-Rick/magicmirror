"""Experience Director unit tests — fake clock + simulated adapters."""

import pytest

from runtime.event_manager import EventManager
from runtime.experience_director import (
    DirectorError, ExperienceDirector, SimulatedSubsystem)


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def adv(self, s):
        self.t += s


def make_director(unavailable=None, seed=1):
    clk = Clock()
    subs = {n: SimulatedSubsystem(n) for n in
            ("media", "lighting", "audio", "voice", "physical")}
    for s in subs.values():
        s.set_clock(clk)
    for n in unavailable or []:
        subs[n]._unavailable = True
    evts = EventManager(capacity=400)
    d = ExperienceDirector(subs, evts, now=clk, device_id="t",
                           rng_seed=seed, auto_thread=False)
    return d, clk, subs, evts


def simple_def(extra_scenes=None, activation=None, caps=None):
    return {
        "experience": {"id": "exp1", "name": "Test", "version": 1,
                       "entry_scene": "s1",
                       "activation": activation or {"auto": False},
                       "capabilities_required": caps or []},
        "scenes": [
            {"id": "s1", "stage": "anticipation",
             "completion": "all_cues_done", "next": "s2",
             "cues": [{"id": "c1", "type": "media.play",
                       "params": {"asset_id": "a1"}},
                      {"id": "c2", "type": "lighting.effect",
                       "params": {"effect": "twinkle"},
                       "trigger": {"type": "offset_ms",
                                   "offset_ms": 1000}}],
             "transitions": []},
            {"id": "s2", "stage": "engagement",
             "completion": "manual",
             "cues": [{"id": "c3", "type": "control.transition",
                       "params": {"to_scene": "s3"},
                       "trigger": {"type": "on_event",
                                   "event": "go"}}],
             "transitions": [{"event": "presence_lost",
                              "to_scene": "s3"}]},
            {"id": "s3", "stage": "recovery",
             "completion": "all_cues_done",
             "cues": [{"id": "c4", "type": "media.black"},
                      {"id": "c5", "type": "lighting.off"}],
             "transitions": []},
        ] + (extra_scenes or []),
    }


def deploy_start(d, defn=None):
    d.deploy(defn or simple_def())
    return d.start("exp1")


def test_deploy_validates():
    d, _, _, _ = make_director()
    with pytest.raises(DirectorError):
        d.deploy({"experience": {"id": "x"}, "scenes": []})


def test_immediate_and_timed_cues():
    d, clk, subs, _ = make_director()
    deploy_start(d)
    # immediate cue dispatched; offset cue pending
    assert subs["media"].dispatched[0]["cue"]["id"] == "c1"
    assert subs["lighting"].dispatched == []
    clk.adv(1.1)
    d.tick()
    assert subs["lighting"].dispatched[0]["cue"]["id"] == "c2"


def test_scene_advances_when_cues_done():
    d, clk, subs, _ = make_director()
    deploy_start(d)
    clk.adv(1.1); d.tick()
    snap = d.snapshot()
    assert snap["scene_id"] == "s2"
    assert snap["stage"] == "engagement"


def test_event_transition():
    d, clk, _, evts = make_director()
    deploy_start(d)
    clk.adv(1.1); d.tick()
    d.handle_event({"type": "go", "source": "test", "data": {}})
    # s3 is terminal — the whole run completes through it
    kinds = [e["event_type"] for e in evts.list(50)]
    assert "scene_transition" in kinds or "scene_entered" in kinds
    assert "experience_completed" in kinds


def test_full_run_completes():
    d, clk, subs, _ = make_director()
    deploy_start(d)
    clk.adv(1.1); d.tick()
    d.handle_event({"type": "presence_lost", "data": {}})
    d.tick()
    snap = d.snapshot()
    assert snap["state"] == "idle"          # finished, cues torn down
    assert any(c["cue"]["id"] == "c4" for c in subs["media"].dispatched)
    assert any(c["cue"]["id"] == "c5" for c in subs["lighting"].dispatched)


def test_finish_emits_scene_completed_for_open_scene():
    """Final-state completeness: the scene open at _finish emits
    scene_completed (outcome=experience outcome) BEFORE the terminal
    event, so the recorder reconciles it as terminated — not
    'open_at_termination' on a clean run."""
    d, clk, _, evts = make_director()
    deploy_start(d)
    clk.adv(1.1); d.tick()
    d.handle_event({"type": "presence_lost", "data": {}})
    d.tick()
    kinds = [e["event_type"] for e in evts.list(100)]
    comp = [i for i, k in enumerate(kinds) if k == "experience_completed"]
    sdone = [(i, e) for i, e in enumerate(evts.list(100))
             if e["event_type"] == "scene_completed"]
    assert comp and sdone
    # the final scene (s3) closes before the terminal event
    last = sdone[-1]
    assert last[0] < comp[0]
    assert (last[1].get("data") or {}).get("outcome") == "completed"


def test_on_cue_dependency():
    defn = simple_def()
    defn["scenes"][0]["cues"] = [
        {"id": "c1", "type": "audio.play", "params": {},
         "completion": {"type": "duration_ms", "duration_ms": 500}},
        {"id": "c2", "type": "lighting.effect",
         "params": {"effect": "solid"},
         "trigger": {"type": "on_cue", "cue": "c1"}}]
    d, clk, subs, _ = make_director()
    deploy_start(d, defn)
    assert subs["lighting"].dispatched == []
    clk.adv(0.6); d.tick()
    assert subs["lighting"].dispatched


def test_resource_conflict_serializes():
    defn = simple_def()
    defn["scenes"][0]["cues"] = [
        {"id": "v1", "type": "media.play_loop",
         "params": {"asset_id": "x"},
         "completion": {"type": "duration_ms", "duration_ms": 3000}},
        {"id": "v2", "type": "media.play",
         "params": {"asset_id": "y"}}]
    d, clk, subs, _ = make_director()
    deploy_start(d, defn)
    # v2 can't dispatch — display owned by v1
    assert len(subs["media"].dispatched) == 1
    clk.adv(3.1); d.tick()
    assert subs["media"].dispatched[-1]["cue"]["id"] == "v2"


def test_duplicate_event_dropped():
    d, clk, _, _ = make_director()
    deploy_start(d)
    e = {"type": "go", "id": "evt-1", "data": {}}
    d.handle_event(e)
    # second identical-id event must not re-fire transitions/cues
    res = d.handle_event(dict(e))
    assert res["handled"] is False and res["reason"] == "duplicate"


def test_stale_exec_events_ignored():
    d, clk, _, _ = make_director()
    r = deploy_start(d)
    cur = d.snapshot()["exec_id"]
    res = d.handle_event({"type": "go",
                          "data": {"exec_id": "old-exec"}})
    assert res["handled"] is False


def test_required_capability_blocks_start():
    d, _, _, _ = make_director(unavailable=["lighting"])
    with pytest.raises(DirectorError) as e:
        deploy_start(d, simple_def(caps=["lighting"]))
    assert e.value.code == "missing_capability"


def test_optional_failure_continues():
    defn = simple_def()
    defn["scenes"][0]["cues"] = [
        {"id": "bad", "type": "lighting.effect",
         "params": {"effect": "x"}, "required": False},
        {"id": "c1", "type": "media.play",
         "params": {"asset_id": "a"}}]
    d, clk, subs, evts = make_director(unavailable=["lighting"])
    deploy_start(d, defn)
    assert subs["media"].dispatched          # experience continued
    fails = [e for e in evts.list(50)
             if e["event_type"] == "cue_failed"]
    assert fails and "bad" in fails[0]["message"]


def test_required_failure_aborts():
    defn = simple_def()
    defn["scenes"][0]["cues"] = [
        {"id": "bad", "type": "lighting.effect",
         "params": {"effect": "x"}, "required": True,
         "on_failure": "abort"}]
    d, clk, subs, evts = make_director(unavailable=["lighting"])
    deploy_start(d, defn)
    d.tick()
    snap = d.snapshot()
    assert snap["state"] == "idle"


def test_cue_timeout_and_retry():
    defn = simple_def()
    defn["scenes"][0]["cues"] = [
        {"id": "flaky", "type": "media.play", "params": {"asset_id": "a"},
         "retry": {"count": 2, "delay_ms": 100}, "timeout_ms": 5000}]
    d, clk, subs, _ = make_director()
    subs["media"].fail_next = True
    deploy_start(d, defn)
    clk.adv(0.2); d.tick()                   # retry fires
    assert len(subs["media"].dispatched) == 1


def test_random_deterministic_seed():
    defn = simple_def(extra_scenes=[])
    defn["scenes"][0]["cues"] = [
        {"id": "r", "type": "control.random",
         "params": {"options": ["s2", "s3"]}}]
    picks = []
    for _ in range(2):
        d, clk, subs, evts = make_director(seed=7)
        deploy_start(d, defn)
        entered = [e["data"].get("to") or e["message"].split()[-1]
                   for e in evts.list(50)
                   if e["event_type"] == "scene_entered"]
        picks.append(entered[-1] if entered else None)
        d.abort()
    assert picks[0] == picks[1] is not None  # seeded → deterministic


def test_presence_auto_activation():
    d, clk, subs, _ = make_director()
    d.deploy(simple_def(activation={
        "auto": True, "trigger": "presence_confirmed",
        "confirm_ms": 500, "debounce_ms": 50}))
    for _ in range(6):                       # sustained presence ~600ms
        d.handle_event({"type": "presence_detected", "data": {}})
        clk.adv(0.1)
    d.tick()
    snap = d.snapshot()
    assert snap["presence"] == "present"
    assert snap["state"] == "running"
    assert snap["auto"] is True


def test_presence_departure_delay():
    d, clk, _, _ = make_director()
    d.deploy(simple_def(activation={
        "auto": True, "confirm_ms": 100, "debounce_ms": 0,
        "departure_delay_ms": 2000}))
    d.handle_event({"type": "presence_detected", "data": {}})
    clk.adv(0.2); d.tick()
    d.handle_event({"type": "presence_lost", "data": {}})
    assert d._presence["state"] == "departing"
    clk.adv(2.1); d.tick()
    assert d._presence["state"] == "absent"


def test_cooldown_blocks_retrigger():
    d, clk, _, _ = make_director()
    d.deploy(simple_def(activation={
        "auto": True, "trigger": "presence_confirmed",
        "confirm_ms": 0, "debounce_ms": 0, "cooldown_s": 30}))
    d.handle_event({"type": "presence_detected", "data": {}})
    d.tick()
    assert d.snapshot()["state"] == "running"
    d.abort("test")
    # same presence — cooldown prevents immediate retrigger
    d.handle_event({"type": "presence_detected", "data": {}})
    d.tick()
    assert d.snapshot()["state"] == "idle"


def test_manual_override_suspends_dispatch():
    defn = simple_def()
    defn["scenes"][0]["cues"] = [
        {"id": "late", "type": "media.play",
         "params": {"asset_id": "a"},
         "trigger": {"type": "offset_ms", "offset_ms": 500}}]
    d, clk, subs, _ = make_director()
    deploy_start(d, defn)
    d.handle_event({"type": "manual_override", "data": {}})
    clk.adv(1.0); d.tick()
    assert subs["media"].dispatched == []
    d.handle_event({"type": "manual_release", "data": {}})
    clk.adv(0.6); d.tick()
    assert subs["media"].dispatched


def test_estop_safe_state():
    d, clk, subs, _ = make_director()
    deploy_start(d)
    d.emergency_stop("test")
    snap = d.snapshot()
    assert snap["state"] == "idle"
    # every subsystem got safe_state
    assert all(any(c["cue"]["id"] == "_safe_" for c in s.dispatched)
               for s in subs.values())


def test_maintenance_blocks():
    d, clk, _, _ = make_director()
    d.deploy(simple_def())
    d.set_maintenance(True)
    with pytest.raises(DirectorError):
        d.start("exp1")
    d.set_maintenance(False)
    assert d.start("exp1")["exp_id"] == "exp1"


def test_redeploy_active_blocked():
    d, clk, _, _ = make_director()
    deploy_start(d)
    with pytest.raises(DirectorError):
        d.deploy(simple_def())               # same exp_id while running


def test_scene_timeout_abort():
    defn = simple_def()
    defn["scenes"][1]["completion"] = "manual"
    defn["scenes"][1]["timeout_s"] = 5
    defn["scenes"][1]["timeout_behavior"] = "abort"
    d, clk, _, _ = make_director()
    deploy_start(d, defn)
    clk.adv(1.1); d.tick()                   # reach s2
    clk.adv(5.1); d.tick()
    assert d.snapshot()["state"] == "idle"


def test_wait_event_completion():
    defn = simple_def()
    defn["scenes"][0]["cues"] = [
        {"id": "w", "type": "control.wait_event",
         "params": {"event": "speech_completed"}},
        {"id": "next", "type": "control.transition",
         "params": {"to_scene": "s2"},
         "trigger": {"type": "on_cue", "cue": "w"}}]
    d, clk, _, _ = make_director()
    deploy_start(d, defn)
    assert d.snapshot()["scene_id"] == "s1"
    d.handle_event({"type": "speech_completed", "data": {}})
    d.tick()
    assert d.snapshot()["scene_id"] == "s2"


def test_max_duration_aborts():
    defn = simple_def()
    defn["experience"]["max_duration_s"] = 10
    defn["scenes"][0]["cues"] = [
        {"id": "hold", "type": "media.play_loop",
         "params": {"asset_id": "x"}}]
    d, clk, _, _ = make_director()
    deploy_start(d, defn)
    clk.adv(11); d.tick()
    assert d.snapshot()["state"] == "idle"


# ---------------------------------------------------------------------------
# E2E: director-owned vs manual playback (ONP sequencing defect — a
# media.play_category cue used to call the manual handler and abort the
# very experience it belonged to)
# ---------------------------------------------------------------------------

import io    # noqa: E402
import time  # noqa: E402


def _reg_asset(ctx, aid, filename, meta):
    ctx.assets.store(io.BytesIO(b"\x00fake-clip"), aid, filename, meta=meta)


def _onp_two_scene_def(loop=False):
    return {
        "experience": {"id": "onp", "name": "ONP", "version": 1,
                       "entry_scene": "s1",
                       "activation": {"auto": False}},
        "scenes": [
            {"id": "s1", "stage": "anticipation",
             "completion": "all_cues_done", "next": "s2",
             "cues": [{"id": "c1", "type": "media.play_category",
                       "params": {"category": "awakening",
                                  "character_id": "santa",
                                  "loop": loop},
                       "completion": {"type": "adapter"}}]},
            {"id": "s2", "stage": "engagement",
             "completion": "all_cues_done",
             "cues": [{"id": "c2", "type": "media.play_category",
                       "params": {"category": "greeting",
                                  "character_id": "santa",
                                  "loop": loop},
                       "completion": {"type": "adapter"}}]},
        ],
    }


def _wait_terminal(ctx, kinds=("experience_completed",
                               "experience_aborted",
                               "experience_faulted"), timeout=10):
    deadline = time.time() + timeout
    while time.time() < deadline:
        ev = ctx.events.list(400)
        if any(e["event_type"] in kinds for e in ev):
            return ev
        time.sleep(0.05)
    return ctx.events.list(400)


def test_director_category_cues_chain_across_scenes(runtime_ctx):
    """Two consecutive category-based video cues must execute
    automatically across a scene boundary — the play must not abort
    the experience that issued it."""
    ctx = runtime_ctx
    _reg_asset(ctx, "awake1", "awake.mp4",
               {"category": "awakening", "character_id": "santa",
                "duration_ms": 60})
    _reg_asset(ctx, "greet1", "greet.mp4",
               {"category": "greeting", "character_id": "santa",
                "duration_ms": 60})
    ctx.active_character = "santa"
    ctx.director.deploy(_onp_two_scene_def())
    ctx.director.start("onp")
    ev = _wait_terminal(ctx)
    types = [e["event_type"] for e in ev]
    assert "experience_aborted" not in types
    assert "experience_faulted" not in types
    assert "experience_completed" in types
    cats = [(e.get("data") or {}).get("category")
            for e in ev if e["event_type"] == "playback_started"
            and e.get("source") != "director"]
    assert "awakening" in cats, f"awakening never played: {types}"
    assert "greeting" in cats, f"greeting never played: {types}"


def test_manual_category_trigger_still_aborts_experience(runtime_ctx):
    """Preserve the override contract: an external play_category during
    an active run is a manual override and MUST abort it."""
    ctx = runtime_ctx
    _reg_asset(ctx, "awake1", "awake.mp4",
               {"category": "awakening", "character_id": "santa",
                "duration_ms": 60000})   # long clip — run stays active
    ctx.active_character = "santa"
    defn = _onp_two_scene_def()
    defn["scenes"][0]["cues"].append(
        {"id": "hold", "type": "control.wait_event",
         "params": {"event": "never_arrives"},
         "completion": {"type": "adapter"}})
    ctx.director.deploy(defn)
    ctx.director.start("onp")
    ctx.play_category("awakening", character_id="santa")  # operator — no internal
    ev = _wait_terminal(ctx, timeout=6)
    assert any(e["event_type"] == "experience_aborted" for e in ev), \
        "manual category trigger must abort the active experience"


# ---------------------------------------------------------------------------
# Concurrency — v0.6.7 physical deadlock: director._lock held during a
# media.play -> player.stop() while a libvlc event-thread callback blocked
# on that same lock inside handle_event => circular freeze. These tests
# exercise the runtime-side contract: snapshot() must stay responsive and
# events arriving on other threads must not wedge the run.
# ---------------------------------------------------------------------------

import threading  # noqa: E402


def test_director_snapshot_responsive_under_contention(runtime_ctx):
    """snapshot() must degrade to a busy snapshot, never hang — the
    Execution Monitor HTTP handler calls it directly."""
    d = runtime_ctx.director
    d._lock.acquire()          # simulate _pump holding the lock
    result = {}

    def probe():
        result["snap"] = d.snapshot(wait_s=0.5)

    t = threading.Thread(target=probe)
    t0 = time.time()
    t.start(); t.join(timeout=4)
    d._lock.release()
    assert not t.is_alive(), "snapshot() hung while _lock was held"
    assert time.time() - t0 < 3
    assert result["snap"].get("busy") is True
    assert result["snap"]["state"] == "busy"


def test_director_concurrent_status_polling_during_run(runtime_ctx):
    """Polling snapshot() + playback_status() from another thread while
    scenes transition must not stall or corrupt the run."""
    ctx = runtime_ctx
    _reg_asset(ctx, "awake1", "awake.mp4",
               {"category": "awakening", "character_id": "santa",
                "duration_ms": 80})
    _reg_asset(ctx, "greet1", "greet.mp4",
               {"category": "greeting", "character_id": "santa",
                "duration_ms": 80})
    ctx.active_character = "santa"
    ctx.director.deploy(_onp_two_scene_def())
    stop = threading.Event()
    errors = []

    def poll():
        while not stop.is_set():
            try:
                ctx.director.snapshot(wait_s=0.1)
                ctx.media.playback_status()
            except Exception as e:
                errors.append(e)
            time.sleep(0.005)

    t = threading.Thread(target=poll, daemon=True)
    t.start()
    ctx.director.start("onp")
    ev = _wait_terminal(ctx)
    stop.set(); t.join(timeout=2)
    types = [e["event_type"] for e in ev]
    assert not errors
    assert "experience_completed" in types
    assert "experience_aborted" not in types


def test_director_consecutive_two_clip_executions(runtime_ctx):
    """Five consecutive two-clip runs (physical gate asks for 20 on Pi)
    — each must complete with both categories played, no wedging."""
    ctx = runtime_ctx
    _reg_asset(ctx, "awake1", "awake.mp4",
               {"category": "awakening", "character_id": "santa",
                "duration_ms": 50})
    _reg_asset(ctx, "greet1", "greet.mp4",
               {"category": "greeting", "character_id": "santa",
                "duration_ms": 50})
    ctx.active_character = "santa"
    ctx.director.deploy(_onp_two_scene_def())
    for run in range(5):
        ctx.director.start("onp")
        ev = _wait_terminal(ctx)
        types = [e["event_type"] for e in ev]
        assert "experience_completed" in types, \
            f"run {run}: did not complete: {types}"
        assert "experience_faulted" not in types, \
            f"run {run}: faulted: {types}"
        # _finish() logs the terminal event just before clearing _exec —
        # wait for state=idle (serialized by _lock) before restarting.
        for _ in range(100):
            if ctx.director.snapshot()["state"] == "idle":
                break
            time.sleep(0.05)
        time.sleep(0.05)


def test_director_event_from_other_thread_during_transition(runtime_ctx):
    """An async playback event arriving on a foreign thread mid-run
    (the libvlc-event shape) must be handled without deadlock."""
    ctx = runtime_ctx
    _reg_asset(ctx, "awake1", "awake.mp4",
               {"category": "awakening", "character_id": "santa",
                "duration_ms": 8000})   # long clip — run stays active
    ctx.active_character = "santa"
    defn = _onp_two_scene_def()
    ctx.director.deploy(defn)
    ctx.director.start("onp")
    time.sleep(0.3)
    done = threading.Event()

    def foreign_event():
        ctx.director.handle_event(
            {"event": "esp32.presence", "params": {"present": True}})
        done.set()

    t = threading.Thread(target=foreign_event)
    t.start()
    assert done.wait(timeout=3), \
        "handle_event from a foreign thread deadlocked during a run"
    t.join()


# ---------------------------------------------------------------------------
# ONP farewell defect — full-stack regression against the REAL LibVlcBackend
# (stub vlc module). A scene-boundary media.play cue with adapter completion
# must wait for the NEW clip's real end even though the outgoing clip's dying
# events land on the same player slot while the tracker is already armed.
# ---------------------------------------------------------------------------

import sys  # noqa: E402

from shared import constants as C  # noqa: E402


def _libvlc_ctx(monkeypatch, tmp_path):
    from tests.test_stabilization import _fake_vlc_module
    monkeypatch.setitem(sys.modules, "vlc", _fake_vlc_module())
    from runtime.config import Config as RuntimeConfig
    from runtime.main import create_app as create_runtime_app
    cfg = RuntimeConfig({
        "device_id": "t-mirror", "api_token": "t",
        "media_dir": str(tmp_path / "rtm"),
        "log_file": str(tmp_path / "logs" / "rt.log"),
        "player": "libvlc", "state_timeouts": {}})
    return create_runtime_app(cfg).ctx


def _wait_scene(ctx, scene_id, timeout=5):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if ctx.director.snapshot().get("scene_id") == scene_id:
            return True
        time.sleep(0.05)
    return False


def _wait_status(ctx, status, timeout=5):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if ctx.media.tracker.status == status:
            return True
        time.sleep(0.05)
    return False


def _end_clip(backend):
    """Model a real end-of-clip: observable player+sequence state reaches
    its terminal BEFORE the advisory 'ended' notification — verify-then-
    act applies only what the player observably did."""
    backend._mp.state = "ended"
    backend._inst.mlps[-1].state = "ended"


def test_farewell_clip_survives_dying_player_events(monkeypatch, tmp_path):
    """reveal -> farewell -> recovery with adapter-tracked clips: the
    outgoing clip's dying Stopped lands on the same slot after f_clip
    armed the tracker — it must not complete the cue and skip the
    farewell clip into recovery."""
    ctx = _libvlc_ctx(monkeypatch, tmp_path)
    backend = ctx.media.backend
    backend._exec.wait_idle()
    _reg_asset(ctx, "clip-a", "a.mp4", {"duration_ms": 8000})
    _reg_asset(ctx, "clip-b", "b.mp4", {"duration_ms": 8000})
    defn = {
        "experience": {"id": "onp", "name": "ONP", "version": 1,
                       "entry_scene": "reveal",
                       "activation": {"auto": False}},
        "scenes": [
            {"id": "reveal", "stage": "engagement",
             "completion": "all_cues_done",
             "cues": [{"id": "v_clip", "type": "media.play",
                       "params": {"asset_id": "clip-a"},
                       "completion": {"type": "adapter"}}],
             "transitions": [{"event": "playback_completed",
                              "to_scene": "farewell"}]},
            {"id": "farewell", "stage": "departure",
             "completion": "all_cues_done", "next": "recovery",
             "cues": [{"id": "f_clip", "type": "media.play",
                       "params": {"asset_id": "clip-b"},
                       "required": True,
                       "completion": {"type": "adapter"}}]},
            {"id": "recovery", "stage": "recovery",
             "completion": "all_cues_done",
             "cues": [{"id": "r_black", "type": "media.black"}]},
        ],
    }
    ctx.director.deploy(defn)
    ctx.director.start("onp")
    p = backend._mp
    p.em.fire(1)                             # reveal clip playing
    assert _wait_status(ctx, C.PB_ACTIVE)
    _end_clip(backend)
    p.em.fire(4)                             # reveal clip ends -> transition
    assert _wait_scene(ctx, "farewell")
    assert ctx.media.tracker.status == C.PB_STARTING
    p.em.fire(3)                             # outgoing clip's dying Stopped
    time.sleep(0.4)                          # several director ticks pass
    assert ctx.director.snapshot().get("scene_id") == "farewell", \
        "stale Stopped completed f_clip — farewell skipped into recovery"
    p.em.fire(1)                             # farewell clip's real Playing
    assert _wait_status(ctx, C.PB_ACTIVE)
    _end_clip(backend)
    p.em.fire(4)                             # its real End
    ev = _wait_terminal(ctx)
    etypes = [e["event_type"] for e in ev]
    assert "experience_completed" in etypes
    assert "experience_aborted" not in etypes


def test_stale_stop_skip_reproduces_defect_semantics(monkeypatch, tmp_path):
    """Consecutive runs stay stable — the ten-performance gate."""
    ctx = _libvlc_ctx(monkeypatch, tmp_path)
    backend = ctx.media.backend
    backend._exec.wait_idle()
    _reg_asset(ctx, "clip-a", "a.mp4", {"duration_ms": 8000})
    _reg_asset(ctx, "clip-b", "b.mp4", {"duration_ms": 8000})
    defn = {
        "experience": {"id": "onp", "name": "ONP", "version": 1,
                       "entry_scene": "reveal",
                       "activation": {"auto": False}},
        "scenes": [
            {"id": "reveal", "stage": "engagement",
             "completion": "all_cues_done",
             "cues": [{"id": "v_clip", "type": "media.play",
                       "params": {"asset_id": "clip-a"},
                       "completion": {"type": "adapter"}}],
             "transitions": [{"event": "playback_completed",
                              "to_scene": "farewell"}]},
            {"id": "farewell", "stage": "departure",
             "completion": "all_cues_done", "next": "recovery",
             "cues": [{"id": "f_clip", "type": "media.play",
                       "params": {"asset_id": "clip-b"},
                       "required": True,
                       "completion": {"type": "adapter"}}]},
            {"id": "recovery", "stage": "recovery",
             "completion": "all_cues_done",
             "cues": [{"id": "r_black", "type": "media.black"}]},
        ],
    }
    ctx.director.deploy(defn)
    for run in range(5):
        ctx.director.start("onp")
        p = backend._mp
        p.em.fire(1)
        assert _wait_status(ctx, C.PB_ACTIVE)
        _end_clip(backend)
        p.em.fire(4)
        assert _wait_scene(ctx, "farewell"), f"run {run}: never entered"
        p.em.fire(3)                         # stale Stopped mid-arm
        time.sleep(0.3)
        assert ctx.director.snapshot().get("scene_id") == "farewell", \
            f"run {run}: farewell skipped"
        p.em.fire(1)
        assert _wait_status(ctx, C.PB_ACTIVE)
        _end_clip(backend)
        p.em.fire(4)
        ev = _wait_terminal(ctx)
        assert "experience_completed" in \
            [e["event_type"] for e in ev], f"run {run} did not complete"
        for _ in range(100):
            if ctx.director.snapshot()["state"] == "idle":
                break
            time.sleep(0.05)


# ---------------------------------------------------------------------------
# Sprint 7B — failed cues must release cue-held resources (duck holds)
# ---------------------------------------------------------------------------

class _CancelRec(SimulatedSubsystem):
    def __init__(self, name):
        super().__init__(name)
        self.cancelled = []

    def cancel(self, cue):
        self.cancelled.append(cue["id"])


def test_failed_cue_releases_held_resources():
    """_fail_cue previously never called sub.cancel — a dialogue media
    cue failing mid-run leaked its duck hold into the rest of the run."""
    clk = Clock()
    sub = _CancelRec("media")
    evts = EventManager(capacity=100)
    d = ExperienceDirector({"media": sub}, evts, now=clk, device_id="t",
                           auto_thread=False)
    d.deploy({"experience": {"id": "e1", "entry_scene": "s",
                             "activation": {"auto": False}},
              "scenes": [{"id": "s", "completion": "manual",
                          "cues": [{"id": "c1", "type": "media.play",
                                    "params": {}, "timeout_ms": 100,
                                    "completion": {"type": "adapter"}}],
                          "transitions": []}]})
    d.start("e1")
    assert sub.dispatched
    d._fail_cue(d._exec["cues"]["c1"], "test-failure")
    assert sub.cancelled == ["c1"]


def test_enqueue_event_never_blocks_on_director_lock():
    """Subsystem->director ingest must return while _lock is held —
    the GIE/audio producer threads hold their own locks; a synchronous
    handle_event there was the commissioned lock inversion."""
    evts = EventManager(capacity=50)
    d = ExperienceDirector({}, evts, auto_thread=True)
    try:
        with d._lock:                       # producer arrives mid-dispatch
            r = d.enqueue_event({"type": "probe", "id": "e-ing-1"})
        assert r["queued"] is True
        deadline = time.time() + 3
        while "e-ing-1" not in d._seen_set and time.time() < deadline:
            time.sleep(0.02)
        assert "e-ing-1" in d._seen_set     # drain thread processed it
    finally:
        d.shutdown()


def test_enqueue_event_preserves_fifo_and_stale_guards():
    """Queued ingest keeps per-producer ordering and the existing
    stale-exec/dedup semantics of handle_event."""
    evts = EventManager(capacity=50)
    d = ExperienceDirector({}, evts, auto_thread=True)
    try:
        for i in range(5):
            d.enqueue_event({"type": "probe", "id": f"ord-{i}"})
        d.enqueue_event({"type": "probe", "id": "ord-2"})   # duplicate
        deadline = time.time() + 3
        while len(d._seen_events) < 5 and time.time() < deadline:
            time.sleep(0.02)
        time.sleep(0.1)                    # let the duplicate drain too
        assert list(d._seen_events) == [f"ord-{i}" for i in range(5)], \
            "ordering broken or duplicate admitted by queued ingest"
    finally:
        d.shutdown()
