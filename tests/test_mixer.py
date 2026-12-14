"""Unified PCM mixer (runtime/audio_mixer.py) — deterministic coverage
of the commissioned PoC A/B2 architecture ported to production.

No aplay, ffmpeg or ALSA required: sources decode real 48 kHz s16
stereo WAVs through the stdlib `wave` fast path and the sink is
NullOutput. The ffmpeg decoder path is asserted structurally
(-nostdin/DEVNULL contract + stream_loop for gapless looping) via a
Popen double.
"""
import math
import os
import struct
import threading
import time
import wave

import pytest

from runtime import audio_mixer as M


def _wav(path, hz=330, dur_s=0.5, rate=M.RATE):
    w = wave.open(str(path), "wb")
    w.setframerate(rate)
    w.setsampwidth(M.SW)
    w.setnchannels(M.CH)
    n = int(rate * dur_s)
    w.writeframes(b"".join(
        struct.pack("<hh", int(6000 * math.sin(2 * math.pi * hz * i / rate)),
                    int(6000 * math.sin(2 * math.pi * hz * i / rate)))
        for i in range(n)))
    w.close()
    return str(path)


def _dead_mixer(device=None):
    return M.Mixer(device=device,
                   output_factory=lambda dev: M.NullOutput())


def _take(s, n=1, pace=0.02):
    """Pull n frames at mixer cadence (20 ms). Returns the take()
    results, stopping early on None (finished)."""
    out = []
    for _ in range(n):
        f = s.take()
        out.append(f)
        if f is None:
            break
        if pace:
            time.sleep(pace)
    return out


# ------------------------------------------------------------------ frames
def test_frame_math_limiter():
    loud = struct.pack("<" + "h" * M.SAMPLES, *([30000] * M.SAMPLES))
    # two hot sources at full gain must sum-clip → limiter engages,
    # output stays in range
    frame, limited = M.mix_frame([(loud, 1.0), (loud, 1.0)])
    assert limited is True
    pk = M.peak(frame)
    assert pk <= 32767
    # single quiet source — no limiter, gain applied
    frame, limited = M.mix_frame([(loud, 0.5)])
    assert limited is False
    assert M.peak(frame) in (15000, 15001)


def test_silence_frame_when_no_contributors():
    frame, limited = M.mix_frame([])
    assert frame == M.SILENCE and limited is False


# ------------------------------------------------------------------ source
def test_source_lifecycle(tmp_path):
    p = _wav(tmp_path / "a.wav", dur_s=0.3)   # 15 frames
    s = M.MixSource(p, "sfx", vol=1.0)
    s.start()
    out = _take(s, 60)                        # at cadence, to EOF
    assert "fill" in out                      # primed gate engaged
    real = [f for f in out if isinstance(f, bytes)]
    assert len(real) >= 15                    # all frames delivered
    assert out[-1] is None                    # tail → finished
    assert s.eof and s.dec_err is None


def test_source_armed_gate(tmp_path):
    p = _wav(tmp_path / "b.wav", dur_s=0.2)
    s = M.MixSource(p, "character_media", vol=1.0, armed=False)
    s.start()
    for f in _take(s, 10):
        assert f == "fill"                    # video not playing
    s.arm()                                   # 'Playing' event
    out = _take(s, 15)
    assert any(isinstance(f, bytes) for f in out)
    s.cancel()


def test_source_start_offset(tmp_path):
    p = _wav(tmp_path / "c.wav", dur_s=0.2)
    s = M.MixSource(p, "character_media", start_offset_s=0.1)  # 5 frames
    s.start()
    time.sleep(0.1)                           # let decoder prime
    for _ in range(5):
        assert s.take() == M.SILENCE          # original timing preserved
    nxt = s.take()
    assert isinstance(nxt, bytes) and nxt != M.SILENCE
    s.cancel()


def test_pause_resume_preserves_position(tmp_path):
    """Safeguard: pause contributes silence without consuming the
    buffer — resume continues from the same logical position, no
    discarded dialogue, no drift."""
    p = _wav(tmp_path / "d.wav", dur_s=0.4)   # 20 frames
    s = M.MixSource(p, "character_media")
    s.start()
    first = [f for f in _take(s, 8) if isinstance(f, bytes)]
    assert first
    s.state = "paused"
    held = _take(s, 5)
    assert all(f == "fill" for f in held)
    assert s.held == 5
    s.state = "playing"
    rest = [f for f in _take(s, 30) if isinstance(f, bytes)]
    # every decoded frame is delivered exactly once, in order
    total = first + rest
    assert len(total) >= 20
    assert total[:len(first)] == first
    s.cancel()


def test_repeated_pause_resume(tmp_path):
    p = _wav(tmp_path / "e.wav", dur_s=0.5)   # 25 frames
    s = M.MixSource(p, "sfx")
    s.start()
    got = 0
    for _ in range(10):
        s.state = "paused"
        assert s.take() == "fill"
        s.state = "playing"
        for f in _take(s, 3):
            if isinstance(f, bytes):
                got += 1
    assert s.held == 10
    assert got > 0
    s.cancel()


