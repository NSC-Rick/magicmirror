"""Guest Interaction Engine (v0.7) — state machine, suppression,
providers, director integration and config validation.

Deterministic: engines run with auto_tick=False and an injected clock;
the SimulatedMicProvider.feed() primitive drives frames synchronously.
"""

import time
import types
from types import SimpleNamespace

import pytest

from runtime.interaction import (InteractionEngine, SimulatedMicProvider,
                                 ArecordMicProvider, make_provider,
                                 validate_interaction_config,
                                 INTERACTION_DEFAULTS)
from runtime.interaction.providers import arecord_devices


def _mk(cfg=None, playback=None, auto=False):
    evs = []
    t = [1000.0]
    eng = InteractionEngine(
        provider=SimulatedMicProvider(cfg or {}),
        on_director_event=lambda e: evs.append(e["type"]),
        playback_active=playback or (lambda: False),
        now=lambda: t[0], auto_tick=auto,
        cfg=cfg or {})
    eng.provider._stop.set()           # no live tick thread in tests
    return eng, evs, t


def _speech(eng, n=8):
    """n frames at speech level (~50 ms each)."""
    for _ in range(n):
        eng.provider.feed(-30.0)


def _silent(eng, n=4):
    for _ in range(n):
        eng.provider.feed(-80.0)


# ---------------------------------------------------------------------------
# state machine
# ---------------------------------------------------------------------------

def test_happy_path_events_and_completion():
    eng, evs, t = _mk()
    eng.arm(); eng.tick()
    assert eng.state == "listening"
    _speech(eng, 8)                     # 400 ms >= min 300
    assert eng.state == "speech_active"
    _silent(eng)
    assert eng.state == "end_of_speech_candidate"
    t[0] += 2.0                         # > 1.5 s end silence
    eng.tick()
    assert eng.state == "response_complete"
    assert eng.result == "response_complete"
    assert evs == ["interaction.armed", "interaction.listening",
                   "interaction.speech_started",
                   "interaction.speech_ended",
                   "interaction.response_complete"]


def test_completion_published_once():
    eng, evs, t = _mk()
    eng.arm(); eng.tick()
    _speech(eng, 8); _silent(eng); t[0] += 2.0; eng.tick()
    eng.tick(); eng.tick()
    assert evs.count("interaction.response_complete") == 1


def test_no_response_timeout():
    eng, evs, t = _mk()
    eng.arm(); eng.tick()
    t[0] += 11.0                        # > response_timeout_s = 10
    eng.tick()
    assert eng.state == "timeout" and eng.result == "timeout"
    assert "interaction.timeout" in evs


def test_brief_pause_does_not_complete():
    """A 500 ms pause mid-response must not trigger completion."""
    eng, evs, t = _mk()
    eng.arm(); eng.tick()
    _speech(eng, 8)
    _silent(eng, 2)                     # pause begins → EOS candidate
    assert eng.state == "end_of_speech_candidate"
    _speech(eng, 4)                     # guest resumes
    assert eng.state == "speech_active"
    assert "interaction.response_complete" not in evs


def test_noise_blip_below_min_speech_is_discarded():
    eng, evs, t = _mk()
    eng.arm(); eng.tick()
    _speech(eng, 2)                     # 100 ms < 300 ms min
    _silent(eng, 1)
    assert eng.state == "listening"     # back to listening, not EOS
    t[0] += 11.0; eng.tick()
    assert eng.state == "timeout"


def test_max_duration_enforced_during_continuous_speech():
    eng, evs, t = _mk()
    eng.arm(); eng.tick()
    _speech(eng, 8)
    t[0] += 31.0                        # > max_duration_s = 30
    eng.tick()
    assert eng.state == "timeout"
    assert "interaction.timeout" in evs


def test_cancel():
    eng, evs, t = _mk()
    eng.arm(); eng.tick()
    eng.cancel()
    assert eng.state == "cancelled" and eng.result == "cancelled"
    assert "interaction.cancelled" in evs


def test_stale_frames_ignored_when_idle():
    eng, evs, t = _mk()
    _speech(eng, 5)                     # idle — no session
    assert eng.state == "idle"
    assert evs == []


def test_session_generations_isolated():
    eng, evs, t = _mk()
    eng.arm(); eng.tick()
    eng.cancel()
    s1 = eng.session
    eng.arm()
    assert eng.session == s1 + 1 and eng.result is None
    eng.tick()
    assert eng.state == "listening"


