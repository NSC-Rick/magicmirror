#!/usr/bin/env python3
"""PoC A — unified real-time audio mixer (defect #005 escalation).

ONE process owns ONE physical PCM output stream. Independent logical
sources are decoded to a common format (s16le 48k stereo), software-
mixed in real time with per-source gain, bus ducking, fades and
clipping protection. Physical commissioning on the Pi 5 showed EVERY
multi-client route fails (dmix, pulse, even 2× concurrent pw-play)
while every single-stream route is audible — so the mix moves
in-process and the hardware sees exactly one client.

Backends under test (one subprocess owns the stream):
  --backend alsa      → aplay -D <dev> -t raw   (proven audible)
  --backend pipewire  → pw-cat | pacat raw stdin (proven audible 1×)

Pure stdlib (venv python). Decoders: `wave` for 48k/16bit/stereo
.wav, else `ffmpeg -i <file> -f s16le`. Bounded: --max-s kills
everything; SIGTERM cleans up.

Usage:
  mixer_poc.py --backend alsa --device plughw:CARD=Device_1,DEV=0 \
      --video1 a.mp4 --video2 b.mp4 --sfx bells.mp3 [--cycles 5]
"""
import argparse, collections, math, os, queue, re, shutil, signal
import subprocess, sys, threading, time, wave

RATE, CH, SW = 48000, 2, 2
FRAME_PERIOD = 0.02                         # 20 ms
FRAME_BYTES = int(RATE * CH * SW * FRAME_PERIOD)
SILENCE = b"\0" * FRAME_BYTES
SAMPLES = FRAME_BYTES // SW

# Mix engines, best-first. Python 3.13 removed stdlib `audioop`
# (PEP 594) — numpy is the primary path (int32 accumulators, no
# overflow), `audioop` works on 3.13 via `pip install audioop-lts`,
# and a pure-python fallback keeps the PoC runnable anywhere.
try:
    import numpy as np
except ImportError:
    np = None
try:
    import audioop
except ImportError:
    audioop = None

def mix_engine():
    return "numpy" if np is not None else \
        ("audioop" if audioop else "pure-python")

BUSES = ("master", "character_voice", "character_media",
         "ambience", "sfx", "music")
DUCK_SOURCES = {"character_media", "character_voice"}  # duck owners
DUCK_PCT = 0.55            # non-dialogue bus cut — bells stay audible

stats = {"output_opens": 0, "writes": 0, "late_writes": 0,
         "aplay_underruns": 0, "src_underruns": 0,
         "limiter_events": 0, "bytes": 0, "errors": [],
         "out_peak": 0, "out_rss": 0.0}
lock = threading.Lock()

def note(err):
    with lock:
        stats["errors"].append(str(err))
    print(f"  !! {err}", flush=True)

def mul(frag, g):
    if audioop:
        return audioop.mul(frag, SW, g)
    a = memoryview(frag).cast("h")
    if a.format != "h" or a.itemsize != 2:
        a = a.cast("h")
    return b"".join(
        int(max(-32768, min(32767, int(s * g)))).to_bytes(
            2, "little", signed=True) for s in a)

def add(a, b):
    if audioop:
        return audioop.add(a, b, SW)
    x = memoryview(a).cast("h"); y = memoryview(b).cast("h")
    return b"".join(int(max(-32768, min(32767,
        x[i] + y[i]))).to_bytes(2, "little", signed=True)
        for i in range(len(x)))

def peak(frag):
    if audioop:
        return audioop.max(frag, SW)
    return max((abs(s) for s in memoryview(frag).cast("h")),
               default=1) or 1

def mix_frame(weighted):
    """Sum pre-gained source fragments into one s16le frame.
    weighted = [(frag_bytes, gain), ...].
    numpy: int32 accumulator (no wrap), soft-limit to 32767 then
    clip back to <i2. fallback: pairwise saturating add."""
    if np is not None:
        acc = np.zeros(SAMPLES, dtype=np.int32)
        for frag, g in weighted:
            acc += np.rint(
                np.frombuffer(frag, dtype="<i2").astype(
                    np.int32) * g).astype(np.int32)
        over = int(np.count_nonzero(np.abs(acc) > 32767))
        if over:
            # soft-limit: scale the frame so peaks land at full-scale
            scale = 32767.0 / float(np.abs(acc).max())
            acc = np.rint(acc * scale).astype(np.int32)
            stats["limiter_events"] += 1
        return np.clip(acc, -32768, 32767).astype("<i2").tobytes()
    frame = bytearray(SILENCE)
    peak_est = 0
    for frag, g in weighted:
        f = mul(frag, g)
        peak_est = min(65535, peak_est + peak(f))
        frame[:] = add(bytes(frame), f)
    if peak_est > 32767:
        frame = bytearray(mul(bytes(frame), 32767.0 / peak_est))
        stats["limiter_events"] += 1
    return bytes(frame)

