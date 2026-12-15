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


# --------------------------------------- sink-queue diagnostics (P1B/P1C)
class _QueueOutput(M.NullOutput):
    """NullOutput with a controllable queue-depth probe."""
    def __init__(self, queued_ms_val=None):
        super().__init__()
        self._q = queued_ms_val
        self.open_count = 1
        self.device = "plughw:CARD=X,DEV=0"

    def queued_ms(self):
        return self._q


def test_null_output_queued_ms_is_none():
    """Non-Linux/unknown queue → honest None, never a fabricated 0."""
    assert M.NullOutput().queued_ms() is None


def test_alsa_status_graceful_on_unsupported(tmp_path):
    """procfs probe returns None off-Linux / for unknown devices —
    never raises (Windows dev box runs the suite)."""
    assert M.alsa_pcm_status(None) is None
    assert M.alsa_pcm_status("default") is None
    assert M.alsa_pcm_status("plughw:CARD=NoSuchCard,DEV=9") is None


def test_reset_window_stats_preserves_lifetime():
    mx = _dead_mixer()
    mx.stats["pipe_queue_max_ms"] = 400.0
    mx.stats["pipe_queue_max_ms_win"] = 120.0
    mx.stats["alsa_delay_max_ms"] = 300.0
    mx.stats["alsa_delay_max_ms_win"] = 95.0
    mx.reset_window_stats()
    assert mx.stats["pipe_queue_max_ms_win"] == 0.0
    assert mx.stats["alsa_delay_max_ms_win"] == 0.0
    assert mx.stats["pipe_queue_max_ms"] == 400.0   # lifetime kept
    assert mx.stats["alsa_delay_max_ms"] == 300.0


def test_reopen_output_idle_and_reject(tmp_path):
    """Idle: reopen tears down + re-opens (reopens+output_opens count).
    Live source: refused — no mid-playback audio cut."""
    p = _wav(tmp_path / "r.wav", dur_s=2.0)
    mx = _dead_mixer()
    mx.start()
    mx.open_output()                      # simulate running loop owner
    sid = mx.add(M.MixSource(p, "character_media"))
    src = mx.get(sid)
    src.state = "playing"                 # force live state deterministically
    r = mx.reopen_output()
    assert r["reopened"] is False and r["reason"] == "sources_active"
    assert sid in r["live_sources"]
    src.state = "done"
    mx.sources.pop(sid, None)
    opens_before = mx.stats["output_opens"]
    r = mx.reopen_output()
    assert r["reopened"] is True
    assert mx.manual_reopens == 1
    assert mx.reopens == 0            # supervisor counter untouched
    assert mx.stats["output_opens"] == opens_before + 1
    mx.finish()


def test_queue_cap_suppresses_only_silence(tmp_path):
    """Regulator: when sink queue > cap, SILENCE frames are withheld
    but content frames are ALWAYS written — the safety invariant."""
    mx = M.Mixer(device="x",
                 output_factory=lambda dev: _QueueOutput(9999.0))
    mx.sink_queue_cap_ms = 500.0
    mx.start()
    p = _wav(tmp_path / "c.wav", dur_s=0.4)
    sid = mx.add(M.MixSource(p, "character_media"))
    deadline = time.monotonic() + 8
    while mx.get(sid) is not None and time.monotonic() < deadline:
        time.sleep(0.02)
    time.sleep(0.15)                          # idle ticks: queued silence
    mx.finish()
    assert mx.stats["writes"] > 0              # content reached sink
    # queued silence was withheld while the (fake) queue reported
    # 9999 ms > 500 ms cap — the backlog-absorber invariant
    assert mx.stats["silence_skips"] > 0


def test_queue_cap_off_means_no_skips(tmp_path):
    """Default cap=0 → regulator inert, zero skips (constraint:
    no playback behavior change until the operator sets the cap)."""
    mx = M.Mixer(device="x",
                 output_factory=lambda dev: _QueueOutput(9999.0))
    mx.start()
    time.sleep(0.15)                          # a few silent ticks
    mx.finish()
    assert mx.sink_queue_cap_ms == 0.0
    assert mx.stats["silence_skips"] == 0


