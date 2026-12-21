"""Cold-boot audio reliability regression tests.

The production defect: two same-named USB audio devices ('USB Audio
Device' → ALSA cards Device/Device_1) enumerate in a different order
after a controlled shutdown + cold boot. The commissioned spec
'plughw:CARD=Device_1' pointed at the WRONG device; the mixer fell
back to 'default' and burned 70 reopen attempts against it.

Fixes under test:
  * usb:VID:PID[@devpath][:serial] spec resolution via sysfs card
    inventory — identity independent of ALSA enumeration order.
  * Absent commissioned hardware → mixer WAITS with bounded backoff;
    'default' is NEVER substituted.
  * Every reopen re-resolves the spec → recovery when the device
    appears, without restart.
"""
import time

import pytest

from runtime import hw_ids
from runtime.audio_engine import (
    MixerAudioBackend, create_audio_engine, resolve_output_device)
from runtime import audio_mixer as M


def _dev(card, name, device=0):
    return {"card": card, "device": device, "card_name": name,
            "name": "USB Audio Device",
            "id": f"plughw:CARD={name},DEV={device}",
            "hw_id": f"hw:{card},{device}"}


def _card(card, name, vid, pid, serial=None, devpath=None):
    return {"card": card, "card_name": name, "vid": vid, "pid": pid,
            "serial": serial, "devpath": devpath}


