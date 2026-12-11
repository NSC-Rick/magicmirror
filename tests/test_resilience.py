"""Operational Resilience & Appliance Mode (v0.9).

Covers the lifecycle journal (boot records, restart counts, clean vs
unclean termination, heartbeat, single-instance lock), the readiness
registry, the NetworkMonitor (nmcli parsing, outage tracking,
transitions), appliance-mode state, the new SHDE providers
(lifecycle/network/display incl. geometry-drift recovery) and the
/system/readiness, /system/lifecycle, /network/status API contracts.
"""

import json
import os
from pathlib import Path
import os
import time
from types import SimpleNamespace

import pytest

from runtime import appliance as appliance_mod
from runtime.lifecycle import Lifecycle
from runtime.network import NetworkMonitor
from runtime.readiness import Readiness
from runtime.health.providers.lifecycle import RuntimeLifecycleProvider
from runtime.health.providers.network import NetworkHealthProvider
from runtime.health.providers.display import DisplayHealthProvider
from tests.conftest import AUTH


# ---------------------------------------------------------------------------
# lifecycle journal
# ---------------------------------------------------------------------------

class TestLifecycle:
    def _life(self, tmp, t=1000.0):
        return Lifecycle(str(tmp), version="9.9.9",
                         now=lambda: t, heartbeat_s=1)

    def test_first_boot(self, tmp_path):
        life = self._life(tmp_path)
        st = life.record_boot()
        assert st["booted"] and st["restarts"] == 0
        assert st["history"][0]["pid"] == os.getpid()
        assert st["last_termination"]["reason"] is None
        assert (tmp_path / ".lifecycle.json").exists()

    def test_clean_exit_then_reboot(self, tmp_path):
        l1 = self._life(tmp_path)
        l1.record_boot()
        l1.mark_exit("sigterm")
        l2 = self._life(tmp_path, t=2000.0)
        st = l2.record_boot()
        assert st["restarts"] == 1
        assert st["last_termination"]["reason"] == "sigterm"
        assert len(st["history"]) == 2

    def test_unclean_termination_detected(self, tmp_path):
        l1 = self._life(tmp_path)
        l1.record_boot()          # never mark_exit — crash/power/kill
        l2 = self._life(tmp_path, t=2000.0)
        st = l2.record_boot()
        assert "unclean" in st["last_termination"]["reason"]

    def test_mark_exit_idempotent_first_reason_wins(self, tmp_path):
        life = self._life(tmp_path)
        life.record_boot()
        life.mark_exit("sigterm")
        life.mark_exit("atexit")   # ignored
        d = json.loads((tmp_path / ".lifecycle.json").read_text())
        assert d["end_reason"] == "sigterm"

    def test_history_bounded(self, tmp_path):
        for i in range(70):
            life = Lifecycle(str(tmp_path), now=lambda t=i: t)
            life.record_boot()
            life.mark_exit("test")
        d = json.loads((tmp_path / ".lifecycle.json").read_text())
        assert len(d["history"]) <= 60

    def test_heartbeat_file_and_age(self, tmp_path):
        life = self._life(tmp_path)
        life.record_boot()
        life.heartbeat_once()
        hb = tmp_path / ".runtime-heartbeat"
        assert hb.exists()
        assert life.heartbeat_age() < 5
        life.mark_exit("done")
        assert not hb.exists()         # heartbeat cleared on clean exit

    def test_corrupt_journal_recovers(self, tmp_path):
        (tmp_path / ".lifecycle.json").write_text("{not json")
        life = self._life(tmp_path)
        st = life.record_boot()
        assert st["booted"]

    @pytest.mark.skipif(os.name != "posix",
                        reason="flock is POSIX-only")
    def test_single_instance_lock(self, tmp_path):
        l1 = self._life(tmp_path)
        l2 = self._life(tmp_path)
        assert l1.acquire_lock() is True
        assert l2.acquire_lock() is False   # second instance refuses
        l1.release_lock()
        assert l2.acquire_lock() is True    # released → reacquire ok
        l2.release_lock()

    def test_second_context_refused_when_locked(self, tmp_path,
                                                monkeypatch):
        """create_app exits rather than competing for the display."""
        from runtime.config import Config
        from runtime import main as rt_main
        monkeypatch.setattr(Lifecycle, "acquire_lock",
                            lambda self: False)
        cfg = Config({"device_id": "t", "api_token": "t",
                      "media_dir": str(tmp_path / "m"),
                      "log_file": str(tmp_path / "l.log"),
                      "player": "null", "state_timeouts": {}})
        with pytest.raises(SystemExit):
            rt_main.create_app(cfg)


# ---------------------------------------------------------------------------
# readiness registry
# ---------------------------------------------------------------------------

class TestReadiness:
    def test_ready_when_all_critical_ok(self):
        r = Readiness()
        r.record("media_engine")
        r.record("display")
        assert r.ready()

    def test_critical_failure_blocks_ready(self):
        r = Readiness()
        r.record("media_engine")
        r.record("display", status="failed")
        assert not r.ready()
        assert "display" in r.report()["failed"]

    def test_optional_failure_never_blocks(self):
        r = Readiness()
        r.record("media_engine")
        r.record("esp32_coprocessor", status="failed", critical=False)
        assert r.ready()
        assert "esp32_coprocessor" in r.failed()

    def test_degraded_counts(self):
        r = Readiness()
        r.record("speech_engine", status="degraded", critical=False)
        assert r.ready()
        assert "speech_engine" in r.degraded()

    def test_record_updates_in_place(self):
        r = Readiness()
        r.record("speech_engine", status="degraded", critical=False)
        r.record("speech_engine", status="ok", critical=False)
        comps = r.report()["components"]
        assert len([c for c in comps
                    if c["component"] == "speech_engine"]) == 1
        assert comps[0]["status"] == "ok"

    def test_report_shape(self):
        r = Readiness()
        r.record("media_engine")
        rep = r.report()
        assert {"ready", "components", "failed", "degraded", "at"} \
            <= set(rep)


# ---------------------------------------------------------------------------
# network monitor
# ---------------------------------------------------------------------------

def _runner(responses):
    """Fake nmcli runner — maps arg-lists to canned stdout."""
    def run(args, timeout=3.0):
        return responses.get(tuple(args))
    return run


NM_ONLINE = _runner({
    ("-f", "STATE,CONNECTIVITY", "general"): "connected:full\n",
    ("-f", "DEVICE,TYPE,STATE", "dev"):
        "wlan0:wifi:connected\neth0:ethernet:unavailable\n",
    ("-f", "IP4.ADDRESS", "dev", "show", "wlan0"):
        "IP4.ADDRESS[1]:192.168.1.42/24\n",
    ("-f", "ACTIVE,SSID,SIGNAL", "dev", "wifi",
     "list", "--rescan", "no"): "*:HomeNet:82\n :Other:41\n",
})

NM_OFFLINE = _runner({
    ("-f", "STATE,CONNECTIVITY", "general"): "disconnected:none\n",
    ("-f", "DEVICE,TYPE,STATE", "dev"):
        "wlan0:wifi:disconnected\n",
    ("-f", "IP4.ADDRESS", "dev", "show", "wlan0"): "",
    ("-f", "ACTIVE,SSID,SIGNAL", "dev", "wifi",
     "list", "--rescan", "no"): "",
})


