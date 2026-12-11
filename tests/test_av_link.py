"""AV link (runtime/av_link.py) — the PoC-B2 production port: video-only
playback paired with a gated predecoded audio source on the unified
mixer. Exercises the REAL MixerAudioBackend (NullOutput sink) — attach
creates a real character_media AudioInstance whose MixSource is armed
by the video 'playing' event.
"""
import math
import struct
import time
import wave

import pytest

from runtime import audio_mixer as M
from runtime.audio_engine import AudioEngine, MixerAudioBackend
from runtime.av_link import AvLink
from shared import constants as C


def _wav(path, hz=330, dur_s=0.4, rate=M.RATE):
    w = wave.open(str(path), "wb")
    w.setframerate(rate)
    w.setsampwidth(M.SW)
    w.setnchannels(M.CH)
    w.writeframes(b"".join(
        struct.pack("<hh",
                    int(4000 * math.sin(2 * math.pi * hz * i / rate)),
                    int(4000 * math.sin(2 * math.pi * hz * i / rate)))
        for i in range(int(rate * dur_s))))
    w.close()
    return str(path)


class _FakeBackend:
    """Media backend double — records comp-hold requests."""
    def __init__(self):
        self.holds = []

    def hold_start(self, ms):
        self.holds.append(ms)


def _engine():
    backend = MixerAudioBackend(output_factory=lambda d: M.NullOutput())
    return AudioEngine(backend, auto_thread=False)


def _link(engine, av_sync_ms=250):
    return AvLink(engine, _FakeBackend(), {"av_sync_ms": av_sync_ms})


# ----------------------------------------------------------------- attach
def test_attach_creates_gated_media_instance(tmp_path, monkeypatch):
    p = _wav(tmp_path / "clip.wav")
    eng = _engine()
    link = _link(eng)
    monkeypatch.setattr(link._am, "audio_stream_present",
                        lambda path: True)
    monkeypatch.setattr(link._am, "audio_start_offset",
                        lambda path: 0.1)
    monkeypatch.setattr(link._am, "audio_duration_frames",
                        lambda path: 20)
    inst = link.attach(p, gen=1, media_type="video",
                       asset_id="santa")
    assert inst is not None
    assert inst.bus == C.AUDIO_BUS_MEDIA
    assert inst.armed is False              # gated until video Playing
    assert inst.dialogue is True            # ducks ambience/music
    assert link.src.armed is False
    assert link.src._offset_frames == 5     # 0.1s → 5 silence frames
    assert link.src.expected_frames == 20
    assert link.last_tracks == 1
    eng.shutdown()


def test_attach_skips_audioless_clip(tmp_path, monkeypatch):
    p = _wav(tmp_path / "silent.wav")
    eng = _engine()
    link = _link(eng)
    monkeypatch.setattr(link._am, "audio_stream_present",
                        lambda path: False)
    assert link.attach(p, gen=1, media_type="video") is None
    assert link.last_tracks == 0
    assert not eng._instances               # nothing attached
    eng.shutdown()


def test_attach_skips_images(tmp_path):
    eng = _engine()
    link = _link(eng)
    assert link.attach("bg.png", gen=1, media_type="image") is None
    assert link.last_tracks is None
    eng.shutdown()


def test_attach_failure_never_blocks_video(tmp_path, monkeypatch):
    p = _wav(tmp_path / "clip.wav")
    eng = _engine()
    link = _link(eng)
    monkeypatch.setattr(link._am, "audio_stream_present",
                        lambda path: True)
    monkeypatch.setattr(eng, "play",
                        lambda *a, **k: (_ for _ in ()).throw(
                            RuntimeError("backend unavailable")))
    assert link.attach(p, gen=1, media_type="video") is None
    assert link.attach_error == "backend unavailable"
    eng.shutdown()