# ============================================================ hw_ids
class TestUsbSpec:
    def test_resolves_by_vid_pid(self):
        inv = [_card(0, "Device", "5a47", "5858"),
               _card(1, "Device_1", "08bb", "2902")]
        devs = [_dev(0, "Device"), _dev(1, "Device_1")]
        rid, info = hw_ids.resolve_alsa_id(
            "usb:5a47:5858", devs, usb_inventory=inv)
        assert rid == "plughw:CARD=Device,DEV=0"
        assert info["usb"]["vid"] == "5a47"
        assert info["matched"]

    def test_survives_enumeration_swap(self):
        """The exact production defect: speaker + mic swapped card
        names between boots. VID:PID resolution follows the hardware,
        not the name."""
        inv = [_card(0, "Device_1", "5a47", "5858"),   # speaker now 0
               _card(1, "Device", "08bb", "2902")]     # mic now 1
        devs = [_dev(0, "Device_1"), _dev(1, "Device")]
        rid, _ = hw_ids.resolve_alsa_id(
            "usb:5a47:5858", devs, usb_inventory=inv)
        assert rid == "plughw:CARD=Device_1,DEV=0"
        # …while the OLD name spec now points at the mic — proving the
        # name form is unsafe for same-named devices.
        rid2, _ = hw_ids.resolve_alsa_id(
            "plughw:CARD=Device_1", devs)
        assert rid2 == "plughw:CARD=Device_1,DEV=0"  # same target —
        # but the name spec CANNOT distinguish the two devices at all.

    def test_absent_reports_missing_not_wrong_device(self):
        inv = [_card(1, "Device", "08bb", "2902")]     # only the mic
        devs = [_dev(1, "Device")]
        rid, info = hw_ids.resolve_alsa_id(
            "usb:5a47:5858", devs, usb_inventory=inv)
        assert rid is None
        assert "not enumerated" in info["reason"]

    def test_present_but_wrong_capability(self):
        """Speaker present but no PLAYBACK endpoint listed → distinct
        reason from 'not enumerated' (missing vs init-fail)."""
        inv = [_card(0, "Device", "5a47", "5858")]
        rid, info = hw_ids.resolve_alsa_id(
            "usb:5a47:5858", [], usb_inventory=inv)
        assert rid is None
        assert "no matching endpoint" in info["reason"]

    def test_serial_pin_disambiguates(self):
        inv = [_card(0, "Device", "5a47", "5858",
                    serial="SN-A", devpath="1-1.2"),
               _card(1, "Device_1", "5a47", "5858",
                     serial="SN-B", devpath="1-1.3")]
        devs = [_dev(0, "Device"), _dev(1, "Device_1")]
        rid, _ = hw_ids.resolve_alsa_id(
            "usb:5a47:5858:SN-B", devs, usb_inventory=inv)
        assert rid == "plughw:CARD=Device_1,DEV=0"

    def test_devpath_pin_disambiguates(self):
        inv = [_card(0, "Device", "5a47", "5858", devpath="1-1.2"),
               _card(1, "Device_1", "5a47", "5858", devpath="1-1.3")]
        devs = [_dev(0, "Device"), _dev(1, "Device_1")]
        rid, _ = hw_ids.resolve_alsa_id(
            "usb:5a47:5858@1-1.2", devs, usb_inventory=inv)
        assert rid == "plughw:CARD=Device,DEV=0"

    def test_ambiguous_without_pin(self):
        inv = [_card(0, "Device", "5a47", "5858"),
               _card(1, "Device_1", "5a47", "5858")]
        devs = [_dev(0, "Device"), _dev(1, "Device_1")]
        rid, info = hw_ids.resolve_alsa_id(
            "usb:5a47:5858", devs, usb_inventory=inv)
        assert rid is None
        assert "pin serial or @devpath" in info["reason"]
        assert len(info["candidates"]) == 2

    def test_malformed(self):
        rid, info = hw_ids.resolve_alsa_id(
            "usb:not-a-spec", [], usb_inventory=[])
        assert rid is None
        assert "malformed" in info["reason"]

    def test_wait_for_device_usb_delayed_enumeration(
            self, monkeypatch):
        """Delayed USB enum: first polls find nothing; the device
        appears mid-wait and resolves — bounded, never fatal."""
        seen = []
        inv = [_card(0, "Device", "5a47", "5858")]

        def fake_aplay():
            if len(seen) < 2:
                seen.append(1)
                return []
            return [_dev(0, "Device")]

        monkeypatch.setattr(hw_ids, "playback_devices", fake_aplay)
        t = [1000.0]
        sleep_log = []
        rid, info = hw_ids.wait_for_device(
            "usb:5a47:5858", kind="playback", timeout_s=30,
            poll_s=1.0, now=lambda: t[0],
            sleep=lambda s: (sleep_log.append(s), t.__setitem__(
                0, t[0] + s)), usb_inventory=inv)
        assert rid == "plughw:CARD=Device,DEV=0"
        assert info["waited_s"] < 30

    def test_enrich_usb_annotates_devices(self, monkeypatch):
        monkeypatch.setattr(hw_ids, "_usb_card_inventory", lambda: [
            _card(0, "Device", "5a47", "5858", serial="SN",
                  devpath="1-1.3")])
        devs = _dev(0, "Device"),
        out = hw_ids._enrich_usb(list(devs))
        assert out[0]["usb"]["spec"] == "usb:5a47:5858"
        assert out[0]["usb"]["serial"] == "SN"

    def test_usb_inventory_empty_without_sysfs(self, monkeypatch):
        """Non-Linux hosts (dev machines) get [], never an exception."""
        monkeypatch.setattr(hw_ids, "_usb_card_inventory",
                            lambda: [])
        assert hw_ids.usb_inventory() == []
        rid, info = hw_ids.resolve_alsa_id(
            "usb:5a47:5858", [], usb_inventory=None)
        assert rid is None
        assert "not enumerated" in info["reason"]