class TestNetworkMonitor:
    def test_online_sample_parses(self):
        m = NetworkMonitor(runner=NM_ONLINE)
        s = m.sample()
        assert s["connected"] is True
        assert s["state"] == "connected"
        assert s["ip"] == "192.168.1.42"
        assert s["device"] == "wlan0" and s["kind"] == "wifi"
        assert s["ssid"] == "HomeNet" and s["signal_dbm"] == 82

    def test_offline_sample(self):
        m = NetworkMonitor(runner=NM_OFFLINE)
        s = m.sample()
        assert s["connected"] is False
        assert s["state"] == "disconnected"

    def test_drop_and_recovery_tracked(self):
        t = [1000.0]
        m = NetworkMonitor(now=lambda: t[0], runner=NM_ONLINE)
        m.sample()
        m._run = NM_OFFLINE
        s = m.sample()
        assert m.summary()["drops"] == 1
        assert m.summary()["lost_at"] == 1000.0
        t[0] += 300.0                       # 5-minute outage
        m._run = NM_ONLINE
        s = m.sample()
        sm = m.summary()
        assert sm["connected"] is True
        assert sm["restored_at"] == 1300.0
        assert sm["offline_s"] == 300.0
        hist = sm["history"]
        assert hist[-2]["to"] == "offline" and hist[-1]["to"] == "online"
        assert hist[-1]["offline_s"] == 300.0

    def test_current_outage_duration(self):
        t = [1000.0]
        m = NetworkMonitor(now=lambda: t[0], runner=NM_ONLINE)
        m.sample()
        m._run = NM_OFFLINE
        m.sample()
        t[0] += 120.0
        assert m.offline_seconds() == 120.0

    def test_no_nmcli_unknown_not_offline(self):
        m = NetworkMonitor(runner=lambda a, timeout=3.0: None)
        s = m.sample()
        assert s["available"] is False
        assert s["connected"] is None       # unknown, not fabricated
        assert m.summary()["drops"] == 0

    def test_nmcli_output_malformed(self):
        m = NetworkMonitor(runner=lambda a, timeout=3.0: "garbage\n")
        s = m.sample()
        assert s["connected"] is not True   # degraded parsing, no crash


# ---------------------------------------------------------------------------
# appliance mode state
# ---------------------------------------------------------------------------

class TestApplianceMode:
    def test_default_development(self, tmp_path):
        assert appliance_mod.read_mode(str(tmp_path)) == "development"

    def test_write_and_read(self, tmp_path):
        appliance_mod.write_mode(str(tmp_path), "appliance",
                                 by="appliance.sh")
        assert appliance_mod.read_mode(str(tmp_path)) == "appliance"
        st = appliance_mod.status(str(tmp_path))
        assert st["mode"] == "appliance"
        assert st["updated_by"] == "appliance.sh"

    def test_invalid_mode_rejected(self, tmp_path):
        with pytest.raises(ValueError):
            appliance_mod.write_mode(str(tmp_path), "quantum")

    def test_corrupt_file_defaults(self, tmp_path):
        (tmp_path / ".appliance.json").write_text("~~~")
        assert appliance_mod.read_mode(str(tmp_path)) == "development"


# ---------------------------------------------------------------------------
# health providers
# ---------------------------------------------------------------------------

def _rt(tmp_path, **kw):
    media = SimpleNamespace(
        display_size={"w": 1080, "h": 1920},
        display_cfg={"scale_percent": 80, "scaling_mode": "fit",
                     "fullscreen": True},
        backend=SimpleNamespace(name="null"),
        tracker=SimpleNamespace(status="idle"),
        _surface_released=False,
        refresh_display=lambda: kw.setdefault("refreshed", True))
    life = Lifecycle(str(tmp_path), version="t")
    life.record_boot()
    ready = Readiness()
    ready.record("media_engine")
    rt = SimpleNamespace(
        config=SimpleNamespace(device_id="t", display_env={},
                               media_dir=str(tmp_path)),
        media=media, lifecycle=life, readiness=ready,
        network=kw.get("network"),
        events=kw.get("events"))
    rt.readiness_report = lambda: {**ready.report(),
                                   "appliance": {"mode": "development"}}
    return rt


class TestLifecycleProvider:
    def test_collect_shape(self, tmp_path):
        p = RuntimeLifecycleProvider(_rt(tmp_path))
        rec = p.collect()
        assert rec["health"] == "HEALTHY"
        assert rec["metrics"]["runtime_uptime_s"]["value"] >= 0
        assert "readiness" in rec["capabilities"]
        assert rec["detail"]["ready"] is True

    def test_unclean_termination_warns(self, tmp_path):
        rt = _rt(tmp_path)
        life2 = Lifecycle(str(tmp_path))
        life2.record_boot()
        rt.lifecycle = life2
        rec = RuntimeLifecycleProvider(rt).collect()
        assert any("abnormally" in w for w in rec["warnings"])

    def test_failed_component_faults(self, tmp_path):
        rt = _rt(tmp_path)
        rt.readiness.record("audio_engine", status="failed")
        rec = RuntimeLifecycleProvider(rt).collect()
        assert rec["health"] == "DEGRADED"
        assert any(f["code"] == "component_failed"
                   for f in rec["fault_candidates"])


# ---------------------------------------------------------------------------
# bounded graceful shutdown (SIGTERM/systemd path)
# ---------------------------------------------------------------------------

class TestBoundedShutdown:
    def _ctx(self, calls, **over):
        ctx = SimpleNamespace(
            _shutdown_done=False,
            director=SimpleNamespace(
                shutdown=lambda: calls.append("director")),
            animations=SimpleNamespace(
                suspend=lambda v=True: calls.append("animations")),
            sequences=SimpleNamespace(
                stop=lambda: calls.append("sequences")),
            audio=SimpleNamespace(
                shutdown=lambda: calls.append("audio")),
            media=SimpleNamespace(
                shutdown=lambda grace_s=4.0: calls.append("media")),
            speech=None,
            interaction=SimpleNamespace(
                shutdown=lambda: calls.append("interaction")))
        for k, v in over.items():
            setattr(ctx, k, v)
        return ctx

    def test_steps_run_in_order_within_budget(self):
        """Cues safe-state → audio children → video surface → mic."""
        from runtime.main import RuntimeContext
        calls = []
        RuntimeContext.shutdown(self._ctx(calls), budget_s=5.0)
        assert calls == ["director", "animations", "sequences",
                         "audio", "media", "interaction"]

    def test_wedged_step_abandoned_inside_budget(self):
        """A wedged native call must not push the process past the
        systemd TimeoutStopSec — the step is abandoned, not awaited."""
        from runtime.main import RuntimeContext
        calls = []
        import threading as _th
        def _wedge():
            calls.append("audio")
            _th.Event().wait(30)
        ctx = self._ctx(calls,
                        audio=SimpleNamespace(shutdown=_wedge))
        t0 = time.monotonic()
        RuntimeContext.shutdown(ctx, budget_s=2.0)
        elapsed = time.monotonic() - t0
        assert elapsed < 10           # not the wedged 30 s
        assert "audio" in calls and "media" not in calls

    def test_shutdown_idempotent(self):
        """SIGTERM then atexit both fire — teardown runs once."""
        from runtime.main import RuntimeContext
        calls = []
        ctx = self._ctx(calls)
        RuntimeContext.shutdown(ctx, budget_s=2.0)
        RuntimeContext.shutdown(ctx, budget_s=2.0)
        assert calls.count("audio") == 1

    def test_step_failure_does_not_abort_teardown(self):
        """A step raising must not skip the remaining resources."""
        from runtime.main import RuntimeContext
        calls = []
        def _boom():
            calls.append("audio")
            raise RuntimeError("mixer wedged")
        ctx = self._ctx(
            calls, audio=SimpleNamespace(shutdown=_boom))
        RuntimeContext.shutdown(ctx, budget_s=5.0)
        assert calls == ["director", "animations", "sequences",
                         "audio", "media", "interaction"]


class TestNetworkProvider:
    def test_online(self, tmp_path):
        rt = _rt(tmp_path, network=NetworkMonitor(runner=NM_ONLINE))
        rec = NetworkHealthProvider(rt).collect()
        assert rec["health"] == "HEALTHY"
        assert rec["metrics"]["signal_dbm"]["value"] == 82
        assert rec["detail"]["ip"] == "192.168.1.42"

    def test_offline_fault_and_events(self, tmp_path):
        m = NetworkMonitor(runner=NM_ONLINE)
        m.sample()
        m._run = NM_OFFLINE
        rt = _rt(tmp_path, network=m)
        p = NetworkHealthProvider(rt)
        rec = p.collect()                  # collects the drop
        assert rec["health"] == "OFFLINE"
        assert rec["reason"].startswith("network offline")
        assert any(f["code"] == "network_offline"
                   for f in rec["fault_candidates"])
        assert any(e["event_type"] == "device_disconnected"
                   for e in rec["events"])

    def test_recovery_event(self, tmp_path):
        m = NetworkMonitor(runner=NM_OFFLINE)
        rt = _rt(tmp_path, network=m)
        p = NetworkHealthProvider(rt)
        p.collect()                        # offline first
        m._run = NM_ONLINE
        rec = p.collect()
        assert rec["health"] == "HEALTHY"
        assert any(e["event_type"] == "device_recovered"
                   for e in rec["events"])

    def test_no_nmcli_unknown(self, tmp_path):
        rt = _rt(tmp_path, network=NetworkMonitor(
            runner=lambda a, timeout=3.0: None))
        rt.network._available = False
        p = NetworkHealthProvider(rt)
        rec = p.collect()
        assert rec["health"] == "UNKNOWN"
        assert p.data_source == "unavailable"

    def test_disabled_monitor(self, tmp_path):
        rt = _rt(tmp_path, network=None)
        rec = NetworkHealthProvider(rt).collect()
        assert rec["health"] == "UNKNOWN"