def test_provider_failure_during_session():
    eng, evs, t = _mk()
    eng.arm(); eng.tick()
    eng.on_device_event("error", {"error": "mic unplugged"})
    assert eng.state == "error" and eng.result == "error"
    assert "interaction.error" in evs


# ---------------------------------------------------------------------------
# playback-echo suppression
# ---------------------------------------------------------------------------

def test_arm_waits_for_playback_quiescence():
    """Character dialogue must not trigger the guest detector."""
    active = [True]
    eng, evs, t = _mk(playback=lambda: active[0])
    eng.arm()
    for _ in range(5):
        eng.tick()
    assert eng.state == "armed"          # never listening mid-dialogue
    _speech(eng, 8)
    assert eng.state == "armed"          # frames can't advance while armed
    active[0] = False
    eng._last_playback_at = t[0]         # just ended → suppress window
    eng.tick()
    assert eng.state == "armed"
    t[0] += 0.6                          # past suppress_ms = 500
    eng.tick()
    assert eng.state == "listening"


def test_notify_playback_event_suppresses():
    eng, evs, t = _mk()
    eng.notify_playback_event("ended")
    eng.arm(); eng.tick()
    assert eng.state == "armed"
    t[0] += 0.6; eng.tick()
    assert eng.state == "listening"


def test_audio_surface_only_suppresses_for_dialogue():
    """R0001: the runtime suppression surface must reflect SOUNDING
    dialogue, not media-tracker status — a looping non-dialogue
    listening clip holds the mic closed for its whole duration
    under the old rule."""
    from runtime.main import RuntimeContext
    trk = SimpleNamespace(status="active", dialogue=False)
    quiet = SimpleNamespace(suppress_detection=False,
                            state="playing")
    ctx = SimpleNamespace(
        media=SimpleNamespace(tracker=trk),
        audio=SimpleNamespace(_instances={"a1": quiet}))
    assert RuntimeContext._audio_surface_active(ctx) is False
    quiet.suppress_detection = True
    assert RuntimeContext._audio_surface_active(ctx) is True
    # a declared-dialogue clip suppresses before its audio attaches
    ctx.audio._instances.clear()
    trk.status, trk.dialogue = "starting", True
    assert RuntimeContext._audio_surface_active(ctx) is True
    trk.status = "active"            # active + no sounding audio →
    assert RuntimeContext._audio_surface_active(ctx) is False


# ---------------------------------------------------------------------------
# config validation
# ---------------------------------------------------------------------------

def test_config_defaults_and_bounds():
    clean, errors = validate_interaction_config({})
    assert errors == []
    assert clean["min_speech_ms"] == 300
    assert clean["end_silence_ms"] == 1500
    assert clean["response_timeout_s"] == 10
    assert clean["max_duration_s"] == 30

    _, errors = validate_interaction_config({
        "min_speech_ms": 10, "response_timeout_s": 60,
        "max_duration_s": 30, "provider": "nonsense"})
    assert any("min_speech_ms" in e for e in errors)
    assert any("response_timeout_s" in e for e in errors)
    assert any("provider" in e for e in errors)


def test_update_config_applies_valid_fields():
    eng, _, _ = _mk()
    res = eng.update_config({"end_silence_ms": 900, "sensitivity": 80})
    assert res["applied"]["end_silence_ms"] == 900
    assert eng.provider.sensitivity == 80


# ---------------------------------------------------------------------------
# providers
# ---------------------------------------------------------------------------

def test_make_provider_auto_degrades_without_arecord(monkeypatch):
    monkeypatch.setattr(
        "runtime.interaction.providers.shutil.which", lambda _: None)
    p = make_provider({"provider": "auto"})
    assert isinstance(p, SimulatedMicProvider)


def test_arecord_provider_reports_unavailable(monkeypatch):
    monkeypatch.setattr(
        "runtime.interaction.providers.shutil.which", lambda _: None)
    p = ArecordMicProvider({"provider": "arecord"})
    r = p.open()
    assert r["available"] is False
    assert p.status()["arecord_available"] is False


def test_arecord_devices_parsing(monkeypatch):
    import subprocess
    out = ("**** List of CAPTURE Hardware Devices ****\n"
           "card 2: C920 [HD Pro Webcam C920], device 0: USB Audio "
           "[USB Audio]\n  Subdevices: 1/1\n")
    monkeypatch.setattr("runtime.interaction.providers.shutil.which",
                        lambda c: "/usr/bin/arecord")
    monkeypatch.setattr(subprocess, "run", lambda *a, **k:
                        types.SimpleNamespace(stdout=out))
    from runtime.interaction.providers import arecord_devices
    devs = arecord_devices()
    assert devs == [{"id": "plughw:CARD=C920,DEV=0", "hw_id": "hw:2,0",
                     "card_name": "C920",
                     "name": "HD Pro Webcam C920"}]


