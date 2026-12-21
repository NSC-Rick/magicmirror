"""Runtime unified PCM mixer — production port of the commissioned
PoC A/B2 architecture (tag poc-c-accepted, commit 80cee2e).

Architecture (physically validated on the Pi 5 + USB speaker):

- ONE aplay child owns the single physical PCM stream for the entire
  process lifetime. Every multi-client route to the hardware fails on
  this platform — mixing happens in-process, never in dmix/pulse.
- Independent MixSource decoders (ffmpeg → s16le/48k/stereo, wave
  fast-path for native files) feed a 20 ms frame loop.
- NumPy int32 accumulation + a soft-clip limiter protect the summed
  signal; the limiter is the FINAL stage, not a gain policy.
- Gain policy lives in AudioEngine (single volume authority): the
  mixer applies the per-source effective gain it is given — no
  independent duck/master policy here (PoC-internal duck() was a
  commissioning convenience and is deliberately not ported).
- `armed` + `start_offset_s` are the PoC-B2 predecode primitives:
  a media-embedded source yields silence until armed (video 'playing'
  event), and nonzero audio start_times become prepended silence so
  original media timing is preserved.
- Pause/resume preserves the logical position: a paused source
  contributes silence WITHOUT consuming its buffer — buffered audio
  and the sync relationship survive the pause.

Every child process: stdin=DEVNULL (never the tty), stderr drained on
a daemon thread (undrained stderr blocks ffmpeg at ~64 KB), bounded
termination, reaped on completion and shutdown.
"""

import collections
import io
import json
import logging
import os
import re
import shutil
import struct
import subprocess
import threading
import time
import wave
from datetime import datetime, timezone

log = logging.getLogger(__name__)

RATE = 48000
CH = 2
SW = 2
FRAME_MS = 20
SAMPLES = RATE * CH * FRAME_MS // 1000
FRAME_BYTES = SAMPLES * SW
FRAME_PERIOD = FRAME_MS / 1000.0
SILENCE = bytes(FRAME_BYTES)

try:
    import numpy as np
except ImportError:                       # pragma: no cover
    np = None
try:
    import audioop                        # removed in Python 3.13
except ImportError:
    audioop = None


def mix_engine():
    """Which frame-mix implementation is active — snapshot truth."""
    return "numpy" if np is not None else \
        ("audioop" if audioop else "pure-python")


def peak(frag):
    if np is not None:
        a = np.frombuffer(frag, dtype="<i2")
        return int(np.abs(a.astype(np.int32)).max(initial=0)) or 1
    if audioop:
        return audioop.max(frag, SW)
    return max((abs(s) for s in memoryview(frag).cast("h")),
               default=1) or 1


def _mul(frag, g):
    a = memoryview(frag).cast("h")
    return b"".join(
        struct.pack("<h", int(max(-32768, min(32767, int(s * g)))))
        for s in a)


def _sadd(a, b):
    x = memoryview(a).cast("h"); y = memoryview(b).cast("h")
    return b"".join(
        struct.pack("<h", int(max(-32768, min(32767, x[i] + y[i]))))
        for i in range(len(x)))


def mix_frame(weighted):
    """Sum pre-gained source fragments into one s16le frame.
    Returns (frame_bytes, limiter_active). numpy: int32 accumulator,
    soft-limit to full-scale then clip. Fallback: pairwise saturating
    add + peak-estimate soft limit."""
    if not weighted:
        return SILENCE, False
    if np is not None:
        acc = np.zeros(SAMPLES, dtype=np.int32)
        for frag, g in weighted:
            acc += np.rint(
                np.frombuffer(frag, dtype="<i2").astype(
                    np.int32) * g).astype(np.int32)
        peak_v = int(np.abs(acc).max())
        limited = peak_v > 32767
        if limited:
            acc = np.rint(acc * (32767.0 / peak_v)).astype(np.int32)
        return np.clip(acc, -32768, 32767).astype("<i2").tobytes(), \
            limited
    frame = bytearray(SILENCE)
    peak_est = 0
    for frag, g in weighted:
        f = _mul(frag, g)
        peak_est = min(65535, peak_est + peak(f))
        frame[:] = _sadd(bytes(frame), f)
    limited = peak_est > 32767
    if limited:
        frame = bytearray(_mul(bytes(frame), 32767.0 / peak_est))
    return bytes(frame), limited


# ------------------------------------------------------------------ probes
_probe_lock = threading.Lock()
_probe_last = {"path": None, "res": None}