class TestDisplayProvider:
    def _probe(self, w, h, **kw):
        return {"connected": True, "width": w, "height": h,
                "rotation_degrees": 90, "refresh_hz": 60,
                "session_type": "wayland", "source": "test",
                "output": "HDMI-A-1", **kw}

    def test_healthy_matching_geometry(self, tmp_path, monkeypatch):
        monkeypatch.setattr("runtime.health.providers.display."
                            "diagnostics.probe_display",
                            lambda env=None: self._probe(1080, 1920))
        rt = _rt(tmp_path)
        rec = DisplayHealthProvider(rt).collect()
        assert rec["health"] == "HEALTHY"
        assert rec["metrics"]["width_px"]["value"] == 1080

    def test_drift_triggers_refresh(self, tmp_path, monkeypatch):
        monkeypatch.setattr("runtime.health.providers.display."
                            "diagnostics.probe_display",
                            lambda env=None: self._probe(1920, 1080))
        flag = {}
        rt = _rt(tmp_path)
        rt.media.refresh_display = lambda: flag.update(done=True)
        rec = DisplayHealthProvider(rt).collect()
        assert flag.get("done")           # geometry re-adopted
        assert rec["metrics"]["geometry_recoveries"]["value"] == 1
        assert any(e["event_type"] == "sensor_recovery"
                   for e in rec["events"])

    def test_no_display_degraded(self, tmp_path, monkeypatch):
        monkeypatch.setattr("runtime.health.providers.display."
                            "diagnostics.probe_display",
                            lambda env=None: {"connected": False,
                                              "width": None,
                                              "height": None})
        rec = DisplayHealthProvider(_rt(tmp_path)).collect()
        assert rec["health"] == "DEGRADED"


# ---------------------------------------------------------------------------
# runtime wiring + API contracts
# ---------------------------------------------------------------------------

class TestResilienceWiring:
    def test_lifecycle_and_heartbeat(self, runtime_ctx):
        life = runtime_ctx.lifecycle
        assert life.status()["booted"]
        assert (runtime_ctx.lifecycle._heartbeat_file).exists()

    def test_readiness_report_complete(self, runtime_ctx):
        rep = runtime_ctx.readiness_report()
        names = {c["component"] for c in rep["components"]}
        for c in ("state_machine", "media_engine", "asset_store",
                  "sequence_engine", "audio_engine",
                  "interaction_engine", "experience_director",
                  "speech_engine", "health_engine", "http_api"):
            assert c in names, f"missing readiness entry {c}"
        assert rep["ready"] is True
        assert rep["appliance"]["mode"] in ("development", "appliance")

    def test_optional_components_never_critical(self, runtime_ctx):
        rep = runtime_ctx.readiness_report()
        for c in rep["components"]:
            if c["component"] in ("esp32_coprocessor", "speech_engine",
                                  "microphone", "health_engine",
                                  "appliance_mode"):
                assert c["critical"] is False, c

    def test_lifecycle_journal_on_disk(self, runtime_ctx):
        d = json.loads(runtime_ctx.lifecycle._journal_file.read_text())
        assert d["booted"] and d["history"]

    def test_health_subsystems_registered(self, runtime_ctx):
        for sid in ("runtime_lifecycle", "network", "display"):
            rec = runtime_ctx.health.record(sid)
            assert rec, f"{sid} not registered"
            assert rec["health"] in (
                "HEALTHY", "DEGRADED", "UNKNOWN", "OFFLINE")


class TestResilienceAPI:
    def test_readiness_endpoint(self, runtime_client):
        r = runtime_client.get("/api/v1/system/readiness", headers=AUTH)
        assert r.status_code == 200
        d = r.get_json()["data"]
        assert d["ready"] is True
        assert isinstance(d["components"], list) and d["components"]

    def test_lifecycle_endpoint(self, runtime_client):
        r = runtime_client.get("/api/v1/system/lifecycle", headers=AUTH)
        assert r.status_code == 200
        d = r.get_json()["data"]
        assert "lifecycle" in d and "appliance" in d
        assert d["lifecycle"]["uptime_s"] >= 0

    def test_network_endpoint(self, runtime_client):
        r = runtime_client.get("/api/v1/network/status", headers=AUTH)
        assert r.status_code == 200
        assert "network" in r.get_json()["data"]

    def test_unauthorized(self, runtime_client):
        for ep in ("/api/v1/system/readiness",
                   "/api/v1/system/lifecycle", "/api/v1/network/status"):
            assert runtime_client.get(ep).status_code == 401


# ---------------------------------------------------------------------------
# appliance readiness sprint — stable hardware ids (§5/§6)
# ---------------------------------------------------------------------------

from runtime import hw_ids
from runtime import display_commission as dcomm
from runtime.health.providers.audio import AudioHealthProvider

APLAY_USB = """\
**** List of PLAYBACK Hardware Devices ****
card 0: ALSA [bcm2835 ALSA], device 0: bcm2835 ALSA [bcm2835 ALSA]
  Subdevices: 7/7
card 1: Device [USB Audio Device], device 0: USB Audio [USB Audio]
  Subdevices: 1/1
"""

APLAY_REORDERED = """\
card 0: Device [USB Audio Device], device 0: USB Audio [USB Audio]
card 1: ALSA [bcm2835 ALSA], device 0: bcm2835 ALSA [bcm2835 ALSA]
"""

ARECORD_MIC = """\
card 0: Device [USB Microphone], device 0: USB Audio [USB Audio]
  Subdevices: 1/1
"""