# ============================================================ engine
class TestResolveOutputDevice:
    def test_usb_spec_resolves_and_logs_identity(self, monkeypatch):
        monkeypatch.setattr(hw_ids, "playback_devices",
                            lambda: [_dev(1, "Device_1")])
        monkeypatch.setattr(hw_ids, "_usb_card_inventory", lambda: [
            _card(1, "Device_1", "5a47", "5858",
                  serial="S1", devpath="1-1.3")])
        monkeypatch.setattr(
            "runtime.audio_engine._probe_endpoint",
            lambda spec, timeout_s=6.0: (True, "opened"))
        res = resolve_output_device(
            {"output_device": "usb:5a47:5858", "device_wait_s": 0})
        assert res["resolved"] == "plughw:CARD=Device_1,DEV=0"
        assert res["info"]["usb"]["serial"] == "S1"

    def test_absent_commissioned_returns_none_not_default(
            self, monkeypatch):
        monkeypatch.setattr(hw_ids, "playback_devices", lambda: [])
        monkeypatch.setattr(hw_ids, "_usb_card_inventory", lambda: [])
        res = resolve_output_device(
            {"output_device": "usb:5a47:5858", "device_wait_s": 0})
        assert res["resolved"] is None     # NO 'default' substitution
        assert res["spec"] == "usb:5a47:5858"

    def test_legacy_name_spec_still_resolves(self, monkeypatch):
        monkeypatch.setattr(hw_ids, "playback_devices",
                            lambda: [_dev(0, "Device")])
        monkeypatch.setattr(hw_ids, "_usb_card_inventory", lambda: [])
        monkeypatch.setattr(
            "runtime.audio_engine._probe_endpoint",
            lambda spec, timeout_s=6.0: (True, "opened"))
        res = resolve_output_device(
            {"output_device": "plughw:CARD=Device,DEV=0",
             "device_wait_s": 0})
        assert res["resolved"] == "plughw:CARD=Device,DEV=0"


class _Factory:
    """Counting output_factory — records every device spec opened."""
    def __init__(self):
        self.calls = []

    def __call__(self, device):
        self.calls.append(device)
        return M.NullOutput()


class TestMixerCommissioned:
    def test_absent_commissioned_never_opens_default(self):
        """The defect: commissioned+absent must NOT open 'default'."""
        fac = _Factory()
        mx = M.Mixer(device=None, output_factory=fac,
                     commissioned=True,
                     device_resolver=lambda: (None,
                                              {"reason": "absent"}))
        mx.open_output()
        assert fac.calls == []               # no 'default' open
        assert mx.out is None
        assert "not enumerated" in mx.last_output_error

    def test_uncommissioned_none_still_opens_default(self):
        """Backward compat: uncommissioned device=None → 'default'."""
        fac = _Factory()
        mx = M.Mixer(device=None, output_factory=fac)
        mx.open_output()
        assert fac.calls == [None]           # factory(None) = default
        assert mx.out is not None

    def test_reopen_reresolves_and_recovers(self):
        """Absent → supervisor waits → device enumerates → reopen
        lands on the RE-RESOLVED id (not the stale boot-time one)."""
        resolved = {"rid": None}
        fac = _Factory()
        mx = M.Mixer(device=None, output_factory=fac,
                     commissioned=True,
                     device_resolver=lambda: (resolved["rid"], {}))
        mx._reopen_wait = 0.0
        mx._maybe_reopen()                   # attempt 1 — absent
        assert fac.calls == []
        assert mx.reopen_failures == 1
        resolved["rid"] = "plughw:CARD=Device,DEV=0"  # USB appears
        mx._maybe_reopen()                   # attempt 2 — recovers
        assert mx.device == "plughw:CARD=Device,DEV=0"
        assert mx.device_switches == 1
        assert fac.calls == ["plughw:CARD=Device,DEV=0"]
        assert mx.reopens == 1
        assert mx.reopen_failures == 0
        assert mx.last_output_error is None

    def test_reresolve_corrects_stale_device(self):
        """Enumeration changed post-boot → next reopen re-resolves to
        the new id instead of reopening the stale one."""
        fac = _Factory()
        mx = M.Mixer(device="plughw:CARD=Device_1,DEV=0",
                     output_factory=fac, commissioned=True,
                     device_resolver=lambda: (
                         "plughw:CARD=Device,DEV=0", {}))
        mx._reopen_wait = 0.0
        mx._maybe_reopen()
        assert mx.device == "plughw:CARD=Device,DEV=0"
        assert fac.calls == ["plughw:CARD=Device,DEV=0"]

    def test_backoff_bounded_and_resets(self):
        mx = M.Mixer(device="x", output_factory=lambda d: 1 / 0,
                     commissioned=True,
                     reopen_cooldown_s=5.0)
        for _ in range(6):
            mx._reopen_wait_cur = mx._reopen_wait
            mx._maybe_reopen()
            mx._reopen_at = 0.0              # force next attempt
        assert mx._reopen_wait <= 60.0
        assert mx.reopen_failures == 6
        # success resets backoff
        mx._output_factory = lambda d: M.NullOutput()
        mx._maybe_reopen()
        assert mx._reopen_wait == 5.0
        assert mx.reopen_failures == 0

    def test_resolver_exception_keeps_last_known(self):
        fac = _Factory()
        mx = M.Mixer(device="plughw:CARD=Device,DEV=0",
                     output_factory=fac, commissioned=True,
                     device_resolver=lambda: 1 / 0)
        mx._maybe_reopen()
        # re-resolution raised → device unchanged, reopen proceeded
        # on last-known id (transient sysfs read failure ≠ hardware
        # gone)
        assert mx.device == "plughw:CARD=Device,DEV=0"

    def test_dead_stream_dropped_when_commissioned_vanishes(self):
        """Was-playing → device unplugged: stale dead out is dropped
        so the absent-signal is truthful."""
        mx = M.Mixer(device="plughw:CARD=Device,DEV=0",
                     output_factory=lambda d: M.NullOutput(),
                     commissioned=True,
                     device_resolver=lambda: (None, {}))
        mx.open_output()
        assert mx.out is not None
        mx.out.closed = True                 # stream died
        mx._maybe_reopen()
        assert mx.out is None
        assert mx.device is None             # re-resolved absent
        assert mx.reopen_failures == 1

    def test_log_throttling_after_third_failure(self, caplog):
        fac = _Factory()
        mx = M.Mixer(device=None, output_factory=fac,
                     commissioned=True,
                     device_resolver=lambda: (None, {}))
        with caplog.at_level("WARNING"):
            for i in range(15):
                mx._reopen_at = 0.0
                mx._maybe_reopen()
        waits = [r for r in caplog.records
                 if "waiting for commissioned" in r.message]
        assert len(waits) == 4               # 1,2,3 then every 10th