def test_rms_dbfs():
    import struct
    from runtime.interaction.providers import rms_dbfs
    silence = struct.pack("<100h", *([0] * 100))
    loud = struct.pack("<100h", *([16000] * 100))
    assert rms_dbfs(silence) <= -100
    assert -7 < rms_dbfs(loud) < -5


def test_simulated_provider_scripts():
    p = SimulatedMicProvider({})
    p.simulate_response(speech_ms=800, trail_ms=1800)
    p.simulate_silence(500)
    assert p.status()["queued_segments"] == 3
    assert p.devices()[0]["simulated"] is True


def test_ambient_calibration():
    eng, _, _ = _mk()
    eng.provider.calibrate(seconds=0.1)
    eng.provider._emit_level(-55.0)
    import time; time.sleep(0.15)
    eng.provider._emit_level(-55.0)     # triggers finish
    assert eng.provider.ambient_dbfs is not None


# ---------------------------------------------------------------------------
# director integration
# ---------------------------------------------------------------------------

def _director_ctx(engine):
    """Minimal subsystem ctx for InteractionSubsystem."""
    from types import SimpleNamespace
    return SimpleNamespace(interaction=engine)


def test_interaction_subsystem_cues():
    from runtime.subsystems import InteractionSubsystem
    eng, evs, t = _mk()
    sub = InteractionSubsystem(_director_ctx(eng))
    assert sub.available() and "interaction" in sub.capabilities()

    ok, _ = sub.execute({"id": "a1", "type": "interaction.arm"}, {})
    assert ok and eng.state in ("armed", "listening")
    ok, _ = sub.execute({"id": "a2", "type": "interaction.await"}, {})
    assert ok
    assert sub.is_done({"id": "a2", "type": "interaction.await"}) is None
    eng.cancel()
    assert sub.is_done({"id": "a2", "type": "interaction.await"})
    assert sub.cond_ctx()["interaction_result"] == "cancelled"


def test_scene_exit_cancels_session():
    from runtime.subsystems import InteractionSubsystem
    eng, _, _ = _mk()
    sub = InteractionSubsystem(_director_ctx(eng))
    sub.execute({"id": "a1", "type": "interaction.arm"}, {})
    sub.cancel({"id": "a1", "type": "interaction.arm"})
    assert eng.state == "cancelled"


def test_safe_state_cancels_session():
    from runtime.subsystems import InteractionSubsystem
    eng, _, _ = _mk()
    sub = InteractionSubsystem(_director_ctx(eng))
    sub.execute({"id": "a1", "type": "interaction.arm"}, {})
    sub.safe_state()
    assert eng.state == "cancelled"


def test_cond_ctx_fields_exposed():
    from runtime.subsystems import InteractionSubsystem
    eng, _, _ = _mk()
    sub = InteractionSubsystem(_director_ctx(eng))
    ctx = sub.cond_ctx()
    assert ctx["interaction_state"] in \
        ("idle", "armed", "listening")


def test_contract_accepts_interaction_cues():
    from shared.experience_contract import (CUE_TYPES, EVENT_TYPES,
                                            RESOURCE_BY_CUE)
    assert set(CUE_TYPES["interaction"]) == {"arm", "await", "cancel"}
    for e in ("interaction.response_complete", "interaction.timeout",
              "interaction.armed", "interaction.cancelled",
              "interaction.error"):
        assert e in EVENT_TYPES
    assert RESOURCE_BY_CUE["interaction.await"] == "microphone"


# ---------------------------------------------------------------------
# v0.7.2 — live commissioning defects & instrumentation
# ---------------------------------------------------------------------