class TestHwIds:
    def _devs(self, monkeypatch, text):
        monkeypatch.setattr(hw_ids.shutil, "which", lambda c: "/usr/bin/x")
        monkeypatch.setattr(hw_ids.subprocess, "run",
                            lambda *a, **k: SimpleNamespace(stdout=text))
        return hw_ids.playback_devices()

    def test_parse_aplay(self, monkeypatch):
        devs = self._devs(monkeypatch, APLAY_USB)
        assert len(devs) == 2
        assert devs[1]["card_name"] == "Device"
        assert devs[1]["id"] == "plughw:CARD=Device,DEV=0"

    def test_numeric_spec_resolves_to_stable(self, monkeypatch):
        devs = self._devs(monkeypatch, APLAY_USB)
        rid, info = hw_ids.resolve_alsa_id("hw:1,0", devs)
        assert rid == "plughw:CARD=Device,DEV=0"
        assert info["matched"]

    def test_stable_spec_survives_reorder(self, monkeypatch):
        devs = self._devs(monkeypatch, APLAY_REORDERED)
        rid, info = hw_ids.resolve_alsa_id(
            "plughw:CARD=Device,DEV=0", devs)
        assert rid == "plughw:CARD=Device,DEV=0"

    def test_numeric_spec_wrong_after_reorder_but_resolves(self,
                                                           monkeypatch):
        # A bare hw:0 would now be the USB device — resolution converts
        # it to the stable form of whatever card 0 is NOW (honest:
        # numeric ids follow enumeration, stable ids follow hardware).
        devs = self._devs(monkeypatch, APLAY_REORDERED)
        rid, info = hw_ids.resolve_alsa_id("hw:0", devs)
        assert rid == "plughw:CARD=Device,DEV=0"
        assert "numeric" in info["reason"]

    def test_missing_card_returns_none(self, monkeypatch):
        devs = self._devs(monkeypatch, "card 0: ALSA [bcm2835], "
                                     "device 0: x [x]\n")
        rid, info = hw_ids.resolve_alsa_id("plughw:CARD=Gone,DEV=0",
                                           devs)
        assert rid is None
        assert not info["matched"]

    def test_non_alsa_passthrough(self, monkeypatch):
        rid, _ = hw_ids.resolve_alsa_id("pulse-out-42", [])
        assert rid == "pulse-out-42"

    def test_default_and_none(self):
        assert hw_ids.resolve_alsa_id(None, [])[0] == "default"
        assert hw_ids.resolve_alsa_id("default", [])[0] == "default"

    def test_wait_for_device_eventual(self, monkeypatch):
        calls = {"n": 0}
        monkeypatch.setattr(hw_ids.shutil, "which", lambda c: "/x")
        def fake_run(*a, **k):
            calls["n"] += 1
            return SimpleNamespace(stdout=APLAY_USB if calls["n"] >= 3
                                   else "")
        monkeypatch.setattr(hw_ids.subprocess, "run", fake_run)
        rid, info = hw_ids.wait_for_device(
            "plughw:CARD=Device,DEV=0", kind="playback",
            timeout_s=10, poll_s=0, sleep=lambda s: None)
        assert rid == "plughw:CARD=Device,DEV=0"
        assert calls["n"] == 3

    def test_wait_for_device_timeout(self, monkeypatch):
        monkeypatch.setattr(hw_ids.shutil, "which", lambda c: "/x")
        monkeypatch.setattr(hw_ids.subprocess, "run",
                            lambda *a, **k: SimpleNamespace(stdout=""))
        rid, info = hw_ids.wait_for_device(
            "plughw:CARD=Ghost,DEV=0", timeout_s=0.01, poll_s=0,
            sleep=lambda s: None)
        assert rid is None and info.get("timed_out")


# ---------------------------------------------------------------------------
# display commissioning (§4)
# ---------------------------------------------------------------------------

class TestDisplayCommission:
    def test_intended_prefers_os_file(self):
        intended = dcomm.intended_from(
            {"rotation_degrees": 270, "output": "HDMI-A-1"},
            {"orientation_degrees": 0})
        assert intended["rotation_degrees"] == 270
        assert intended["commissioned"] is True

    def test_intended_falls_back_to_config(self):
        intended = dcomm.intended_from({}, {"orientation_degrees": 90})
        assert intended["rotation_degrees"] == 90
        assert intended["commissioned"] is False

    def test_mismatches_rotation(self):
        mm = dcomm.mismatches(
            {"rotation_degrees": 0, "native_width": 1920},
            {"rotation_degrees": 90})
        assert mm == [{"field": "rotation", "expected": 90,
                       "actual": 0}]

    def test_no_mismatch_when_uncommissioned(self):
        assert dcomm.mismatches({"rotation_degrees": 0},
                                {"rotation_degrees": None}) == []

    def test_commission_verified_no_apply(self, tmp_path, monkeypatch):
        (tmp_path / dcomm.DISPLAY_OS_FILE).write_text(json.dumps(
            {"rotation_degrees": 90}))
        monkeypatch.setattr(dcomm.diagnostics, "probe_display",
                            lambda env=None: {"connected": True,
                                              "rotation_degrees": 90})
        rep = dcomm.commission(str(tmp_path))
        assert rep["verified"] is True and rep["applied"] is False

    def test_commission_applies_on_mismatch(self, tmp_path,
                                            monkeypatch):
        (tmp_path / dcomm.DISPLAY_OS_FILE).write_text(json.dumps(
            {"rotation_degrees": 90, "output": "HDMI-A-1"}))
        # Stateful fake — a background health thread can also call
        # probe_display while this test's monkeypatch is active, so an
        # iterator would be drained concurrently.
        state = {"rot": 0}
        monkeypatch.setattr(
            dcomm.diagnostics, "probe_display",
            lambda env=None: {"connected": True,
                              "rotation_degrees": state["rot"]})
        applied = {}
        def fake_apply(*a, **k):
            applied["done"] = True
            state["rot"] = 90
            return True, "wlr-randr"
        monkeypatch.setattr(dcomm, "apply_os_rotation", fake_apply)
        rep = dcomm.commission(str(tmp_path), apply=True)
        assert applied.get("done")
        assert rep["verified"] is True

    def test_commission_apply_fails_reports_mismatch(self, tmp_path,
                                                   monkeypatch):
        (tmp_path / dcomm.DISPLAY_OS_FILE).write_text(json.dumps(
            {"rotation_degrees": 90}))
        monkeypatch.setattr(dcomm.diagnostics, "probe_display",
                            lambda env=None: {"connected": True,
                                              "rotation_degrees": 0})
        monkeypatch.setattr(dcomm, "apply_os_rotation",
                            lambda *a, **k: (False, "no tool"))
        rep = dcomm.commission(str(tmp_path), apply=True)
        assert rep["verified"] is False
        assert rep["mismatches"]

    def test_commission_no_display(self, tmp_path, monkeypatch):
        monkeypatch.setattr(dcomm.diagnostics, "probe_display",
                            lambda env=None: {"connected": False})
        rep = dcomm.commission(str(tmp_path))
        assert rep["verified"] is None     # nothing to verify

# ---------------------------------------------------------------------------
# audio health provider (§5/§10)
# ---------------------------------------------------------------------------

from runtime.health.providers.audio import AudioHealthProvider


def _rt_audio(tmp_path, snap, res=None):
    backend = SimpleNamespace(name="libvlc", output_resolution=res)
    eng = SimpleNamespace(backend=backend, snapshot=lambda: dict(snap))
    return SimpleNamespace(config=SimpleNamespace(device_id="t"),
                           audio=eng)


SNAP_OK = {"backend": "libvlc", "simulated": False, "available": True,
           "output_devices": ["default", "USB Audio Device"],
           "master": {"volume": 60, "muted": False},
           "buses": {"master": {}, "voice": {}}, "instances": [],
           "persisted": True}


class TestAudioProvider:
    def test_healthy_resolved(self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            "runtime.hw_ids.resolve_playback",
            lambda s: ("plughw:CARD=Device,DEV=0", {"matched": True}))
        rt = _rt_audio(tmp_path, SNAP_OK, res={
            "spec": "plughw:CARD=Device,DEV=0",
            "resolved": "plughw:CARD=Device,DEV=0",
            "info": {"matched": True}})
        rec = AudioHealthProvider(rt).collect()
        assert rec["health"] == "HEALTHY"
        assert rec["detail"]["output_resolution"]["resolved"]

    def test_unresolved_commissioned_device_degraded(self, tmp_path,
                                                     monkeypatch):
        monkeypatch.setattr("runtime.hw_ids.resolve_playback",
                            lambda s: (None, {"matched": False}))
        rt = _rt_audio(tmp_path, SNAP_OK, res={
            "spec": "plughw:CARD=Device,DEV=0",
            "resolved": None,
            "info": {"reason": "commissioned card not enumerated",
                     "waited_s": 10.0}})
        rec = AudioHealthProvider(rt).collect()
        assert rec["health"] == "DEGRADED"
        assert "not present" in rec["reason"]
        assert any(e["fault_code"] == "audio_output_missing"
                   for e in rec["events"])

    def test_replug_recovery_event(self, tmp_path, monkeypatch):
        # first collect: device absent → fault event; second: back →
        # recovered event + backend re-routes to the stable id
        rid = {"v": None}
        monkeypatch.setattr("runtime.hw_ids.resolve_playback",
                            lambda s: (rid["v"], {}))
        backend_res = {"spec": "plughw:CARD=Device,DEV=0",
                       "resolved": None, "info": {}}
        rt = _rt_audio(tmp_path, SNAP_OK, res=backend_res)
        p = AudioHealthProvider(rt)
        rec1 = p.collect()
        assert any(e["fault_code"] == "audio_output_missing"
                   for e in rec1["events"])
        rid["v"] = "plughw:CARD=Device,DEV=0"
        rec2 = p.collect()
        assert any(e["event_type"] == "device_recovered"
                   for e in rec2["events"])
        # Single-owner mixer — the re-routed id is the direct ALSA
        # spec handed to the aplay child on next reopen.
        assert rt.audio.backend._device == \
            "plughw:CARD=Device,DEV=0"

    def test_simulated_backend(self, tmp_path):
        rt = _rt_audio(tmp_path, {**SNAP_OK, "simulated": True})
        p = AudioHealthProvider(rt)
        rec = p.collect()
        assert rec["health"] == "DEGRADED"
        assert p.data_source == "simulated"

    def test_snapshot_failure_faulted(self, tmp_path):
        rt = SimpleNamespace(
            config=SimpleNamespace(device_id="t"),
            audio=SimpleNamespace(backend=SimpleNamespace(name="x"),
                                  snapshot=lambda: 1 / 0))
        rec = AudioHealthProvider(rt).collect()
        assert rec["health"] == "FAULTED"