# ============================================================ wiring
@pytest.fixture
def engine_factory():
    made = []

    def make(resolved, spec):
        cfg = {"audio": {"backend": "mixer",
                         "output_resolution":
                             {"spec": spec, "resolved": resolved,
                              "info": {}},
                         "resolved_output_device": resolved}}
        eng = create_audio_engine(
            cfg, events=None,
            output_factory=lambda d: M.NullOutput())
        made.append(eng)
        return eng

    yield make
    for e in made:
        try:
            e.shutdown()
        except Exception:
            pass


class TestCreateEngineCommissioned:

    def test_absent_commissioned_real_mixer_not_sim(
            self, engine_factory):
        """Absent commissioned device → real mixer backend (waiting),
        NOT a simulated fallback masquerading as audio."""
        eng = engine_factory(None, "usb:5a47:5858")
        b = eng.backend
        assert isinstance(b, MixerAudioBackend)
        assert not b.available()             # honest: out absent
        assert b.mixer._commissioned
        assert b.mixer._device_resolver is not None
        assert b.output_devices() == ["unresolved"]

    def test_uncommissioned_opens_default(self, engine_factory):
        eng = engine_factory(None, None)
        b = eng.backend
        assert b.mixer.device is None
        assert b.output_devices() == ["default"]

    def test_resolved_commissioned_has_resolver(
            self, engine_factory):
        eng = engine_factory("plughw:CARD=Device,DEV=0",
                           "plughw:CARD=Device,DEV=0")
        b = eng.backend
        assert b.mixer._commissioned
        assert b.mixer._device_resolver is not None
        assert b.available()
        assert b.output_devices() == ["plughw:CARD=Device,DEV=0"]