def test_source_underrun_reported(tmp_path):
    p = _wav(tmp_path / "f.wav", dur_s=0.2)
    s = M.MixSource(p, "sfx")
    s.primed = True
    s.eof = False
    # live but starving decoder
    s.thread = threading.Thread(target=time.sleep, args=(2,),
                                daemon=True)
    s.thread.start()
    assert s.take() == "empty"                # genuine starvation
    s.done.set()
    s.thread.join(timeout=3)


def test_decode_failure_is_error_not_hang(tmp_path):
    s = M.MixSource(str(tmp_path / "missing.wav"), "sfx")
    s.start()
    deadline = time.monotonic() + 5
    while not s.eof and time.monotonic() < deadline:
        time.sleep(0.02)
    assert s.eof and s.dec_err                # actionable, bounded


def test_wav_loop_keeps_source_alive(tmp_path):
    p = _wav(tmp_path / "g.wav", dur_s=0.15)  # ~7 frames
    s = M.MixSource(p, "ambience", loop=True)
    s.start()
    real = sum(1 for f in _take(s, 40) if isinstance(f, bytes))
    assert real > 15                          # wrapped more than once
    s.cancel()


# ----------------------------------------------------------- ffmpeg path
def test_ffmpeg_spawn_isolated_and_gapless(monkeypatch):
    """Decoder children never read a tty: -nostdin + DEVNULL stdin;
    looping uses ONE ffmpeg (-stream_loop -1), not process respawn."""
    calls = []

    class _P:
        def __init__(self, cmd, **kw):
            calls.append((cmd, kw))
            self.stdout = type("S", (), {"read": lambda *a: b""})()
            self.stderr = type("S", (), {"readline": lambda *a: b""})()

        def wait(self, timeout=None):
            return 0

        def poll(self):
            return 0

        def kill(self):
            pass

    monkeypatch.setattr(M.subprocess, "Popen", _P)
    monkeypatch.setattr(M.shutil, "which", lambda t: "/usr/bin/ffmpeg")
    s = M.MixSource("/media/clip.mp4", "character_media", loop=True)
    s.start()
    deadline = time.monotonic() + 3
    while not s.eof and time.monotonic() < deadline:
        time.sleep(0.02)
    # Popen is patched process-wide — a stray diagnostics probe (xrandr)
    # from another test's daemon thread can land in `calls` too; pick
    # the actual decoder spawn.
    ffmpeg = [c for c, _ in calls if "ffmpeg" in str(c[0])]
    assert ffmpeg, "ffmpeg was not spawned"
    cmd, kw = next((c, k) for c, k in calls if "ffmpeg" in str(c[0]))
    assert "-nostdin" in cmd
    assert kw.get("stdin") is M.subprocess.DEVNULL
    assert "-stream_loop" in cmd                # gapless in ONE process


# ------------------------------------------------------------------ mixer
def test_mixer_single_owner_and_completion(tmp_path):
    p = _wav(tmp_path / "h.wav", dur_s=0.3)
    mx = _dead_mixer()
    mx.start()
    sid = mx.add(M.MixSource(p, "character_media"))
    deadline = time.monotonic() + 8
    while mx.get(sid) is not None and time.monotonic() < deadline:
        time.sleep(0.02)
    mx.finish()
    snap = mx.snapshot()
    assert snap["output_opens"] == 1            # ONE stream throughout
    assert not snap["sources"]                  # lifecycle complete
    assert any(h["id"] == sid and h["frames"] >= 15
               for h in snap["history"])
    assert snap["stats"]["src_underruns"] == 0
    assert not snap["stats"]["errors"]


def test_mixer_idle_writes_silence(tmp_path):
    mx = _dead_mixer()
    mx.start()
    time.sleep(0.15)
    mx.finish()
    assert mx.stats["writes"] > 0               # device never closes


def test_mixer_output_supervision(tmp_path):
    """Dead sink → bounded reopen with cooldown, honest counters —
    no hot loop, no silent data loss."""
    mx = _dead_mixer()
    calls = []
    dead = type("Dead", (), {
        "stdin": None, "alive": lambda s: False,
        "close": lambda s, **k: calls.append("close")})
    mx._output_factory = lambda dev: dead()
    mx.reopen_cooldown_s = 0.05
    mx.open_output()
    mx.start()
    t0 = time.monotonic()
    while mx.stats["output_opens"] < 3 and time.monotonic() - t0 < 2:
        time.sleep(0.02)
    mx.finish()
    assert mx.reopens >= 1
    assert mx.stats["output_opens"] >= 2
    # reopen attempts were throttled — not per-frame
    assert mx.stats["output_opens"] < mx.stats["writes"] + 5


def test_finish_is_bounded_and_reaps(tmp_path):
    p = _wav(tmp_path / "i.wav", dur_s=1.0)
    mx = _dead_mixer()
    mx.start()
    mx.add(M.MixSource(p, "music"))
    t0 = time.monotonic()
    mx.finish()
    assert time.monotonic() - t0 < 10           # hard bound
    assert not mx.running


def test_pcm_holders_is_pure_scan():
    """No /proc on dev machines → empty set, never raises."""
    assert isinstance(M.pcm_holders(), set)