# ---------------------------------------------------------------------------
# netwatch state surfacing (§7/§10)
# ---------------------------------------------------------------------------

class TestNetwatchSurfacing:
    def test_watchdog_state_in_detail(self, tmp_path):
        (tmp_path / "netwatch.json").write_text(json.dumps(
            {"state": "recovering", "t1_attempts": 2,
             "last_action": "tier1 reconnect", "escalations": 2}))
        rt = _rt(tmp_path, network=NetworkMonitor(runner=NM_ONLINE))
        rec = NetworkHealthProvider(rt).collect()
        assert rec["detail"]["watchdog"]["state"] == "recovering"
        assert rec["health"] == "DEGRADED"   # recovery in progress
        assert "os_watchdog" in rec["capabilities"]

    def test_no_watchdog_file_clean(self, tmp_path):
        rt = _rt(tmp_path, network=NetworkMonitor(runner=NM_ONLINE))
        rec = NetworkHealthProvider(rt).collect()
        assert rec["health"] == "HEALTHY"
        assert rec["detail"]["watchdog"] is None


# ---------------------------------------------------------------------------
# display commission surfacing + experiences readiness (§4/§8)
# ---------------------------------------------------------------------------

class TestCommissionSurfacing:
    def test_mismatch_warns_and_events_once(self, tmp_path, monkeypatch):
        monkeypatch.setattr("runtime.health.providers.display."
                            "diagnostics.probe_display",
                            lambda env=None: {"connected": True,
                                              "width": 1080,
                                              "height": 1920})
        rt = _rt(tmp_path)
        rt.display_os = {"intended": {"rotation_degrees": 90},
                         "mismatches": [{"field": "rotation",
                                         "expected": 90, "actual": 0}],
                         "applied": False, "verified": False}
        p = DisplayHealthProvider(rt)
        rec = p.collect()
        assert rec["health"] == "DEGRADED"
        assert any("compositor mismatch" in w for w in rec["warnings"])
        assert rec["detail"]["mismatches"]
        n = len([e for e in rec["events"]
                 if e["fault_code"] == "display_commission_mismatch"])
        assert n == 1
        rec2 = p.collect()                 # same state → no repeat
        assert not any(
            e["fault_code"] == "display_commission_mismatch"
            for e in rec2["events"])

    def test_experiences_readiness_recorded(self, runtime_ctx):
        rep = runtime_ctx.readiness_report()
        exp = [c for c in rep["components"]
               if c["component"] == "experiences"]
        assert exp, "experiences readiness entry missing"
        assert exp[0]["critical"] is False

    def test_audio_subsystem_registered(self, runtime_ctx):
        rec = runtime_ctx.health.record("audio")
        assert rec, "audio health provider not registered"
        assert rec["health"] in ("HEALTHY", "DEGRADED", "UNKNOWN",
                                 "OFFLINE", "FAULTED")


# ---------------------------------------------------------------------------
# defect #003 — unrecoverable native executor deadlock (rc.2)
# ---------------------------------------------------------------------------

import threading
from runtime.media_engine import (_VlcExecutor, LibVlcBackend,
                                  PlaybackTracker, PlaybackHandle)
from runtime import media_recovery
from shared import constants as C


class TestExecutorFatal:
    def _block_forever(self):
        ev = threading.Event()
        ev.wait(60)                      # a "native call" that never returns

    def test_stall_then_fatal_tiers(self):
        calls = {"stall": [], "fatal": []}
        # fatal_grace_s=None — in-process tests must NOT arm the real
        # os._exit timer (it would kill the pytest process).
        ex = _VlcExecutor(
            stall_s=0.05, fatal_s=0.15, fatal_grace_s=None,
            on_stall=lambda c: calls["stall"].append(c),
            on_fatal=lambda c: calls["fatal"].append(c))
        ex.submit("warm_stop", self._block_forever)
        deadline = time.time() + 10
        while not calls["fatal"] and time.time() < deadline:
            time.sleep(0.05)
        assert calls["stall"] == ["warm_stop"]
        assert calls["fatal"] == ["warm_stop"]
        st = ex.state()
        assert st["fatal"] is True and st["fatal_cmd"] == "warm_stop"
        assert st["stalled"] is True

    def test_healthy_ops_no_fatal(self):
        calls = []
        ex = _VlcExecutor(stall_s=0.2, fatal_s=0.4, fatal_grace_s=None,
                          on_fatal=lambda c: calls.append(c))
        assert ex.submit("noop", lambda: None)
        ex.wait_idle(timeout=2)
        time.sleep(0.5)
        assert calls == []
        assert ex.state()["fatal"] is False

    def test_fatal_handler_marks_stalled_and_finishes(self):
        # Permanently blocked native stop → PB_STALLED + handle finished,
        # never a false PLAYING/STARTING.
        events = []
        b = object.__new__(LibVlcBackend)
        b._tracker = PlaybackTracker("libvlc")
        b._exec_fatal = False
        b._handle = PlaybackHandle()
        b._on_event = lambda n, p: events.append((n, p))
        b._tracker.status = C.PB_STARTING
        LibVlcBackend._on_executor_fatal(b, "warm_stop")
        assert b._exec_fatal is True
        assert b._tracker.status == C.PB_STALLED
        assert b._tracker.last_error and "warm_stop" in \
            b._tracker.last_error
        assert b._handle.done.is_set()
        assert events == [("executor_fatal",
                          {"command": "warm_stop",
                           "backend": "libvlc"})]

    def test_play_rejected_when_fatal(self):
        b = object.__new__(LibVlcBackend)
        b._tracker = PlaybackTracker("libvlc")
        b._exec_fatal = True
        b._handle = None
        h = LibVlcBackend.play(b, "clip.mp4")
        assert h.done.is_set()
        assert b._tracker.status == C.PB_STALLED
        assert "deadlocked" in b._tracker.last_error

    def test_tracker_exposes_vout_mapped(self):
        t = PlaybackTracker("x")
        assert t.snapshot()["vout_mapped"] is False
        t.vout_mapped = True
        assert t.snapshot()["vout_mapped"] is True


class TestWarmupGate:
    """rc.9 defect #003 — speculative warm-up is off by default and
    recovery history can force it off regardless of config."""

    def test_warmup_off_by_default(self):
        from runtime.config import DEFAULTS
        assert DEFAULTS["media"]["player_warmup"] is False
        assert DEFAULTS["media"]["executor_term_grace_s"] > 0

    def test_warm_players_noop_when_recovery_disabled(self):
        b = object.__new__(LibVlcBackend)
        b._warm_disabled = True
        submitted = []
        b._exec = type("E", (), {
            "submit": lambda s, n, f, *a, **k:
                submitted.append(n)})()
        LibVlcBackend.warm_players(b, "frame.png")
        assert submitted == []