def _probe_audio(path):
    """ONE ffprobe covering all attach-time audio fields — three
    sequential probes put ~150 ms (up to 15 s worst) inside the
    scene-transition lock window on the Pi. Results are memoized on
    the last probed path only: the attach calls all three helpers on
    one file back-to-back; asset files are immutable by path."""
    with _probe_lock:
        if _probe_last["path"] == path:
            return _probe_last["res"]
        res = {"present": None, "offset": 0.0, "frames": None,
               "media_ms": None}
        if shutil.which("ffprobe") is not None:
            try:
                r = subprocess.run(
                    ["ffprobe", "-v", "error", "-select_streams", "a:0",
                     "-show_entries",
                     "stream=codec_type,start_time,duration:format=duration",
                     "-of", "json", str(path)],
                    stdin=subprocess.DEVNULL,
                    capture_output=True, text=True, timeout=5)
                doc = json.loads(r.stdout or "{}")
                streams = doc.get("streams")
                st = streams[0] if streams else {}
                res["present"] = st.get("codec_type") == "audio"
                try:
                    v = st.get("start_time")
                    res["offset"] = max(0.0, float(v)) \
                        if v and v != "N/A" else 0.0
                except (TypeError, ValueError):
                    res["offset"] = 0.0
                try:
                    d = st.get("duration")
                    dur = float(d) if d and d != "N/A" else 0.0
                except (TypeError, ValueError):
                    dur = 0.0
                res["frames"] = int(dur * 50) if dur else None
                # Container duration covers video-only files too — the
                # deterministic length truth used to validate 'length'
                # events and seed the end-hold (no event ordering).
                try:
                    fd = (doc.get("format") or {}).get("duration")
                    fdur = float(fd) if fd and fd != "N/A" else 0.0
                except (TypeError, ValueError):
                    fdur = 0.0
                if not fdur:
                    fdur = dur
                res["media_ms"] = int(fdur * 1000) if fdur else None
            except Exception:
                pass
        _probe_last["path"], _probe_last["res"] = path, res
        return res


def audio_stream_present(path):
    """True when the media file carries an audio stream — decides
    whether a predecoded source is attached at all. None = unknown
    (do not claim either)."""
    return _probe_audio(path)["present"]


def audio_start_offset(path):
    """Embedded audio stream start_time (s). Offset > 0 means silence
    must precede the PCM so original media timing is preserved."""
    return _probe_audio(path)["offset"]


def audio_duration_frames(path):
    """Expected delivered PCM frames (duration * 50/s) for the
    frames-delivered-vs-expected sync metric, or None."""
    return _probe_audio(path)["frames"]


def media_duration_ms(path):
    """Container duration in ms — the file's own length truth, used to
    seed the tracker's duration before 'length' events arrive and to
    reject a stale LengthChanged carried over from a superseded item.
    None = unknown (ffprobe missing or probe failed)."""
    return _probe_audio(path)["media_ms"]


def cached_media_duration_ms(path):
    """Memoized media_duration_ms WITHOUT probing — never spawns
    ffprobe or scans PATH. For call sites where blocking is dangerous
    (the vlc executor: a wedged which()/subprocess is process-fatal).
    None when the path was not already probed this generation."""
    with _probe_lock:
        if _probe_last["path"] == path:
            return _probe_last["res"]["media_ms"]
        return None


def pcm_holders():
    """PIDs holding any /dev/snd/pcm* handle — cross-process truth for
    the single-owner invariant (the PCM fd lives in the aplay CHILD,
    not this process)."""
    holders = set()
    try:
        for pid in os.listdir("/proc"):
            if not pid.isdigit():
                continue
            try:
                for fd in os.listdir(f"/proc/{pid}/fd"):
                    try:
                        if os.readlink(
                                f"/proc/{pid}/fd/{fd}").startswith(
                                    "/dev/snd/pcm"):
                            holders.add(int(pid))
                    except OSError:
                        pass
            except OSError:
                pass
    except OSError:
        pass
    return holders