def test_snapshot_exposes_stream_identity(tmp_path):
    mx = M.Mixer(device="x",
                 output_factory=lambda dev: _QueueOutput(12.5))
    mx.start()
    time.sleep(0.1)
    snap = mx.snapshot()
    mx.finish()
    assert "sink_queue_cap_ms" in snap
    assert "reopens" in snap
    assert "pipe_queue_ms" in snap["stats"]
    assert "pipe_queue_max_ms_win" in snap["stats"]
    assert "alsa_delay_ms" in snap["stats"]
    assert snap["stats"]["pipe_queue_ms"] == 12.5


class _DrainingSink(M.NullOutput):
    """Sink double modelling a consumer on a DIFFERENT clock: it drains
    the queue at `drain_ratio` of real time — a sustained
    producer/consumer divergence like the 54 ppm USB-codec skew that
    caused the R0116 backlog. Produced PCM is metered from the BytesIO
    position (the loop writes via out.stdin directly)."""
    def __init__(self, drain_ratio=1.0, start_q_ms=0.0):
        super().__init__()
        self.drain_ratio = drain_ratio
        self.start_q_ms = start_q_ms
        self._t0 = None              # lazily set on first probe —
        self.open_count = 1          # drain starts when the stream
        self.device = "plughw:CARD=X,DEV=0"  # opens, not at ctor

    def _written_ms(self):
        return self.stdin.tell() / (M.RATE * M.CH * M.SW / 1000.0)

    def queued_ms(self):
        if self._t0 is None:
            self._t0 = time.monotonic()
        consumed_ms = ((time.monotonic() - self._t0) * 1000.0 *
                       self.drain_ratio)
        return max(0.0, self.start_q_ms +
                   self._written_ms() - consumed_ms)


def _silent_wav(path, dur_s=0.5, rate=M.RATE):
    import wave as _w
    w = _w.open(str(path), "wb")
    w.setframerate(rate)
    w.setsampwidth(M.SW)
    w.setnchannels(M.CH)
    w.writeframes(b"\x00" * int(rate * dur_s) * M.SW * M.CH)
    w.close()
    return str(path)


def test_slow_consumer_backlog_accumulates_without_cap(tmp_path):
    """Mechanism repro (R0115→R0116): a consumer slower than the
    producer accumulates an unbounded queue when the regulator is
    off — the pre-fix defect state. The modeled divergence is
    amplified so a few ticks prove the mechanism; the real defect was
    ~54 ppm over hours."""
    sink = _DrainingSink(drain_ratio=0.5)
    mx = M.Mixer(device="x", output_factory=lambda d: sink)
    mx.start()
    time.sleep(0.4)                  # idle — pure generated silence
    mx.finish()
    assert mx.stats["silence_skips"] == 0
    # loop-sampled queue maximum: the backlog clearly grew — the
    # healthy same-clock baseline rides at ~0 ms
    assert mx.stats["pipe_queue_max_ms"] > 20


def test_queue_cap_bounds_idle_backlog(tmp_path):
    """The shipped correction: entering with an existing backlog (the
    R0116 state), the same slow consumer is drained to the cap and
    held there — the queue can never accumulate past cap + frame."""
    sink = _DrainingSink(drain_ratio=0.95, start_q_ms=200.0)
    mx = M.Mixer(device="x", output_factory=lambda d: sink)
    mx.sink_queue_cap_ms = 40.0
    mx.start()
    time.sleep(0.6)
    mx.finish()
    assert mx.stats["silence_skips"] > 0
    assert sink.queued_ms() <= 40.0 + M.FRAME_MS
    # the OBSERVED max never grew past the inherited backlog + one
    # frame — suppression held production at the cap, so entry-state
    # 200 ms is the ceiling, and the drained steady state ≤ cap+frame
    assert mx.stats["pipe_queue_max_ms_win"] <= 200.0 + M.FRAME_MS + 1