class TestCommissioningV072:
    def test_margin_mapping_sensitivity(self):
        """Commissioned geometry: ambient -41.5, TV -34, speech -29.
        60% must catch speech (-32.3 threshold) and reject TV."""
        p = SimulatedMicProvider({"sensitivity": 60,
                                  "ambient_dbfs": -41.5})
        assert p.derived_margin_db() == pytest.approx(9.2, abs=0.01)
        assert p.threshold_dbfs() == pytest.approx(-32.3, abs=0.01)
        assert p._is_speaking(-29.0) is True     # guest speech
        assert p._is_speaking(-34.0) is False    # TV background

    def test_higher_sensitivity_lower_margin(self):
        p = SimulatedMicProvider({})
        p.sensitivity = 20
        m_low = p.derived_margin_db()
        p.sensitivity = 90
        m_high = p.derived_margin_db()
        assert m_low > m_high
        assert SimulatedMicProvider(
            {"sensitivity": 100}).derived_margin_db() == pytest.approx(2.0)

    def test_margin_db_explicit_override(self):
        p = SimulatedMicProvider({"sensitivity": 60,
                                  "ambient_dbfs": -41.5,
                                  "margin_db": 4.0})
        st = p.status()
        assert p.threshold_dbfs() == pytest.approx(-37.5)
        assert st["margin_db"] == pytest.approx(4.0)
        assert st["margin_source"] == "explicit"

    def test_update_config_margin_db_and_readback(self):
        events = []
        e, events, _t = _mk({"sensitivity": 60, "ambient_dbfs": -41.5})
        r = e.update_config({"margin_db": 11.0})
        assert e.provider.margin_db == pytest.approx(11.0)
        assert r["readback"]["threshold_dbfs"] == pytest.approx(-30.5)
        assert r["readback"]["margin_db"] == pytest.approx(11.0)
        # clearing the override restores sensitivity-derived margin
        r2 = e.update_config({"margin_db": None})
        assert e.provider.margin_db is None
        assert r2["readback"]["margin_db"] == pytest.approx(9.2)

    def test_sensitivity_change_moves_threshold_immediately(self):
        events = []
        e, events, _t = _mk({"sensitivity": 30, "ambient_dbfs": -41.5})
        t0 = e.provider.threshold_dbfs()
        r = e.update_config({"sensitivity": 80})
        t1 = e.provider.threshold_dbfs()
        assert t1 < t0
        assert r["readback"]["threshold_dbfs"] == pytest.approx(t1)

    def test_margin_db_bounds_validation(self):
        clean, errors = validate_interaction_config({"margin_db": 50})
        assert any("margin_db" in er for er in errors)
        assert clean["margin_db"] is None
        clean, _ = validate_interaction_config({"margin_db": "abc"})
        assert clean["margin_db"] is None
        clean, _ = validate_interaction_config({"margin_db": 7.5})
        assert clean["margin_db"] == pytest.approx(7.5)

    def test_capture_status_honest_when_stream_dead(self):
        p = ArecordMicProvider({})
        p._open = True
        p._connected = False                 # reader exited (defunct arecord)
        assert p.capturing() is False
        st = p.status()
        assert st["capturing"] is False      # never "healthy" while dead
        p._connected = True
        p._proc = None
        assert p.capturing() is False        # no live subprocess
        class P:                             # live proc but stalled frames
            def poll(self): return None
        p._proc = P()
        p._last_capture = time.time() - 10
        assert p.capturing() is False
        p._last_capture = time.time()
        assert p.capturing() is True

    def test_level_history_rolling(self):
        p = SimulatedMicProvider({})
        for i in range(10):
            p._emit_level(-50.0 + i)
        hist = p.status()["level_history"]
        assert len(hist) == 10
        assert hist[-1][1] == pytest.approx(-41.0)
        assert p.status()["peak_dbfs"] == pytest.approx(-41.0)
        for i in range(700):
            p._emit_level(-55.0)
        assert len(p._history) == 600        # bounded 30 s window

    def test_arecord_parse_stable_plug_ids(self, monkeypatch):
        import subprocess as sp
        monkeypatch.setattr("runtime.interaction.providers.shutil.which",
                            lambda c: "/usr/bin/arecord")
        sample = (
            "**** List of CAPTURE Hardware Devices ****\n"
            "card 1: Device_1 [USB Audio Device], device 0: USB Audio"
            " [USB Audio]\n"
            "  Subdevices: 1/1\n"
            "card 0: Headphones [bcm2835 Headphones], device 0: bcm2835"
            " [bcm2835]\n"
        )
        monkeypatch.setattr(sp, "run",
            lambda *a, **k: SimpleNamespace(stdout=sample))
        devs = arecord_devices()
        assert devs[0]["id"] == "plughw:CARD=Device_1,DEV=0"
        assert devs[0]["hw_id"] == "hw:1,0"
        assert devs[1]["id"] == "plughw:CARD=Headphones,DEV=0"