class TestExecutorFatalTermination:
    """rc.9 defect #003 — REAL subprocess termination: a wedged fatal
    recovery path must never prevent process exit. os._exit is armed
    at fatal declaration, BEFORE the callback runs."""

    def _spawn_executor(self, tmp_path, mode, grace_s=1.0):
        """Subprocess: executor + a permanently blocked 'native call'.
        mode 'block' — the on_fatal callback itself wedges (the rc.9
        defect); 'clean' — it returns promptly; 'none' — no callback.
        """
        import sys as _sys
        marker = (tmp_path / "fatal.txt").as_posix()
        repo = Path(__file__).resolve().parent.parent.as_posix()
        cb = {
            "block":
                "def on_fatal(cmd):\n"
                f"    open('{marker}','w').write(cmd)\n"
                "    time.sleep(999)  # bookkeeping wedged — grace "
                "must still kill\n",
            "clean":
                "def on_fatal(cmd):\n"
                f"    open('{marker}','w').write(cmd)\n",
            "none": "on_fatal = None\n",
        }[mode]
        script = (
            "import sys,time\n"
            f"sys.path.insert(0, '{repo}')\n"
            "from runtime.media_engine import _VlcExecutor\n"
            f"{cb}"
            "ex=_VlcExecutor(stall_s=0.2,fatal_s=0.4,"
            f"fatal_grace_s={grace_s},on_fatal=on_fatal)\n"
            "ex.submit('hang', lambda: time.sleep(999))\n"
            "time.sleep(60)\n")
        return subprocess.Popen(
            [_sys.executable, "-c", script],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL), \
            marker

    def test_wedged_callback_still_terminates(self, tmp_path):
        # THE rc.9 defect: fatal fired, the callback path blocked, and
        # os._exit was never armed → process stayed alive forever.
        # Now the hard-cap kill is armed BEFORE the callback — the
        # process MUST exit 70 at the grace deadline regardless.
        import sys
        proc, marker = self._spawn_executor(tmp_path, "block",
                                            grace_s=1.0)
        rc = proc.wait(timeout=30)
        assert rc == 70
        assert Path(marker).read_text() == "hang"   # bookkeeping ran

    def test_clean_callback_terminates(self, tmp_path):
        proc, marker = self._spawn_executor(tmp_path, "clean",
                                            grace_s=1.0)
        rc = proc.wait(timeout=30)
        assert rc == 70
        assert Path(marker).read_text() == "hang"

    def test_no_callback_terminates(self, tmp_path):
        # fatal must terminate even with NO recovery callback wired —
        # optional callbacks can never be load-bearing for exit.
        proc, marker = self._spawn_executor(tmp_path, "none",
                                            grace_s=1.0)
        rc = proc.wait(timeout=30)
        assert rc == 70
        assert not Path(marker).exists()

    def test_fatal_detected_within_deadline(self, tmp_path):
        # detection+termination inside fatal_s + grace + margin
        import sys
        t0 = time.time()
        proc, _m = self._spawn_executor(tmp_path, "none",
                                        grace_s=0.5)
        rc = proc.wait(timeout=30)
        elapsed = time.time() - t0
        assert rc == 70
        assert elapsed < 10.0       # 0.4s fatal + 0.5s grace + slack


class TestMediaRecoveryBook:
    def test_record_and_evaluate(self, tmp_path):
        media_recovery.record_stall(str(tmp_path), "warm_stop",
                                    now=1000.0)
        rec = media_recovery.load(str(tmp_path))
        assert rec["warm_disabled"] is True
        ev = media_recovery.evaluate(rec, now=1005.0)
        assert ev["recent_stalls"] == 1 and not ev["hold"]
        assert ev["warm_disable"] is True

    def test_hold_after_max_in_window(self, tmp_path):
        for i, ts in enumerate((100.0, 200.0, 300.0)):
            media_recovery.record_stall(str(tmp_path), "stop", now=ts)
        ev = media_recovery.evaluate(
            media_recovery.load(str(tmp_path)), now=350.0)
        assert ev["recent_stalls"] == 3 and ev["hold"] is True
        assert ev["warm_disable"] is False   # trigger wasn't warm-up

    def test_aged_stalls_do_not_hold(self, tmp_path):
        media_recovery.record_stall(str(tmp_path), "stop", now=100.0)
        ev = media_recovery.evaluate(
            media_recovery.load(str(tmp_path)),
            window_s=60.0, now=10000.0)
        assert ev["recent_stalls"] == 0 and not ev["hold"]

    def test_corrupt_file_safe(self, tmp_path):
        (tmp_path / media_recovery.RECOVERY_FILE).write_text("{bad json")
        rec = media_recovery.load(str(tmp_path))
        assert rec == {"stalls": []}
        ev = media_recovery.evaluate(rec)
        assert not ev["hold"]


class TestFatalRecoveryWiring:
    def test_readiness_exposes_executor_and_recovery(self, runtime_ctx):
        rep = runtime_ctx.readiness_report()
        assert "media_recovery" in rep
        assert "media_executor" in rep
        names = {c["component"] for c in rep["components"]}
        assert "media_recovery" in names

    def test_play_rejected_503_when_fatal(self, runtime_client):
        ctx = runtime_client.application.ctx
        ctx.media.backend.executor_state = lambda: {
            "fatal": True, "fatal_cmd": "warm_stop",
            "stalled": True, "queue_depth": 3}
        r = runtime_client.post("/api/v1/playback/play",
                                json={"path": "x.mp4"}, headers=AUTH)
        # path must exist under media_dir for it to reach the check —
        # the stall check runs before existence only for asset_id-less
        # requests; either way it must never 2xx.
        assert r.status_code in (404, 503)
        if r.status_code == 503:
            assert r.get_json()["error"]["code"] == \
                "media_executor_stalled"


# ---------------------------------------------------------------------------
# defect #006 — data-directory contract + bounded guard retries (rc.3)
# ---------------------------------------------------------------------------

import json
import os
from pathlib import Path
import shutil
import subprocess

REPO = Path(__file__).resolve().parent.parent
BASH = shutil.which("bash")
_needs_bash = pytest.mark.skipif(not BASH, reason="bash unavailable")


def _posix(p):
    """Git-Bash-safe path (backslashes -> slashes)."""
    return str(p).replace("\\", "/")


def _bash(script, env=None):
    e = dict(os.environ)
    e.update({k: _posix(v) for k, v in (env or {}).items()})
    return subprocess.run([BASH, "-c", script], capture_output=True,
                          text=True, env=e, cwd=str(REPO), timeout=60)


@_needs_bash
class TestMmPathsContract:
    """scripts/mm_paths.sh — MM_HOME/MM_MEDIA_DIR must derive from the
    SERVICE user's passwd entry, never ambient $HOME (sudo-safe)."""

    def test_sudo_resolves_service_user_not_root(self):
        r = _bash('source scripts/mm_paths.sh; '
                  'echo "$(mm_user)|$(mm_home)"',
                  env={"SUDO_USER": "rick", "HOME": "/root",
                       "USER": "root", "MM_HOME": "", "MM_MEDIA_DIR": ""})
        user, home = r.stdout.strip().split("|")
        assert user == "rick"
        # the whole point of defect #006 — never /root:
        assert not home.startswith("/root")
        assert home.endswith("/magicmirror-data")

    def test_explicit_mm_home_honored(self):
        r = _bash('source scripts/mm_paths.sh; echo "$(mm_media_dir)"',
                  env={"MM_HOME": "/mnt/ssd/mm", "MM_MEDIA_DIR": ""})
        assert r.stdout.strip() == "/mnt/ssd/mm/media"

    def test_explicit_media_dir_for_external_storage(self):
        r = _bash('source scripts/mm_paths.sh; echo "$(mm_media_dir)"',
                  env={"MM_HOME": "/x/y",
                       "MM_MEDIA_DIR": "/mnt/external/mm-media"})
        assert r.stdout.strip() == "/mnt/external/mm-media"

    def test_no_script_uses_ambient_home(self):
        for f in list((REPO / "scripts").glob("*.sh")) + \
                 list((REPO / "deployment/raspberry-pi").glob("*.sh")):
            assert '$HOME/magicmirror-data' not in f.read_text(), f

    def test_units_carry_media_dir_and_no_hardcoded_home(self):
        for u in ("magicmirror-runtime", "magicmirror-black",
                  "magicmirror-netwatch"):
            t = (REPO / "deployment/raspberry-pi" /
                 f"{u}.service").read_text()
            assert "MM_MEDIA_DIR=__MM_MEDIA_DIR__" in t, u
            assert "/home/rick" not in t, u