# -------------------------------------------------------------------- arm
def test_playing_arms_source_and_holds_video(tmp_path, monkeypatch):
    p = _wav(tmp_path / "clip.wav")
    eng = _engine()
    link = _link(eng)
    monkeypatch.setattr(link._am, "audio_stream_present",
                        lambda path: True)
    link.attach(p, gen=1, media_type="video")
    assert link.src.armed is False
    link.on_playing()
    assert link.src.armed is True
    assert link.armed is True
    assert link.backend.holds == [250]      # calibrated comp applied
    assert link.comp_ms == 250
    assert link.arm_offset_ms is not None
    # mixer actually delivers frames once armed
    f = link.src.take()
    assert isinstance(f, bytes) or f == "fill"
    eng.shutdown()


def test_no_comp_when_sync_zero(tmp_path, monkeypatch):
    p = _wav(tmp_path / "clip.wav")
    eng = _engine()
    link = _link(eng, av_sync_ms=0)
    monkeypatch.setattr(link._am, "audio_stream_present",
                        lambda path: True)
    link.attach(p, gen=1, media_type="video")
    link.on_playing()
    assert link.armed is True
    assert link.backend.holds == []
    eng.shutdown()


def test_negative_sync_clamps(tmp_path):
    eng = _engine()
    link = _link(eng, av_sync_ms=-200)
    assert link.av_sync_ms == 0             # early-arm needs no event
    eng.shutdown()


# ---------------------------------------------------------------- release
def test_release_stops_instance(tmp_path, monkeypatch):
    p = _wav(tmp_path / "clip.wav")
    eng = _engine()
    link = _link(eng)
    monkeypatch.setattr(link._am, "audio_stream_present",
                        lambda path: True)
    inst = link.attach(p, gen=1, media_type="video")
    link.on_playing()
    link.release(reason="ended")
    assert link.inst is None and link.src is None
    assert inst.id not in eng._instances
    eng.shutdown()


def test_new_attach_releases_previous(tmp_path, monkeypatch):
    p = _wav(tmp_path / "clip.wav")
    eng = _engine()
    link = _link(eng)
    monkeypatch.setattr(link._am, "audio_stream_present",
                        lambda path: True)
    a = link.attach(p, gen=1, media_type="video")
    b = link.attach(p, gen=2, media_type="video")
    assert a.id not in eng._instances       # superseded cleanly
    assert b.id in eng._instances
    assert link.gen == 2
    eng.shutdown()


def test_snapshot_reports_instrumentation(tmp_path, monkeypatch):
    p = _wav(tmp_path / "clip.wav")
    eng = _engine()
    link = _link(eng)
    monkeypatch.setattr(link._am, "audio_stream_present",
                        lambda path: True)
    monkeypatch.setattr(link._am, "audio_duration_frames",
                        lambda path: 20)
    link.attach(p, gen=3, media_type="video", asset_id="elf")
    link.on_playing()
    snap = link.snapshot()
    assert snap["generation"] == 3
    assert snap["armed"] is True
    assert snap["comp_ms"] == 250
    assert snap["expected_frames"] == 20
    assert snap["inst_id"] == link.inst.id
    eng.shutdown()


# ------------------------------------------------------ engine integration
def test_media_instance_is_a_real_bus_citizen(tmp_path, monkeypatch):
    """The predecoded source rides the character_media bus — bus
    volume, ducking and fades all apply (single volume authority)."""
    p = _wav(tmp_path / "clip.wav")
    eng = _engine()
    link = _link(eng)
    monkeypatch.setattr(link._am, "audio_stream_present",
                        lambda path: True)
    link.attach(p, gen=1, media_type="video")
    link.on_playing()
    inst = link.inst
    # engine volume path reaches the mixer's per-source gain
    eng.set_volume(C.AUDIO_BUS_MEDIA, 40, persist=False)
    eng.pump()
    assert link.src.vol == pytest.approx(
        eng.effective_volume(inst) / 100.0, abs=0.01)
    eng.shutdown()


def test_unarmed_source_does_not_complete(tmp_path, monkeypatch):
    """A source gated forever (video never started) is NOT reported
    done — release is the termination path, not timeout."""
    p = _wav(tmp_path / "clip.wav")
    eng = _engine()
    link = _link(eng)
    monkeypatch.setattr(link._am, "audio_stream_present",
                        lambda path: True)
    inst = link.attach(p, gen=1, media_type="video")
    eng.pump()
    assert eng.backend.is_done(inst) in (None, False)
    link.release(reason="test")
    eng.shutdown()
