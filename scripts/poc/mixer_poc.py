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
import argparse, collections, os, queue, re, shutil, signal
import subprocess, sys, threading, time, wave

RATE, CH, SW = 48000, 2, 2
FRAME_BYTES = RATE * CH * SW // 50          # 20 ms frames
SILENCE = b"\0" * FRAME_BYTES
SAMPLES = RATE * CH // 50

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
DUCK_PCT = 0.70                            # non-dialogue bus cut

stats = {"output_opens": 0, "writes": 0, "late_writes": 0,
         "aplay_underruns": 0, "src_underruns": 0,
         "limiter_events": 0, "bytes": 0, "errors": []}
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
        self.done = threading.Event()
        self.dec_err = None
        self.proc = None                  # ffmpeg child (for cleanup)
        self.thread = threading.Thread(
            target=self._decode, daemon=True)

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
        self.proc = subprocess.Popen(
            [ffmpeg, "-v", "error", "-i", path,
             "-f", "s16le", "-acodec", "pcm_s16le",
             "-ar", str(RATE), "-ac", str(CH), "-"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        p = self.proc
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
                err = p.stderr.read().decode("utf8", "replace")[:200]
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

    def take(self):
        """Pull one 20 ms frame or None (underrun/finished)."""
        if self.buf:
            return self.buf.popleft()
        if self.dec_err or (not self.thread.is_alive() and
                            not self.buf):
            return None     # finished — caller transitions state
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
def open_output(backend, device):
    """Single physical stream owner. Returns Popen or raises."""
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
        self.duck_override = {}           # bus -> pct (manual duck)
        self.running = False
        self.out = None
        self.cycle_marks = []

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

    def run(self, max_s):
        self.out = open_output(self.backend, self.device)
        threading.Thread(target=stderr_watch, args=(self.out,),
                         daemon=True).start()
        self.running = True
        t_end = time.monotonic() + max_s
        last_w = time.monotonic()
        try:
            while self.running and time.monotonic() < t_end:
                now = time.monotonic()
                weighted = []
                for sid, s in list(self.sources.items()):
                    if s.state not in ("playing", "stopping"):
                        continue
                    frag = s.take()
                    if frag is None:
                        s.state = "finished"
                        s.done.set()
                        print(f"  src#{sid} END {s.bus}", flush=True)
                        continue
                    if frag == "empty":
                        stats["src_underruns"] += 1
                        continue
                    g = self._eff_gain(s, now)
                    if g <= 0.0:
                        continue
                    weighted.append((frag, g))
                    if s.state == "stopping" and \
                            now >= s.stop_at:
                        s.state = "finished"; s.done.set()
                frame = mix_frame(weighted)
                try:
                    self.out.stdin.write(frame)
                    self.out.stdin.flush()
                    stats["writes"] += 1
                    stats["bytes"] += len(frame)
                except (BrokenPipeError, OSError) as e:
                    note(f"output write failed: {e}")
                    break
                dt = time.monotonic() - last_w
                if dt > 0.06:
                    stats["late_writes"] += 1
                last_w = time.monotonic()
                if not self.sources or all(
                        s.state == "finished"
                        for s in self.sources.values()):
                    time.sleep(0.01)        # idle tick, stream stays open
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
def scenario(mx, v1, v2, sfx, cycles):
    """The PoC A acceptance script, repeated `cycles` times on ONE
    open stream: dialogue + bells-in + vol adjust + duck + bells-out
    + next clip — all without reopening the output."""
    for c in range(cycles):
        print(f"\n=== cycle {c + 1}/{cycles} ===", flush=True)
        s1 = mx.play(v1, "character_media", 0.50)
        time.sleep(1.2)
        b = mx.play(sfx, "sfx", 0.30)
        time.sleep(1.5)
        mx.set_vol(b, 0.15)                 # independent gain
        time.sleep(0.8)
        mx.set_vol(b, 0.50)
        time.sleep(0.8)
        mx.duck("sfx", 0.85, hold_s=1.5)    # audible duck step
        time.sleep(2.0)
        mx.stop(b)                          # bells out, santa continues
        time.sleep(1.0)
        s2 = mx.play(v2, "character_media", 0.50)  # seamless next
        time.sleep(max(0, DURATION_HINT - 6.0))
        mx.mark(f"cycle-{c + 1}")
        for sid in (s1, s2, b):
            s = mx.sources.get(sid)
            if s and s.state != "finished":
                s.done.set()
        mx.sources.clear()
        time.sleep(0.3)

DURATION_HINT = 9.0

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
    ap.add_argument("--video1", required=True)
    ap.add_argument("--video2", required=True)
    ap.add_argument("--sfx", required=True)
    ap.add_argument("--cycles", type=int, default=5)
    ap.add_argument("--max-s", type=float, default=240)
    ap.add_argument("--master", type=float, default=0.6)
    a = ap.parse_args()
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
    print(f"errors       : {stats['errors'] or 'none'}")
    print(f"RESULT mixer[{a.backend}]: "
          f"{'PASS' if ok else 'FAIL'}")
    sys.exit(0 if ok else 1)

if __name__ == "__main__":
    main()