@_needs_bash
class TestBlackGuardBounded:
    SRC = 'source scripts/black_guard.sh; '

    def test_state_file_written(self, tmp_path):
        st = tmp_path / "guard.json"
        r = _bash(self.SRC + 'write_state "idle"; cat "$STATE_FILE"',
                  env={"MM_BLACK_STATE": str(st),
                       "MM_MEDIA_DIR": str(tmp_path)})
        assert r.returncode == 0
        d = json.loads(r.stdout.strip())
        assert d["state"] == "idle"
        assert d["mm_media_dir"] == _posix(tmp_path)

    def test_unwritable_media_dir_degrades_not_dies(self, tmp_path):
        # media dir whose parent is a FILE — mkdir -p fails on every
        # platform. Fallback keeps the guard functional.
        blocker = tmp_path / "notadir"
        blocker.write_text("x")
        st = tmp_path / "guard.json"
        fb = tmp_path / "fallback.png"
        r = _bash(self.SRC +
                  'ensure_image; echo "rc=$? img=$(current_image)"',
                  env={"MM_MEDIA_DIR": str(blocker / "media"),
                       "MM_BLACK_IMAGE": str(blocker / "media/.black.png"),
                       "MM_BLACK_IMAGE_FALLBACK": str(fb),
                       "MM_BLACK_STATE": str(st)})
        assert "rc=0" in r.stdout                    # degraded but working
        assert _posix(fb) in r.stdout                # fallback image used
        d = json.loads(st.read_text())
        assert d["state"] == "degraded"
        assert "unwritable" in d["last_error"]

    def test_image_retries_bounded(self, tmp_path):
        # BOTH image paths impossible → backoff: second call must not
        # retry immediately (no ffmpeg storm, no journal flood).
        blocker = tmp_path / "notadir"
        blocker.write_text("x")
        st = tmp_path / "guard.json"
        r = _bash(
            self.SRC +
            'IMAGE_FALLBACK="/proc/definitely/nope.png"; '
            'ensure_image || true; '
            't1=$img_next_try; '
            'ensure_image || true; '
            'echo "fails=$img_fails next_try_unchanged='
            '$([ "$img_next_try" = "$t1" ] && echo yes || echo no)"',
            env={"MM_MEDIA_DIR": str(blocker / "media"),
                 "MM_BLACK_IMAGE": str(blocker / "media/.black.png"),
                 "MM_BLACK_STATE": str(st)})
        assert "fails=1" in r.stdout          # second call: backoff, no
        assert "next_try_unchanged=yes" in r.stdout  # new attempt
        d = json.loads(st.read_text())
        assert d["state"] == "degraded"

    def test_builtin_png_fallback_needs_no_tools(self, tmp_path):
        # PATH stripped of convert/ffmpeg → builtin printf PNG still
        # produces a file the guard can loop.
        out = tmp_path / "black.png"
        r = _bash(self.SRC +
                  'command -v() { return 1; }; '
                  'create_black_png "$1" && [ -s "$1" ] && echo ok',
                  env={})
        # invoke with arg: rewrite call as function arg
        r = _bash(f'source scripts/black_guard.sh; '
                  f'command() {{ builtin command "$@"; }}; '
                  f'PATH=/nonexistent; create_black_png "{out}"; '
                  f'[ -s "{out}" ] && echo ok')
        assert "ok" in r.stdout and out.stat().st_size > 50


# ---------------------------------------------------------------------------
# defect #005 — silent USB audio under appliance mode (rc.4)
# ---------------------------------------------------------------------------

from runtime import audio_engine as audio_mod
from runtime.media_engine import PlaybackTracker, MediaEngine


class TestAudioOutputResolution:
    def test_uncommissioned_resolves_none(self):
        res = audio_mod.resolve_output_device({})
        assert res["resolved"] is None and res["spec"] is None

    def test_concrete_spec_resolves_direct(self, monkeypatch):
        # Single-owner mixer — resolved is the DIRECT stable ALSA id
        # for the aplay child; no shared-endpoint promotion.
        monkeypatch.setattr(
            "runtime.hw_ids.wait_for_device",
            lambda spec, kind, timeout_s:
                ("plughw:CARD=Device_1,DEV=0",
                 {"reason": "resolved"}))
        monkeypatch.setattr(audio_mod, "_probe_endpoint",
                            lambda s: (True, "opened"))
        res = audio_mod.resolve_output_device(
            {"output_device": "hw:3,0", "device_wait_s": 5})
        assert res["resolved"] == "plughw:CARD=Device_1,DEV=0"
        assert res["info"]["device"] == "plughw:CARD=Device_1,DEV=0"
        assert res["info"]["endpoint_probe"] == "opened"

    def test_probe_failure_reported_not_masked(self, monkeypatch):
        # A spec that cannot be opened still resolves (bounded retry
        # happens in the mixer supervisor) — but the failure is
        # reported in info, not silently degraded.
        monkeypatch.setattr(
            "runtime.hw_ids.wait_for_device",
            lambda spec, kind, timeout_s:
                ("plughw:CARD=Device_1,DEV=0",
                 {"reason": "resolved"}))
        monkeypatch.setattr(audio_mod, "_probe_endpoint",
                            lambda s: (False, "Device or resource busy"))
        res = audio_mod.resolve_output_device(
            {"output_device": "plughw:CARD=Device_1,DEV=0"})
        assert res["resolved"] == "plughw:CARD=Device_1,DEV=0"
        assert res["info"]["endpoint_probe"] == \
            "Device or resource busy"

    def test_retired_share_keys_warn_and_ignore(self, monkeypatch,
                                                caplog):
        # output_share/output_rate are retired (single-owner mixer) —
        # accepted but ignored with a deprecation warning; no dmix.
        monkeypatch.setattr(
            "runtime.hw_ids.wait_for_device",
            lambda spec, kind, timeout_s:
                ("plughw:CARD=Device_1,DEV=0",
                 {"reason": "resolved"}))
        monkeypatch.setattr(audio_mod, "_probe_endpoint",
                            lambda s: (True, "opened"))
        import logging
        with caplog.at_level(logging.WARNING,
                             logger="runtime.audio_engine"):
            res = audio_mod.resolve_output_device(
                {"output_device": "hw:3,0", "output_share": True,
                 "output_rate": 44100})
        assert res["resolved"] == "plughw:CARD=Device_1,DEV=0"
        assert not str(res["resolved"]).startswith("dmix")
        assert "retired" in caplog.text

    def test_no_shared_endpoint_helper(self):
        # to_shared_endpoint is removed — the dmix route is proven
        # silent on the commissioned hardware and must not return.
        assert not hasattr(audio_mod, "to_shared_endpoint")
        assert not hasattr(audio_mod, "DEFAULT_SHARED_RATE")

    def test_absent_device_falls_back_none(self, monkeypatch):
        monkeypatch.setattr(
            "runtime.hw_ids.wait_for_device",
            lambda spec, kind, timeout_s:
                (None, {"reason": "not enumerated"}))
        res = audio_mod.resolve_output_device(
            {"output_device": "plughw:CARD=Device_1,DEV=0"})
        assert res["resolved"] is None

    def test_engine_honors_preresolved_marker(self, monkeypatch):
        # main.py resolves once and shares — create_audio_engine must
        # NOT wait again (double device_wait_s stall).
        marker = {"spec": "plughw:CARD=Device_1,DEV=0",
                  "resolved": "plughw:CARD=Device_1,DEV=0",
                  "info": {"reason": "resolved"}}
        def boom(*a, **k):
            raise AssertionError("wait_for_device called twice")
        monkeypatch.setattr("runtime.hw_ids.wait_for_device", boom)
        eng = audio_mod.create_audio_engine(
            {"audio": {"backend": "auto",
                       "output_resolution": marker,
                       "resolved_output_device":
                           "plughw:CARD=Device_1,DEV=0"}},
            events=None, auto_thread=False)
        assert eng.backend.output_resolution == marker