# ------------------------------------------------------------------ source
class MixSource:
    """One logical cue: decoder thread → bounded ring of s16 frames.

    armed=False (media-embedded audio) gates take() to silence until
    the video player reports Playing — the PoC-B2 co-start primitive.
    paused=True contributes silence without consuming the buffer —
    position and buffered audio are preserved across resume.
    """

    _id = 0

    def __init__(self, path, bus, vol=1.0, loop=False,
                 armed=True, start_offset_s=0.0,
                 frame_bytes=FRAME_BYTES):
        MixSource._id += 1
        self.id = MixSource._id
        self.path, self.bus = str(path), bus
        self.vol = float(vol)
        self.loop = bool(loop)
        self.armed = bool(armed)
        self.state = "queued"        # queued|playing|paused|stopping|finished
        self.t0 = time.monotonic()
        self.armed_at = None
        self.first_frame_at = None   # first real (non-fill) frame out
        self.buf = collections.deque()
        self.cap = 10                # ~200 ms decoded-ahead bound
        self.min_fill = 5            # ~100 ms prebuffer gate
        self.primed = False
        self.done = threading.Event()
        self.eof = False
        self._natural_eof = False   # stream genuinely exhausted —
                                    # distinct from decode-thread exit
        self.dec_err = None
        self.proc = None             # ffmpeg child (reaped on exit)
        self.expected_frames = None  # ffprobe duration → accounting
        # start_offset: prepend whole silence frames (PoC-B2 behavior)
        self._offset_frames = int(round(start_offset_s * 50))
        self._frame_bytes = frame_bytes
        self.thread = threading.Thread(
            target=self._decode, daemon=True,
            name=f"mix-src-{self.id}")
        # contribution diagnostics — Gate-B1 accounting: decoded is the
        # producer total, frames the delivered total, discarded the
        # post-cancel drained subset, end_reason why take() finished.
        self.frames = 0
        self.nz = 0
        self.decoded = 0
        self.discarded = 0
        self.end_reason = None
        self.peak_in = 0
        self.peak_out = 0
        self.rss = 0.0
        self.underruns = 0
        self.fills = 0
        self.held = 0                # paused-frame count

    def start(self):
        self.state = "playing"
        self.thread.start()

    def arm(self):
        """Release the armed gate — video player reached Playing."""
        if not self.armed:
            self.armed = True
            self.armed_at = time.monotonic()
            log.debug("src#%d armed (%s)", self.id,
                      os.path.basename(self.path))

    def cancel(self):
        self.done.set()

    def _iter_chunks(self):
        """Yield raw s16le/48k/stereo byte chunks for the source."""
        path = self.path
        if path.lower().endswith(".wav"):
            while True:
                try:
                    w = wave.open(path, "rb")
                except wave.Error:
                    break
                try:
                    if (w.getframerate(), w.getsampwidth(),
                            w.getnchannels()) != (RATE, SW, CH):
                        break           # non-native wav → ffmpeg
                    while True:
                        d = w.readframes(RATE // 2)
                        if not d:
                            break
                        yield d
                finally:
                    w.close()
                if not self.loop or self.done.is_set():
                    return
                continue                # wav loop: cheap re-open
        ffmpeg = shutil.which("ffmpeg")
        if ffmpeg is None:
            raise RuntimeError("no ffmpeg and not a 48k s16 wav")
        cmd = [ffmpeg, "-nostdin", "-v", "error"]
        if self.loop:
            cmd += ["-stream_loop", "-1"]   # gapless, ONE process
        cmd += ["-i", path, "-f", "s16le", "-acodec", "pcm_s16le",
                "-ar", str(RATE), "-ac", str(CH), "-"]
        self.proc = subprocess.Popen(
            cmd, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        from . import owned_procs as _procs
        _procs.REGISTRY.track(self.proc, "ffmpeg-decode")
        p = self.proc
        # stderr MUST drain continuously — an undrained pipe fills at
        # ~64 KB and blocks ffmpeg on write (physical finding).
        self._err_tail = bytearray()

        def _drain_err():
            try:
                for line in iter(p.stderr.readline, b""):
                    self._err_tail += line
                    del self._err_tail[:-8192]
            except Exception:
                pass
        threading.Thread(target=_drain_err, daemon=True,
                         name=f"mix-src-err-{self.id}").start()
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
            from . import owned_procs as _procs
            _procs.REGISTRY.untrack(p)
            if p.poll() is None:
                p.kill()
                p.wait()

    def _decode(self):
        gen = self._iter_chunks()
        natural = False
        try:
            for chunk in gen:
                if self.done.is_set():
                    return
                for i in range(0, len(chunk) - self._frame_bytes + 1,
                               self._frame_bytes):
                    self.buf.append(chunk[i:i + self._frame_bytes])
                    self.decoded += 1
                    while len(self.buf) > self.cap and \
                            not self.done.is_set():
                        time.sleep(0.005)   # backpressure bound
                if self.done.is_set():
                    return
            natural = True              # generator exhausted — the
        except Exception as e:          # stream genuinely ended
            self.dec_err = str(e)
            log.warning("decoder src#%d failed: %s", self.id, e)
        finally:
            # Closing the generator runs its inner finally — a paused
            # ffmpeg child (e.g. cancelled mid-stream) is reaped now,
            # not at GC time.
            gen.close()
            # eof means "decode thread exited" — NOT "stream ended".
            # _natural_eof distinguishes the two so a cancelled source
            # can never masquerade as a completed one in the END line.
            self._natural_eof = natural
            self.eof = True

    def take(self):
        """Pull one 20 ms frame. Outcomes:
          bytes   — a real frame
          "fill"  — priming/unarmed/paused: contributes silence
          None    — finished/cancelled (caller transitions state)
          "empty" — genuine mid-stream starvation → underrun"""
        if self.done.is_set():
            # Cancelled/stopped — drain whatever was decoded, then
            # report finished (PoC semantics: buffered frames are not
            # discarded; a stopped cue ends with a ≤200 ms tail).
            if self.buf:
                self.discarded += 1
                return self.buf.popleft()
            if self.end_reason is None:
                # Natural EOF/dec_err still win over the cancel that
                # reaped the source — but a source cancelled mid-stream
                # must report "cancelled", not "eof".
                self.end_reason = ("dec_err" if self.dec_err else
                                   "eof" if self._natural_eof else
                                   "cancelled")
            return None
        if not self.armed:
            return "fill"                # video not playing yet
        if self.state == "paused":
            self.held += 1
            return "fill"                # silence; buffer preserved
        if self._offset_frames > 0:
            self._offset_frames -= 1
            return SILENCE
        if not self.primed:
            if len(self.buf) >= self.min_fill or self.eof:
                self.primed = True
            else:
                return "fill"            # still prebuffering
        if self.buf:
            if self.first_frame_at is None:
                # observational only — gate-release→first-audible-frame
                # latency for the long-uptime AV-sync investigation
                self.first_frame_at = time.monotonic()
            return self.buf.popleft()
        if self.eof or self.dec_err or not self.thread.is_alive():
            if self.end_reason is None:
                self.end_reason = ("dec_err" if self.dec_err else
                                   "eof" if self._natural_eof else
                                   "decoder-dead")
            return None
        return "empty"

    def position_frames(self):
        """Frames the consumer has actually pulled — the logical PCM
        position (pause/resume safe)."""
        return self.frames


class NullOutput:
    """Deterministic output for tests — counts writes, never blocks,
    no device. Interface-compatible with OutputStream."""
    name = "null"

    def __init__(self):
        self.stdin = io.BytesIO()
        self.stderr = io.BytesIO()
        self.closed = False
        self.writes = 0

    def write(self, frame):
        self.writes += 1
        self.stdin.write(frame)

    def queued_ms(self):
        return None          # no real queue — honest None, not 0

    def alive(self):
        return not self.closed

    def close(self, grace_s=None):
        self.closed = True


def alsa_pcm_status(device=None):
    """Read kernel-side ALSA playback state via /proc/asound — the only
    honest hardware-queue evidence available while aplay owns the PCM
    fd (we cannot call snd_pcm_delay on a fd we don't own).

    Returns {card, pcm, sub, state, delay_frames, avail_frames,
             avail_max_frames, hw_ptr, appl_ptr, tstamp} for the busiest
    matching subdevice, or None where unsupported/unreadable. Every
    field is kernel-measured, never estimated."""
    if not device or "CARD=" not in device:
        return None
    import glob
    m = re.search(r"CARD=([^,\s]+)", device)
    dm = re.search(r"DEV=(\d+)", device)
    if not m:
        return None
    card, dev = m.group(1), dm.group(1) if dm else None
    base = f"/proc/asound/{card}/pcm{dev or '*'}p/sub*/status"
    best = None
    for path in glob.glob(base):
        try:
            txt = open(path, encoding="utf8",
                       errors="replace").read()
        except OSError:
            continue
        st = {}
        for line in txt.splitlines():
            k, _, v = line.strip().partition(":")
            k = k.strip()
            if k in ("state", "delay", "avail", "avail_max",
                     "hw_ptr", "appl_ptr", "tstamp"):
                st[k] = v.strip()
        if not st:
            continue
        running = st.get("state") == "RUNNING"
        if best is None or (running and best[1].get("state") !=
                            "RUNNING"):
            best = (path, st)
    if not best:
        return None
    path, st = best
    def _i(k):
        try:
            return int(st.get(k) or "0")
        except ValueError:
            return None
    return {
        "proc": path, "state": st.get("state"),
        "delay_frames": _i("delay"), "avail_frames": _i("avail"),
        "avail_max_frames": _i("avail_max"),
        "hw_ptr": _i("hw_ptr"), "appl_ptr": _i("appl_ptr"),
        "tstamp": st.get("tstamp")}


class OutputStream:
    """Single-owner ALSA output — ONE aplay child for the process
    lifetime (the physically proven route; every multi-client path is
    silent on the commissioned hardware)."""

    name = "alsa"

    def __init__(self, device, rate=RATE, channels=CH,
                 on_underrun=None):
        self.device = device
        self.rate = rate
        self.channels = channels
        self.proc = None
        self.on_underrun = on_underrun
        self.open_count = 0
        self.opened_at_mono = None
        self.opened_at_wall = None
        self.open()

    def open(self):
        aplay = shutil.which("aplay")
        if not aplay:
            raise RuntimeError("aplay not on PATH (alsa-utils)")
        cmd = [aplay, "-q", "-t", "raw", "-f", "S16_LE",
               "-r", str(self.rate), "-c", str(self.channels)]
        if self.device:
            cmd += ["-D", self.device]
        p = subprocess.Popen(
            cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE)
        threading.Thread(target=self._watch_stderr, args=(p,),
                         daemon=True, name="alsa-out-err").start()
        self.proc = p
        from . import owned_procs as _procs
        _procs.REGISTRY.track(p, "aplay-out")
        self.open_count += 1
        self.opened_at_mono = time.monotonic()
        self.opened_at_wall = time.time()
        log.info("audio output OPEN #%d (%s)", self.open_count,
                 " ".join(cmd))

    def _watch_stderr(self, p):
        try:
            for line in iter(p.stderr.readline, b""):
                s = line.decode("utf8", "replace")
                if re.search(r"underrun|xrun|broken", s, re.I):
                    log.warning("alsa sink: %s", s.strip())
                    if self.on_underrun:
                        self.on_underrun(s.strip())
                else:
                    log.debug("aplay: %s", s.strip())
        except Exception:
            pass

    @property
    def stdin(self):
        return self.proc.stdin

    def queued_bytes(self):
        """Bytes sitting unread inside the aplay stdin pipe — the
        producer-side backlog (Linux FIONREAD). This is MEASURED
        pending-output evidence: queued PCM lands between the mixed
        frame and the ALSA hardware queue, i.e. added output latency.
        None where the platform cannot measure it."""
        p = self.proc
        if p is None or p.stdin is None:
            return None
        try:
            import array
            import fcntl
            import termios
            buf = array.array("i", [0])
            fcntl.ioctl(p.stdin.fileno(), termios.FIONREAD, buf, True)
            return int(buf[0])
        except Exception:
            return None

    def queued_ms(self):
        qb = self.queued_bytes()
        if qb is None:
            return None
        return qb / (self.rate * self.channels * 2) * 1000.0

    def pipe_writable(self):
        """Kernel truth: the pipe has room for one more write right
        now. False = the pipe buffer is FULL — a steady False means
        submissions are hardware-paced through a saturated queue."""
        p = self.proc
        if p is None or p.stdin is None:
            return None
        try:
            import select
            _, w, _ = select.select([], [p.stdin], [], 0)
            return bool(w)
        except Exception:
            return None

    def info(self):
        """Stream identity + queue evidence for diagnostics/reporting."""
        qb = self.queued_bytes()
        rate_bytes = self.rate * self.channels * 2
        return {
            # session-unique stream identity — the Mixer stamps
            # stream_serial from its lifetime open counter; a new
            # native stream must NEVER repeat an id within a runtime
            # (R0117 reported stream_id=1 after a successful reopen)
            "stream_id": getattr(self, "stream_serial",
                                 self.open_count),
            "open_count": self.open_count,
            "pid": self.proc.pid if self.proc else None,
            "device": self.device,
            "rate": self.rate,
            "channels": self.channels,
            "opened_at": (datetime.fromtimestamp(
                self.opened_at_wall, tz=timezone.utc).isoformat()
                if self.opened_at_wall else None),
            "stream_uptime_s": (round(
                time.monotonic() - self.opened_at_mono, 1)
                if self.opened_at_mono else None),
            "pipe_queue_bytes": qb,
            "pipe_queue_ms": (round(qb / rate_bytes * 1000.0, 1)
                              if qb is not None else None),
            "pipe_writable": self.pipe_writable(),
            "alsa": alsa_pcm_status(self.device),
            "alive": self.alive(),
        }

    def alive(self):
        return self.proc is not None and self.proc.poll() is None

    def close(self, grace_s=3.0):
        p, self.proc = self.proc, None
        if p is None:
            return
        from . import owned_procs as _procs
        try:
            p.stdin.close()
            p.wait(timeout=grace_s)
        except Exception:
            try:
                p.kill()
                p.wait(timeout=2)
            except Exception:
                pass
        finally:
            _procs.REGISTRY.untrack(p)
        log.info("audio output CLOSED")


# ------------------------------------------------------------------ mixer
class Mixer:
    """20 ms frame loop: take each source, apply engine-provided gain,
    sum, limit, write to the single output stream.

    output_factory(device) -> output object with .stdin.write +
    .alive() + .close() — injectable for tests (NullOutput).
    The output stays OPEN for the process lifetime (idle ticks write
    silence) — one ALSA connection throughout, per acceptance.
    """

    def __init__(self, device=None, output_factory=None,
                 reopen_cooldown_s=5.0, now=None,
                 device_resolver=None, commissioned=False):
        self.device = device
        self._output_factory = output_factory or (
            lambda dev: OutputStream(dev))
        # device_resolver(): non-blocking single-shot spec re-resolution
        # -> (resolved_id, info); called on every reopen so a usb:/CARD=
        # commissioned spec tracks post-boot enumeration. commissioned:
        # the device is deliberately chosen — NEVER substitute 'default'
        # for absent commissioned hardware (the cold-boot defect).
        self._device_resolver = device_resolver
        self._commissioned = bool(commissioned)
        self._now = now or time.monotonic
        self.sources = {}
        self.history = []
        self.out = None
        self.running = False
        self._stop = threading.Event()
        self._thread = None
        self._lock = threading.RLock()
        # output supervision — bounded exponential backoff, honest
        # counters, throttled logging (70-identical-error defect)
        self.reopen_cooldown_s = float(reopen_cooldown_s)
        self._reopen_at = 0.0
        self._reopen_wait = self.reopen_cooldown_s
        self.reopens = 0               # supervisor-initiated reopens
        self.reopen_failures = 0       # consecutive failed/absent reopens
        self.device_switches = 0       # resolved-id changes via resolver
        self.manual_reopens = 0        # operator-initiated reopens
        self._manual_reopen = False    # reopen-in-flight guard
        self.last_output_error = None
        # instrumentation (names mirror the PoC acceptance matrix)
        self.stats = {"output_opens": 0, "writes": 0, "late_writes": 0,
                      "write_gap_max_ms": 0.0,
                      "sink_underruns": 0, "src_underruns": 0,
                      "limiter_events": 0, "errors": [],
                      "out_peak": 0, "bytes": 0,
                      # sink-queue backlog evidence (long-uptime AV-sync
                      # investigation): pipe occupancy measured each
                      # write tick; *_win = exec-window max, reset by
                      # the report recorder
                      "pipe_queue_ms": None, "pipe_queue_max_ms": 0.0,
                      "pipe_queue_max_ms_win": 0.0,
                      "pipe_full_writes": 0,
                      "alsa_delay_ms": None, "alsa_delay_max_ms": 0.0,
                      "alsa_delay_max_ms_win": 0.0,
                      "silence_skips": 0}
        # bounded-queue write regulator — the long-uptime AV-sync fix
        # (R0115-R0117). >0: GENERATED idle-silence frames (no
        # contributing source) are not submitted while the sink queue
        # already holds more than this many ms of PCM; authored frames
        # are ALWAYS written. The engine seeds this from config
        # (audio.sink_queue_cap_ms, shipped 40); 0 restores pre-fix
        # behavior for rollback.
        self.sink_queue_cap_ms = 0.0
        self._alsa_probe_tick = 0
        self.engine = mix_engine()

    # ------------------------------------------------------------- output
    def open_output(self):
        if self._commissioned and self.device is None:
            # Commissioned hardware absent — the mixer WAITS (supervisor
            # retries) instead of silently substituting the unrelated
            # 'default' device. Not counted as an open attempt. A stale
            # dead stream is dropped so `out is None` truthfully
            # signals "hardware absent".
            self.last_output_error = \
                "commissioned audio device not enumerated"
            if self.out is not None:
                try:
                    self.out.close()
                except Exception:
                    pass
                self.out = None
            return
        self.out = self._output_factory(self.device)
        self.stats["output_opens"] += 1
        # session-unique stream identity across reopens — the output
        # instance's own open_count resets with each new object
        try:
            self.out.stream_serial = self.stats["output_opens"]
        except Exception:
            pass

    def reopen_output(self):
        """Diagnostic isolation lever (P1B): tear down and re-create the
        single-owner aplay stream while the media player stays up —
        resets the queued backlog WITHOUT a runtime restart. Idle-only
        by contract: refused while any source is live, because killing
        the stream mid-frame would cut real audio."""
        live = [s for s in self.sources.values()
                if s.state in ("playing", "paused", "stopping")]
        if live:
            return {"reopened": False, "reason": "sources_active",
                    "live_sources": [s.id for s in live]}
        # The write loop sees the dead stream between close() and
        # open_output() — without the guard the supervisor fires its
        # OWN reopen in that window (R0117: one operator reopen
        # recorded output_opens=3/reopens=2 — a race, not two resets)
        self._manual_reopen = True
        try:
            if self.out is not None:
                try:
                    self.out.close()
                except Exception:
                    pass
            self._re_resolve()
            try:
                self.open_output()
                if self.out is None:
                    return {"reopened": False,
                            "reason": self.last_output_error}
                self.manual_reopens += 1
                return {"reopened": True,
                        "stream_id": getattr(
                            self.out, "stream_serial",
                            getattr(self.out, "open_count", None))}
            except Exception as e:
                self.last_output_error = str(e)
                return {"reopened": False, "reason": str(e)}
        finally:
            self._manual_reopen = False

    def reset_window_stats(self):
        """Recorder hook — zero the per-execution maxima so a run's
        report measures ITS window, never a lifetime peak."""
        for k in ("pipe_queue_max_ms_win", "alsa_delay_max_ms_win"):
            self.stats[k] = 0.0

    def _re_resolve(self):
        """Re-resolve the commissioned spec against THIS enumeration —
        USB card names (Device/Device_1) are enumeration-order
        dependent, so a stale resolved id is corrected here and usb:
        specs track identity across renumbering. Mixes/GAINs/buses are
        untouched: only `self.device` (which aplay -D gets) changes."""
        if self._device_resolver is None:
            return
        try:
            rid, info = self._device_resolver()
        except Exception as e:
            self.last_output_error = \
                f"device re-resolution failed: {e}"
            return                      # keep last-known device
        if rid != self.device:
            log.info("audio output re-resolved %r → %r (%s)",
                     self.device, rid, (info or {}).get("reason"))
            self.device = rid
            self.device_switches += 1
        elif rid is None and self.device is None:
            pass                        # still absent — note stays

    def _maybe_reopen(self):
        """Bounded reopen — exponential backoff (cooldown → 60s cap)
        between attempts, commissioned spec re-resolved each attempt.
        Failures after the 3rd are logged only every 10th attempt —
        never a 70-line identical error stream."""
        if self._manual_reopen:
            return             # operator reopen owns this window
        now = self._now()
        if now < self._reopen_at:
            return
        self._reopen_at = now + self._reopen_wait
        self._re_resolve()
        try:
            self.open_output()
            if self.out is None:
                # commissioned hardware absent — waiting, not failing
                self.reopen_failures += 1
                if self.reopen_failures <= 3 or \
                        self.reopen_failures % 10 == 0:
                    log.warning("audio output waiting for commissioned "
                                "device (attempt %d): %s",
                                self.reopen_failures,
                                self.last_output_error)
                self._reopen_wait = min(
                    self._reopen_wait * 1.5, 60.0)
                return
            self.reopens += 1
            if self.reopen_failures:
                log.warning(
                    "audio output RECOVERED on %r after %d "
                    "missed attempts (reopen %d)",
                    self.device, self.reopen_failures, self.reopens)
            else:
                log.warning("audio output reopened (attempt %d)",
                            self.reopens)
            self.last_output_error = None
            self.reopen_failures = 0
            self._reopen_wait = self.reopen_cooldown_s
        except Exception as e:
            self.last_output_error = str(e)
            self.reopen_failures += 1
            if self.reopen_failures <= 3 or \
                    self.reopen_failures % 10 == 0:
                log.error("audio output reopen failed "
                          "(consecutive %d): %s",
                          self.reopen_failures, e)
            self._reopen_wait = min(
                self._reopen_wait * 1.5, 60.0)

    # ------------------------------------------------------------- sources
    def add(self, source):
        with self._lock:
            self.sources[source.id] = source
        source.start()
        return source.id

    def remove(self, sid):
        s = self.sources.pop(sid, None)
        if s:
            s.cancel()
        return s

    def set_gain(self, sid, vol):
        s = self.sources.get(sid)
        if s is not None:
            s.vol = float(vol)

    def get(self, sid):
        return self.sources.get(sid)

    # ------------------------------------------------------------- loop
    def start(self):
        if self.out is None:
            self.open_output()
        if self._thread and self._thread.is_alive():
            return
        self.running = True
        self._thread = threading.Thread(
            target=self._loop, daemon=True, name="pcm-mixer")
        self._thread.start()

    def _loop(self):
        next_w = self._now()
        last_w = next_w
        while not self._stop.is_set():
            now = self._now()
            weighted = []
            with self._lock:
                items = list(self.sources.items())
            for sid, s in items:
                if s.state not in ("playing", "paused", "stopping"):
                    continue
                frag = s.take()
                if frag is None:
                    s.state = "finished"
                    s.done.set()
                    with self._lock:
                        self.sources.pop(sid, None)
                        self.history.append(s)
                    if s.dec_err:
                        self.stats["errors"].append(
                            f"src#{sid}: {s.dec_err}")
                    log.info("src#%d END %s frames=%d underruns=%d "
                             "decoded=%d nz=%d armed=%s fills=%d "
                             "held=%d discarded=%d reason=%s",
                             sid, s.bus, s.frames, s.underruns,
                             s.decoded, s.nz, s.armed, s.fills,
                             s.held, s.discarded, s.end_reason)
                    continue
                if frag == "fill":
                    s.fills += 1
                    continue
                if frag == "empty":
                    s.underruns += 1
                    self.stats["src_underruns"] += 1
                    continue
                g = s.vol
                s.frames += 1
                pi = peak(frag)
                s.peak_in = max(s.peak_in, pi)
                if pi:
                    s.nz += 1
                    s.peak_out = max(s.peak_out, int(pi * g))
                if g > 0.0:
                    weighted.append((frag, g))
            frame, limited = mix_frame(weighted)
            if limited:
                self.stats["limiter_events"] += 1
            fp = peak(frame)
            self.stats["out_peak"] = max(self.stats["out_peak"], fp)
            out = self.out
            qprobe = getattr(out, "queued_ms", None)
            qms = qprobe() if qprobe else None
            if qms is not None:
                self.stats["pipe_queue_ms"] = round(qms, 1)
                if qms > self.stats["pipe_queue_max_ms"]:
                    self.stats["pipe_queue_max_ms"] = round(qms, 1)
                if qms > self.stats["pipe_queue_max_ms_win"]:
                    self.stats["pipe_queue_max_ms_win"] = round(qms, 1)
                wprobe = getattr(out, "pipe_writable", None)
                if wprobe is not None and wprobe() is False:
                    # writes hardware-paced through a saturated pipe —
                    # the accumulating-backlog signature
                    self.stats["pipe_full_writes"] += 1
            self._alsa_probe_tick += 1
            if self._alsa_probe_tick % 10 == 0 and out is not None:
                st = alsa_pcm_status(getattr(out, "device", None))
                if st and st.get("delay_frames") is not None:
                    dms = (st["delay_frames"] /
                           (getattr(out, "rate", 48000) * 1.0)) * 1e3
                    self.stats["alsa_delay_ms"] = round(dms, 1)
                    if dms > self.stats["alsa_delay_max_ms"]:
                        self.stats["alsa_delay_max_ms"] = round(dms, 1)
                    if dms > self.stats["alsa_delay_max_ms_win"]:
                        self.stats["alsa_delay_max_ms_win"] = \
                            round(dms, 1)
            # bounded-queue regulator: only ever suppresses GENERATED
            # idle silence (no contributing source this tick). An
            # authored frame — even one that decodes to zeros — lands
            # in `weighted` and is ALWAYS written; the cap can never
            # drop authored audio, only the mixer's own keep-alive
            # padding. While suppressed the sink drains the queued
            # backlog at hardware rate; production resumes the tick
            # the queue falls below the cap.
            skip = (self.sink_queue_cap_ms > 0 and not weighted
                    and qms is not None and qms >
                    self.sink_queue_cap_ms)
            if out is not None and out.alive() and not skip:
                try:
                    out.stdin.write(frame)
                    out.stdin.flush()
                    self.stats["writes"] += 1
                    self.stats["bytes"] += len(frame)
                except (BrokenPipeError, OSError) as e:
                    self.last_output_error = str(e)
                    self.stats["errors"].append(
                        f"output write: {e}")
                    log.error("audio output write failed: %s", e)
            elif skip:
                self.stats["silence_skips"] += 1
            else:
                self._maybe_reopen()
            # 20 ms frame clock — explicit pacing (the sink's stdin
            # buffer is not a reliable clock on its own).
            dt = self._now() - last_w
            if dt > 0.06:
                self.stats["late_writes"] += 1
            # observational — worst write-loop gap over the process
            # lifetime; pacing drift here is the long-uptime sync
            # suspect, and a single stall must be visible in the
            # snapshot, not averaged away
            gap_ms = dt * 1e3
            if gap_ms > self.stats["write_gap_max_ms"]:
                self.stats["write_gap_max_ms"] = round(gap_ms, 1)
            next_w += FRAME_PERIOD
            delay = next_w - self._now()
            if delay > 0:
                self._stop.wait(delay)
            elif delay < -FRAME_PERIOD:
                next_w = self._now()       # resync after a stall
            last_w = self._now()
        self.running = False

    # ------------------------------------------------------------- lifecycle
    def stop_all(self):
        with self._lock:
            sources = list(self.sources.values())
        for s in sources:
            s.cancel()

    def finish(self, drain_s=0.2):
        """Bounded teardown: cancel sources, drain a short tail,
        close the output, reap children. Total bound ~3s."""
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2.0)
        self.stop_all()
        if self.out is not None:
            self.out.close(grace_s=3.0)
            self.out = None
        # join decoder threads — bounded; children were killed above
        for s in self.history + list(self.sources.values()):
            if s.thread.is_alive():
                s.thread.join(timeout=1.0)
        self.running = False

    # ------------------------------------------------------------- info
    def snapshot(self):
        with self._lock:
            sources = [self._src_row(s) for s in self.sources.values()]
            hist = self.history[-20:]
        info = None
        if self.out is not None:
            try:
                info = (self.out.info()
                        if hasattr(self.out, "info") else
                        {"alive": self.out.alive(),
                         "stream_id": getattr(
                             self.out, "stream_serial",
                             getattr(self.out, "open_count", None))})
            except Exception:
                info = {"error": "info failed"}
        return {
            "engine": self.engine,
            "device": self.device,
            "commissioned": self._commissioned,
            "output_open": bool(self.out and self.out.alive()),
            "output": info,
            "output_opens": self.stats["output_opens"],
            "reopens": self.reopens,
            "reopen_failures": self.reopen_failures,
            "device_switches": self.device_switches,
            "manual_reopens": self.manual_reopens,
            "last_output_error": self.last_output_error,
            "sink_queue_cap_ms": self.sink_queue_cap_ms,
            "running": self.running,
            "sources": sources,
            "history": [self._src_row(s) for s in hist],
            "stats": {k: (list(v) if isinstance(v, list) else v)
                      for k, v in self.stats.items()},
        }

    @staticmethod
    def _src_row(s):
        arm_to_frame = (None if s.armed_at is None or
                        s.first_frame_at is None else
                        round((s.first_frame_at - s.armed_at) * 1e3, 1))
        return {"id": s.id, "bus": s.bus, "path": s.path,
                "arm_to_first_frame_ms": arm_to_frame,
                "state": s.state, "armed": s.armed, "loop": s.loop,
                "frames": s.frames, "expected": s.expected_frames,
                "decoded": s.decoded, "discarded": s.discarded,
                "end_reason": s.end_reason,
                "buffered": len(s.buf), "primed": s.primed,
                "nz": s.nz, "underruns": s.underruns,
                "fills": s.fills, "held": s.held,
                "peak_in": s.peak_in, "peak_out": s.peak_out,
                "vol": round(s.vol, 3), "error": s.dec_err}