# ---------------------------------------------------------------- source
class Source:
    """One logical cue: decoder thread → ring buffer of s16 frames."""
    _id = 0

    def __init__(self, path, bus, vol, loop=False,
                 fade_in_ms=0, fade_out_ms=0):
        Source._id += 1
        self.id = Source._id
        self.path, self.bus, self.vol = path, bus, vol
        self.loop, self.state = loop, "queued"
        self.fade_in_ms, self.fade_out_ms = fade_in_ms, fade_out_ms
        self.t0 = time.monotonic()
        self.stop_at = None               # monotonic when fading out
        self.buf = collections.deque()
        self.cap = 10                     # ~200 ms of decoded audio
        self.min_fill = 5                 # ~100 ms prebuffer before
                                          # consumption (startup gate)
        self.primed = False               # buf reached min_fill once
        self.done = threading.Event()
        self.eof = False                  # decoder reached end-of-file
        self.dec_err = None
        self.proc = None                  # ffmpeg child (for cleanup)
        self.thread = threading.Thread(
            target=self._decode, daemon=True)
        # per-source contribution diagnostics
        self.frames = 0                   # PCM frames consumed
        self.nz = 0                       # frames containing audio
        self.peak_in = 0                  # peak before gain
        self.peak_out = 0                 # peak after gain+duck
        self.recent_peak = 0              # last frame's post-gain peak
        self.rss = 0.0                    # sum of squares (RMS)
        self.underruns = 0                # genuine mid-stream starve
        self.fills = 0                    # priming silence frames

    def start(self):
        self.state = "playing"
        self.thread.start()
        print(f"  src#{self.id} START {self.bus} "
              f"{os.path.basename(self.path)} vol={self.vol:.2f}",
              flush=True)

    def _frames(self, path):
        if path.lower().endswith(".wav"):
            try:
                w = wave.open(path, "rb")
                try:
                    if (w.getframerate(), w.getsampwidth(),
                            w.getnchannels()) == (RATE, SW, CH):
                        while True:
                            d = w.readframes(RATE // 2)
                            if not d:
                                break
                            yield d
                        return
                finally:
                    w.close()
            except wave.Error:
                pass
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            raise RuntimeError("no ffmpeg and not a 48k s16 wav")
        # -nostdin + stdin=DEVNULL: ffmpeg's interactive command reader
        # puts an inherited tty into raw mode; a killed child never
        # restores it (the post-test "dead echo" corruption — `stty
        # sane` was the manual repair). Decoder children never read
        # terminal input, period.
        self.proc = subprocess.Popen(
            [ffmpeg, "-nostdin", "-v", "error", "-i", path,
             "-f", "s16le", "-acodec", "pcm_s16le",
             "-ar", str(RATE), "-ac", str(CH), "-"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        p = self.proc
        # stderr MUST be drained continuously — an undrained pipe
        # fills at ~64KB and blocks ffmpeg on write → decoder stalls
        # forever (physical finding: source stuck 'playing' with
        # accumulating underruns). Keep a bounded tail for errors.
        self._err_tail = bytearray()
        def _drain_err():
            try:
                for line in iter(p.stderr.readline, b""):
                    self._err_tail += line
                    del self._err_tail[:-8192]
            except Exception:
                pass
        threading.Thread(target=_drain_err, daemon=True).start()
        try:
            while True:
                if self.done.is_set():
                    return
                d = p.stdout.read(RATE * CH * SW // 2)
                if not d:
                    break
                yield d
            rc = p.wait(timeout=5)
            if rc != 0:
                err = bytes(self._err_tail).decode(
                    "utf8", "replace")[:200]
                raise RuntimeError(f"ffmpeg rc={rc}: {err}")
        finally:
            self.proc = None
            if p.poll() is None:
                p.kill()
                p.wait()

    def _decode(self):
        try:
            while not self.done.is_set():
                for chunk in self._frames(self.path):
                    if self.done.is_set():
                        return
                    for i in range(0, len(chunk) - FRAME_BYTES + 1,
                                   FRAME_BYTES):
                        self.buf.append(chunk[i:i + FRAME_BYTES])
                        while len(self.buf) > self.cap and \
                                not self.done.is_set():
                            time.sleep(0.005)   # backpressure
                if not self.loop:
                    break
        except Exception as e:
            self.dec_err = str(e)
            note(f"decoder src#{self.id}: {e}")
        finally:
            self.eof = True    # decoder exited — EOF, error or cancel

    def take(self):
        """Pull one 20 ms frame. Four outcomes:
          bytes   — a real frame
          "fill"  — priming: decoder is prebuffering (startup gate,
                    NOT starvation — contributes silence)
          None    — finished/cancelled (caller transitions state)
          "empty" — genuine mid-stream starvation → underrun"""
        if not self.primed:
            if len(self.buf) >= self.min_fill or self.eof:
                self.primed = True
            else:
                return "fill"           # still prebuffering
        if self.buf:
            return self.buf.popleft()
        if self.eof or self.dec_err or self.done.is_set() or \
                not self.thread.is_alive():
            return None     # finished/cancelled — caller transitions
        return "empty"      # playing but starved → underrun

    def gain(self, now):
        g = self.vol
        if self.fade_in_ms and self.stop_at is None:
            g *= min(1.0, (now - self.t0) * 1000 / self.fade_in_ms)
        if self.stop_at is not None:
            left = (self.stop_at - now) * 1000
            g *= max(0.0, left / max(self.fade_out_ms, 1))
        return g

    def fade_stop(self):
        if self.state == "playing":
            self.state = "stopping"
            self.stop_at = time.monotonic() + \
                self.fade_out_ms / 1000.0

# ---------------------------------------------------------------- output
class FakeSink:
    """Deterministic output for --selftest: counts writes, never
    blocks, no device needed."""
    def __init__(self):
        import io
        self.stdin = io.BytesIO()
        self.stderr = io.BytesIO()

    def wait(self, timeout=None):
        return 0

    def kill(self):
        pass


def open_output(backend, device, fake=False):
    """Single physical stream owner. Returns Popen or raises."""
    if fake:
        stats["output_opens"] += 1
        print("  output OPEN [fake]", flush=True)
        return FakeSink()
    if backend == "alsa":
        cmd = ["aplay", "-q", "-t", "raw", "-f", "S16_LE",
               "-r", str(RATE), "-c", str(CH)]
        if device:
            cmd += ["-D", device]
    else:
        if shutil.which("pw-cat"):
            cmd = ["pw-cat", "--playback", f"--rate={RATE}",
                   f"--channels={CH}", "--format=s16", "-"]
        elif shutil.which("pacat"):
            cmd = ["pacat", "--playback", "--format=s16le",
                   f"--rate={RATE}", f"--channels={CH}"]
        else:
            raise RuntimeError("no pw-cat/pacat for pipewire backend")
    p = subprocess.Popen(cmd, stdin=subprocess.PIPE,
                         stderr=subprocess.PIPE)
    stats["output_opens"] += 1
    print(f"  output OPEN [{backend}] {' '.join(cmd)}", flush=True)
    return p

def stderr_watch(proc):
    for line in iter(proc.stderr.readline, b""):
        s = line.decode("utf8", "replace")
        if re.search(r"underrun|xrun|broken", s, re.I):
            with lock:
                stats["aplay_underruns"] += 1
            print(f"  sink: {s.strip()}", flush=True)

# ---------------------------------------------------------------- engine
class Mixer:
    def __init__(self, backend, device, master=1.0):
        self.backend, self.device = backend, device
        self.master = master
        self.sources = {}
        self.history = []                 # sources that completed
        self.contrib_log = collections.deque(maxlen=20000)
        self.duck_override = {}           # bus -> pct (manual duck)
        self.running = False
        self.quit_when_idle = False       # set by scenario end
        self.tail_frames = 0
        self.out = None
        self.cycle_marks = []

    def finish(self):
        """Scenario complete — drain sources, write a short tail,
        exit. Bounded termination, not timeout-driven."""
        self.quit_when_idle = True

    def play(self, path, bus, vol, **kw):
        s = Source(path, bus, vol, **kw)
        self.sources[s.id] = s
        s.start()
        return s.id

    def set_vol(self, sid, vol):
        if sid in self.sources:
            self.sources[sid].vol = vol
            print(f"  src#{sid} vol -> {vol:.2f}", flush=True)

    def duck(self, bus, pct, hold_s=None):
        """Manual bus duck (audible step for PoC). hold_s=None = latch."""
        self.duck_override[bus] = pct
        print(f"  duck {bus} -> {pct:.0%}", flush=True)
        if hold_s:
            def rel():
                self.duck_override.pop(bus, None)
                print(f"  duck {bus} released", flush=True)
            threading.Timer(hold_s, rel).start()

    def stop(self, sid):
        s = self.sources.get(sid)
        if s:
            s.fade_stop()
            print(f"  src#{sid} STOP (fade {s.fade_out_ms}ms)",
                  flush=True)

    def _eff_gain(self, s, now):
        g = self.master * s.gain(now)
        if s.bus in self.duck_override:
            g *= 1.0 - self.duck_override[s.bus]
        elif s.bus not in DUCK_SOURCES and any(
                x.bus in DUCK_SOURCES and x.state == "playing"
                for x in self.sources.values()):
            g *= 1.0 - DUCK_PCT             # auto duck on dialogue
        return g

    def run(self, max_s, fake=False):
        self.out = open_output(self.backend, self.device, fake=fake)
        threading.Thread(target=stderr_watch, args=(self.out,),
                         daemon=True).start()
        self.running = True
        t_end = time.monotonic() + max_s
        next_w = time.monotonic()
        last_w = next_w
        try:
            while self.running and time.monotonic() < t_end:
                now = time.monotonic()
                weighted = []
                contributors = []
                for sid, s in list(self.sources.items()):
                    if s.state not in ("playing", "stopping"):
                        continue
                    frag = s.take()
                    if frag is None:
                        s.state = "finished"
                        s.done.set()
                        self.history.append(s)
                        print(f"  src#{sid} END {s.bus} "
                              f"frames={s.frames} nz={s.nz} "
                              f"underruns={s.underruns} "
                              f"fills={s.fills} "
                              f"peak_in={s.peak_in} "
                              f"peak_out={s.peak_out}", flush=True)
                        continue
                    if frag == "fill":
                        s.fills += 1        # priming — silence, not
                        continue            # starvation
                    if frag == "empty":
                        s.underruns += 1
                        stats["src_underruns"] += 1
                        continue
                    g = self._eff_gain(s, now)
                    s.frames += 1
                    pi = peak(frag)
                    s.peak_in = max(s.peak_in, pi)
                    s.recent_peak = int(pi * g)
                    if pi:
                        s.nz += 1
                    if np is not None:
                        a = np.frombuffer(frag, dtype="<i2")
                        s.rss += float(
                            np.square(a.astype(np.float64)).sum())
                    elif audioop:
                        s.rss += audioop.rms(frag, SW) ** 2
                    if g > 0.0:
                        s.peak_out = max(
                            s.peak_out, int(pi * g))
                        weighted.append((frag, g))
                        contributors.append(sid)
                    if s.state == "stopping" and \
                            now >= s.stop_at:
                        s.state = "finished"; s.done.set()
                self.contrib_log.append(contributors)
                frame = mix_frame(weighted)
                fp = peak(frame)
                stats["out_peak"] = max(stats["out_peak"], fp)
                stats["out_rss"] += fp * fp
                try:
                    self.out.stdin.write(frame)
                    self.out.stdin.flush()
                    stats["writes"] += 1
                    stats["bytes"] += len(frame)
                except (BrokenPipeError, OSError) as e:
                    note(f"output write failed: {e}")
                    break
                # Frame clock: one 20 ms frame per tick on EVERY sink —
                # real sinks also block on write, fake needs explicit
                # pacing or consumption outruns decode entirely.
                dt = time.monotonic() - last_w
                if dt > 0.06:
                    stats["late_writes"] += 1
                next_w += FRAME_PERIOD
                delay = next_w - time.monotonic()
                if delay > 0:
                    time.sleep(delay)
                elif delay < -FRAME_PERIOD:
                    next_w = time.monotonic()   # resync after a stall
                last_w = time.monotonic()
                idle = not self.sources or all(
                    s.state == "finished"
                    for s in self.sources.values())
                if self.quit_when_idle and idle:
                    self.tail_frames += 1
                    if self.tail_frames >= 10:   # ~200 ms drain tail
                        break
        finally:
            self.shutdown()

    def mark(self, name):
        self.cycle_marks.append(
            (name, dict(stats), len(self.sources)))

    def shutdown(self):
        self.running = False
        for s in self.sources.values():
            s.done.set()
            if s.proc and s.proc.poll() is None:
                s.proc.kill()
        if self.out:
            try:
                self.out.stdin.close()
                self.out.wait(timeout=3)
            except Exception:
                self.out.kill()
                try:
                    self.out.wait(timeout=2)
                except Exception:
                    pass
        print("  output CLOSED", flush=True)

# ---------------------------------------------------------------- scenario
def wait_end(mx, sid, timeout_s):
    """Block until source reaches 'finished' (or is gone). Returns
    True on natural completion, False on timeout — deterministic
    lifecycle verification, no fixed-duration assumptions."""
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout_s:
        s = mx.sources.get(sid)
        if s is None or s.state == "finished":
            return True
        time.sleep(0.05)
    return False

def scenario(mx, v1, v2, sfx, cycles):
    """The PoC A acceptance script on ONE open stream. Timing is
    driven by ACTUAL source completion (wait_end), not fixed sleeps —
    works for any asset length. Bells run at clearly-audible gain."""
    for c in range(cycles):
        print(f"\n=== cycle {c + 1}/{cycles} ===", flush=True)
        s1 = mx.play(v1, "character_media", 0.50)
        time.sleep(1.0)
        b = mx.play(sfx, "sfx", 0.65)       # bells clearly audible
        time.sleep(0.8)
        mx.set_vol(b, 0.90)                 # independent gain, louder
        time.sleep(0.8)
        mx.duck("sfx", 0.80, hold_s=1.2)    # audible duck + release
        time.sleep(1.6)
        if not wait_end(mx, b, 8):          # bells may END naturally
            mx.stop(b)                      # else remove mid-dialogue
            wait_end(mx, b, 2)
        wait_end(mx, s1, 15)                # dialogue completes fully
        s2 = mx.play(v2, "character_media", 0.50)
        wait_end(mx, s2, 15)                # full END before mark
        mx.mark(f"cycle-{c + 1}")
        mx.sources = {k: v for k, v in mx.sources.items()
                      if v.state != "finished"}
    mx.finish()                             # bounded drain+exit


DURATION_HINT = 9.0

def _mk_wav(path, hz, dur_s=1.0):
    import math
    import struct
    w = wave.open(path, "wb")
    w.setframerate(RATE); w.setsampwidth(SW); w.setnchannels(CH)
    w.writeframes(b"".join(
        struct.pack("<hh", int(6000 * math.sin(
            2 * math.pi * hz * i / RATE)),
                    int(6000 * math.sin(
            2 * math.pi * hz * i / RATE)))
        for i in range(int(RATE * dur_s))))
    w.close()

def selftest():
    """Deterministic regression: 3 synthetic WAVs + FakeSink with
    REAL frame-clock pacing. Asserts the same criteria physical
    commissioning demands: complete lifecycles, ONE open, ZERO
    underruns, actual overlapping contributions, gain/duck/fade
    behavior — run before any physical ALSA commissioning."""
    import tempfile
    fails = []

    # --- unit checks: gain ramps, fades, duck arithmetic -----------
    s = Source("/dev/null", "sfx", 0.5, fade_in_ms=100,
               fade_out_ms=100)
    g0 = s.gain(s.t0 + 0.0)                    # fade-in start ≈ 0
    g1 = s.gain(s.t0 + 0.05)                   # mid-ramp
    g2 = s.gain(s.t0 + 0.20)                   # past ramp
    if not (g0 <= g1 < g2 <= 0.5):
        fails.append(f"fade-in ramp broken: {g0} {g1} {g2}")
    s.stop_at = s.t0 + 1.0
    gs = s.gain(s.t0 + 0.95)          # 50ms left of 100ms fade → 50%
    if not (0.2 < gs < 0.3):
        fails.append(f"fade-out mid wrong: {gs} (expect ~0.25)")
    ge = s.gain(s.t0 + 0.999)         # fade essentially done
    if ge >= 0.05:
        fails.append(f"fade-out end wrong: {ge}")
    mxu = Mixer("fake", None, master=1.0)
    a_ = Source("x", "sfx", 1.0); a_.state = "playing"
    b_ = Source("y", "character_media", 1.0); b_.state = "playing"
    mxu.sources = {a_.id: a_, b_.id: b_}
    gd = mxu._eff_gain(a_, time.monotonic())
    if abs(gd - (1.0 - DUCK_PCT)) > 0.01:
        fails.append(f"auto-duck wrong: {gd} vs {1.0 - DUCK_PCT}")
    mxu.duck_override["sfx"] = 0.8
    if abs(mxu._eff_gain(a_, time.monotonic()) - 0.2) > 0.01:
        fails.append("manual duck override wrong")

    # --- integration: real-paced scenario on the fake sink ---------
    tmp = tempfile.mkdtemp(prefix="mm-poc-")
    v1, v2, sfx = (os.path.join(tmp, f"{n}.wav")
                   for n in ("v1", "v2", "sfx"))
    _mk_wav(v1, 330, 3.0); _mk_wav(v2, 550, 3.0)
    _mk_wav(sfx, 880, 3.0)          # long enough to overlap dialogue
    mx = Mixer("fake", None, master=0.8)
    scn = threading.Thread(target=scenario,
                           args=(mx, v1, v2, sfx, 1), daemon=True)
    t0 = time.monotonic()
    scn.start()
    mx.run(max_s=90, fake=True)
    elapsed = time.monotonic() - t0
    done = {s.id: s.state for s in mx.history}
    alive = [s.id for s in mx.sources.values()
             if s.state != "finished"]
    overlap = sum(1 for c in mx.contrib_log if len(c) >= 2)
    und = stats["src_underruns"]
    print(f"\n==== SELFTEST ==== elapsed={elapsed:.1f}s "
          f"writes={stats['writes']} opens={stats['output_opens']} "
          f"overlap_frames={overlap} underruns={und}")
    print(f"completed sources: {sorted(done)} unfinished: {alive}")
    checks = [
        ("bounded exit", elapsed < 90),
        ("single output open", stats["output_opens"] == 1),
        ("all 3 sources completed", len(done) == 3 and not alive),
        ("zero source underruns", und == 0),
        ("no errors", not stats["errors"]),
        ("writes paced", stats["writes"] > 50),
        ("sources actually overlapped", overlap > 10),
        ("sfx contributed", any(
            s.bus == "sfx" and s.peak_out > 0
            for s in mx.history)),
        ("dialogue contributed", any(
            s.bus == "character_media" and s.peak_out > 0
            for s in mx.history)),
    ]
    for name, cond in checks:
        print(f"  [{'OK' if cond else 'FAIL'}] {name}")
        if not cond:
            fails.append(name)
    ok = not fails
    print(f"RESULT selftest: {'PASS' if ok else 'FAIL'}"
          + ("" if ok else f"  ({'; '.join(fails)})"))
    sys.exit(0 if ok else 1)

def preflight(args):
    """Dependency check with actionable errors — runs before ANY
    media/output work."""
    errs, warns = [], []
    if np is None and audioop is None:
        warns.append(
            "no fast mixer: install one of "
            "`pip install numpy` (preferred) or "
            "`pip install audioop-lts` (Py3.13 audioop shim); "
            "falling back to pure-python mixing (slow)")
    for f in (args.video1, args.video2, args.sfx):
        if not f:
            errs.append("required: --video1/--video2/--sfx "
                        "(or --selftest)")
            break
        if not os.path.isfile(f):
            errs.append(f"missing media: {f}")
        elif not f.lower().endswith(".wav") and \
                shutil.which("ffmpeg") is None:
            errs.append(f"{f}: non-wav needs `ffmpeg` on PATH "
                        f"(sudo apt install ffmpeg)")
    if args.backend == "alsa" and shutil.which("aplay") is None:
        errs.append("backend alsa needs `aplay` "
                    "(alsa-utils)")
    if args.backend == "pipewire" and not (
            shutil.which("pw-cat") or shutil.which("pacat")):
        errs.append("backend pipewire needs `pw-cat` (pipewire-bin) "
                    "or `pacat` (pulseaudio-utils)")
    for w in warns:
        print(f"preflight WARN: {w}")
    if errs:
        for e in errs:
            print(f"preflight FAIL: {e}")
        sys.exit(2)

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--backend", choices=["alsa", "pipewire"],
                    default="alsa")
    ap.add_argument("--device",
                    default="plughw:CARD=Device_1,DEV=0")
    ap.add_argument("--video1")
    ap.add_argument("--video2")
    ap.add_argument("--sfx")
    ap.add_argument("--cycles", type=int, default=5)
    ap.add_argument("--max-s", type=float, default=240)
    ap.add_argument("--master", type=float, default=0.6)
    ap.add_argument("--selftest", action="store_true",
                    help="fake-sink regression, no hardware needed")
    a = ap.parse_args()
    if a.selftest:
        selftest()
    preflight(a)

    mx = Mixer(a.backend, a.device, master=a.master)
    print(f"PoC-A mixer: backend={a.backend} dev={a.device} "
          f"cycles={a.cycles} master={a.master} "
          f"mix={mix_engine()}", flush=True)
    def bye(*_):
        mx.running = False
    signal.signal(signal.SIGINT, bye)
    signal.signal(signal.SIGTERM, bye)

    scn = threading.Thread(target=scenario,
                           args=(mx, a.video1, a.video2, a.sfx,
                                 a.cycles), daemon=True)
    scn.start()
    mx.run(a.max_s)
    scn.join(timeout=5)

    und = stats["aplay_underruns"] + stats["src_underruns"]
    ok = (stats["output_opens"] == 1 and stats["writes"] > 0
          and not stats["errors"] and und <= 2)
    print("\n======== PoC-A STATS ========")
    print(f"mix engine   : {mix_engine()}")
    print(f"output_opens : {stats['output_opens']}  (must be 1)")
    print(f"writes       : {stats['writes']}  bytes={stats['bytes']}")
    print(f"underruns    : sink={stats['aplay_underruns']} "
          f"src={stats['src_underruns']} late={stats['late_writes']}")
    print(f"limiter      : {stats['limiter_events']} frames")
    _pk = max(1, stats["out_peak"])
    _rms = int((stats["out_rss"] /
                max(1, stats["writes"])) ** 0.5)
    print(f"output level : peak={stats['out_peak']} "
          f"({20 * math.log10(_pk / 32767.0):+.1f} dBFS) "
          f"rms~{_rms} "
          f"({20 * math.log10(max(1, _rms) / 32767.0):+.1f} dBFS)")
    print(f"errors       : {stats['errors'] or 'none'}")
    print("---- source contribution table ----")
    print(f"{'id':>3} {'bus':<16} {'state':<9} {'frames':>6} "
          f"{'nz':>6} {'undr':>4} {'pk_in':>6} {'pk_out':>6} "
          f"{'dBFS':>7} {'rms':>7}")
    seen = set()    # finished sources stay in mx.sources AND history
    for s in mx.history + list(mx.sources.values()):
        if s.id in seen:
            continue                    # dedupe (B2 reported doubles)
        seen.add(s.id)
        rms = int((s.rss / max(1, s.frames * SAMPLES)) ** 0.5)
        db = 20 * math.log10(max(1, s.peak_out) / 32767.0)
        extra = ""
        if getattr(s, "expected", None):
            extra += f" exp={s.expected}"
        if getattr(s, "start_offset_s", None):
            extra += f" off={s.start_offset_s:.3f}s"
        print(f"{s.id:>3} {s.bus:<16} {s.state:<9} {s.frames:>6} "
              f"{s.nz:>6} {s.underruns:>4} {s.peak_in:>6} "
              f"{s.peak_out:>6} {db:>6.1f} {rms:>7}{extra}")
    print(f"RESULT mixer[{a.backend}]: "
          f"{'PASS' if ok else 'FAIL'}")
    sys.exit(0 if ok else 1)

if __name__ == "__main__":
    main()