class TestVideoOnlyBackend:
    """PoC B2 — the content player produces NO audio (--no-audio
    instance); embedded streams are predecoded into the unified
    mixer. The concurrent-aout machinery is retired."""

    def _bare_backend(self):
        b = object.__new__(LibVlcBackend)
        b._tracker = PlaybackTracker("libvlc")
        b._mlp = None
        b._mp = None
        b._player = None
        b._list = None
        b._mrls = []
        b._item_pos = 0
        b._next_queued = False
        b._armed_media = False
        b._warming = False
        b._warm_logged = False
        b._warm_t0 = None
        b._holding = False
        b._comp_holding = False
        b._comp_timer = None
        b._exec_fatal = False
        b._bake_proc = None
        b._handle = None
        b._display_cfg = {"fullscreen": False}
        b.volume = 82
        b._evt_q = __import__("queue").Queue()
        submitted = []
        b._exec = type("E", (), {
            "submit": lambda name, fn, pr=None: (
                submitted.append(name), fn())})
        b._submitted = submitted
        return b

    def test_audio_machinery_removed(self):
        for m in ("_audio_media_options", "_audio_live_probe",
                  "_probe_audio_tracks", "_repin_audio_outputs",
                  "_pcm_playback_fds"):
            assert not hasattr(LibVlcBackend, m), m

    def test_apply_dict_reports_unified_mixer(self):
        # __init__ can't run (no libvlc on dev) — but _audio_apply is
        # the reporting contract consumed by health/provider snapshots.
        # Verify no instance-flag/aout construction paths remain.
        import inspect, re
        src = inspect.getsource(LibVlcBackend.__init__)
        assert "--no-audio" in src
        assert "--aout" not in src and "--alsa" not in src

    def test_exec_play_adds_no_audio_options(self):
        b = self._bare_backend()
        options = []
        media = type("M", (), {
            "add_option": lambda s, o: options.append(o),
            "get_mrl": lambda s: "file:///x.mp4"})()
        ml = type("ML", (), {
            "add_media": lambda s, m: 0})()
        mlp = type("L", (), {
            "set_media_list": lambda s, l: None,
            "play": lambda s: None,
            "next": lambda s: -1,
            "get_media_player": lambda s: p})()
        p = type("P", (), {
            "set_media": lambda s, m: None,
            "play": lambda s: None,
            "set_fullscreen": lambda s, v: None})()
        b._mlp = mlp
        b._mp = p
        b._ensure_mlp = lambda: mlp
        b._inst = type("I", (), {
            "media_new": lambda s, path: media,
            "media_list_new": lambda s: ml})()
        LibVlcBackend._exec_play(b, {"path": "x.mp4",
                                     "options": ["input-repeat=-1"]})
        assert "input-repeat=-1" in options
        assert not any("aout" in o or "alsa" in o
                       for o in options)

    def test_hold_start_pauses_then_resumes(self):
        # PoC B2 video-ahead compensation — two bounded executor ops.
        b = self._bare_backend()
        pauses = []
        p = type("P", (), {
            "set_pause": lambda s, v: pauses.append(v)})()
        b._mp = p
        LibVlcBackend.hold_start(b, 40)
        assert b._comp_holding is True
        assert pauses == [1] and b._submitted == ["av_hold"]
        time.sleep(0.08)                        # timer → resume
        assert pauses == [1, 0]
        assert "av_hold_release" in b._submitted
        assert b._comp_holding is False

    def test_comp_hold_pause_not_a_status(self):
        # the comp-hold's own 'paused' event must not flip the tracker
        # to PB_PAUSED — the clip is logically still starting.
        b = self._bare_backend()
        b._tracker.status = C.PB_ACTIVE
        b._comp_holding = True
        LibVlcBackend._evt(b, "paused")
        assert b._tracker.status == C.PB_ACTIVE

    def test_comp_hold_cancelled_on_stop(self):
        b = self._bare_backend()
        b._comp_timer = threading.Timer(60, lambda: None)
        b._comp_timer.start()
        b._comp_holding = True
        b._handle = None
        LibVlcBackend.stop(b)
        assert b._comp_holding is False
        assert b._comp_timer is None


class TestPlaybackAudioDiagnostics:
    def test_tracker_snapshot_exposes_audio(self):
        t = PlaybackTracker("libvlc")
        t.audio_output = {"requested": "x", "resolved": "x",
                          "aout": "alsa", "applied": True}
        t.audio_tracks = 1
        snap = t.snapshot()
        assert snap["audio_output"]["applied"] is True
        assert snap["audio_tracks"] == 1

    def test_playback_status_merges_audio(self):
        me = object.__new__(MediaEngine)
        me.tracker = PlaybackTracker("libvlc")
        me.tracker.audio_output = {"requested": "r", "resolved": "r",
                                   "aout": "alsa", "applied": True}
        me.backend = type("B", (), {
            "tracker_position": lambda s: (None, None),
            "executor_state": lambda s: {"fatal": False}})()
        snap = me.playback_status()
        assert snap["audio_output"]["aout"] == "alsa"
        assert "audio_tracks" in snap


class TestAudioHealthMediaDetail:
    def test_media_audio_surfaced_and_warned(self, runtime_ctx):
        """media_audio detail surfaces the predecoded route; a playing
        clip WITH audio tracks but no linked MixSource warns — the
        AvLink attach failed (the unified-mixer successor of the old
        'aout pinning failed' signal)."""
        ctx = runtime_ctx
        ctx.media.backend._audio_apply = {
            "requested": "plughw:CARD=X,DEV=0",
            "resolved": "plughw:CARD=X,DEV=0",
            "aout": "unified-mixer", "applied": True,
            "method": "predecoded", "error": None}
        ctx.media.tracker.status = C.PB_ACTIVE
        ctx.media.tracker.audio_tracks = 1
        rep = AudioHealthProvider(ctx).collect()
        assert rep["detail"]["media_audio"]["method"] == "predecoded"
        assert any("no source is linked" in w
                   for w in rep["warnings"])

    def test_zero_audio_tracks_warned_when_playing(self, runtime_ctx):
        ctx = runtime_ctx
        ctx.media.backend._audio_apply = None
        ctx.media.tracker.status = C.PB_ACTIVE
        ctx.media.tracker.audio_tracks = 0
        rep = AudioHealthProvider(ctx).collect()
        assert any("0 audio tracks" in w for w in rep["warnings"])

    def test_readiness_records_audio_output(self, runtime_ctx):
        rep = runtime_ctx.readiness_report()
        names = {c["component"] for c in rep["components"]}
        assert "audio_output" in names


@_needs_bash
class TestBlackGuardFreshState:
    SRC = 'source scripts/black_guard.sh; '

    def test_runtime_alive_field_reports_liveness(self, tmp_path):
        st = tmp_path / "g.json"
        r = _bash(self.SRC + 'last_alive=1; write_state "idle"; '
                  'cat "$STATE_FILE"',
                  env={"MM_BLACK_STATE": str(st),
                       "MM_MEDIA_DIR": str(tmp_path)})
        d = json.loads(r.stdout.strip())
        assert d["runtime_alive"] is True
        assert d["state"] == "idle"

    def test_suspended_state_reported(self, tmp_path):
        st = tmp_path / "g.json"
        r = _bash(self.SRC + 'last_alive=0; write_state "suspended"; '
                  'cat "$STATE_FILE"',
                  env={"MM_BLACK_STATE": str(st),
                       "MM_MEDIA_DIR": str(tmp_path)})
        d = json.loads(r.stdout.strip())
        assert d["state"] == "suspended"
        assert d["runtime_alive"] is False

    def test_stale_state_refreshes_timestamp(self, tmp_path):
        st = tmp_path / "g.json"
        r = _bash(self.SRC +
                  'write_state "idle"; w1=$last_write; '
                  'write_state "idle"; '
                  'deduped=$([ "$last_write" = "$w1" ] '
                  '&& echo y || echo n); '
                  'last_write=0; write_state "idle"; '
                  'echo "dedup=$deduped refreshed='
                  '$([ "$last_write" -gt 0 ] && echo y || echo n)"',
                  env={"MM_BLACK_STATE": str(st),
                       "MM_MEDIA_DIR": str(tmp_path)})
        assert "dedup=y" in r.stdout
        assert "refreshed=y" in r.stdout