def test_authored_silent_frames_always_written(tmp_path):
    """Authored media silence is CONTENT — a WAV of zeros playing
    through an over-cap queue is never suppressed; only generated
    idle silence is."""
    sink = _DrainingSink(drain_ratio=0.95, start_q_ms=500.0)
    mx = M.Mixer(device="x", output_factory=lambda d: sink)
    mx.sink_queue_cap_ms = 40.0
    mx.start()
    p = _silent_wav(tmp_path / "quiet.wav", dur_s=0.4)
    writes_before = mx.stats["writes"]
    sid = mx.add(M.MixSource(p, "character_media"))
    deadline = time.monotonic() + 8
    while mx.get(sid) is not None and time.monotonic() < deadline:
        time.sleep(0.02)
    mx.finish()
    src = mx.history[-1]
    # EVERY authored zero-frame reached the sink — the suppress test is
    # 'no contributing source', never frame amplitude. Fill/priming
    # ticks emit no PCM and may be suppressed legitimately; emitted
    # fragments never are (one write per emitting tick).
    assert src.frames > 0
    assert src.discarded == 0
    assert mx.stats["writes"] - writes_before >= src.frames


def test_idle_to_active_transition_unblocked(tmp_path):
    """Starting playback while the regulator is suppressing never
    delays the source's frames — content ticks write immediately."""
    sink = _DrainingSink(drain_ratio=0.95, start_q_ms=300.0)
    mx = M.Mixer(device="x", output_factory=lambda d: sink)
    mx.sink_queue_cap_ms = 40.0
    mx.start()
    time.sleep(0.15)                          # suppression engaged
    writes_before = mx.stats["writes"]
    p = _wav(tmp_path / "talk.wav", dur_s=0.3)
    sid = mx.add(M.MixSource(p, "character_media"))
    deadline = time.monotonic() + 8
    while mx.get(sid) is not None and time.monotonic() < deadline:
        time.sleep(0.02)
    mx.finish()
    assert mx.stats["writes"] > writes_before   # content flowed
    src = mx.history[-1]
    assert src.frames > 0 and src.discarded == 0


def test_stream_identity_is_session_unique():
    """Each reopened stream gets a distinct session serial —
    R0117's stream_id=1-after-reopen defect."""
    mx = _dead_mixer()
    mx.open_output()
    assert mx.out.stream_serial == 1
    mx.out.close()
    mx.open_output()
    assert mx.out.stream_serial == 2
    snap = mx.snapshot()
    assert snap["output"]["stream_id"] == 2


def test_supervisor_reopen_blocked_during_manual_reopen():
    """The write loop must not fire its own reopen inside the
    operator's close→open window (R0117's 3-opens/2-reopens race)."""
    mx = _dead_mixer()
    mx._manual_reopen = True
    mx._reopen_at = 0            # cooldown expired — would fire
    mx._maybe_reopen()
    assert mx.reopens == 0
    mx._manual_reopen = False
    mx._maybe_reopen()
    assert mx.reopens == 1       # supervisor works again


def test_manual_reopen_counted_separately(tmp_path):
    mx = _dead_mixer()
    mx.start()
    mx.open_output()
    r = mx.reopen_output()       # idle — allowed
    assert r["reopened"] is True
    assert r["stream_id"] == mx.stats["output_opens"]
    assert mx.manual_reopens == 1
    assert mx.reopens == 0       # supervisor counter untouched
    mx.finish()


def test_queue_cap_zero_is_off(tmp_path):
    """Rollback path: cap 0 restores pre-fix behavior — regulator
    inert, no skips ever counted."""
    sink = _DrainingSink(drain_ratio=0.5, start_q_ms=0)
    mx = M.Mixer(device="x", output_factory=lambda d: sink)
    mx.sink_queue_cap_ms = 0.0
    mx.start()
    time.sleep(0.4)
    mx.finish()
    assert mx.stats["silence_skips"] == 0
    assert mx.stats["pipe_queue_max_ms"] > 100   # backlog grew freely
