"""Audio input providers for the Guest Interaction Engine.

A provider owns capture + voice-activity detection. It reports, on its
own capture thread, normalized frames to the engine via
`on_level(level_dbfs, speaking)` plus device lifecycle notices via
`on_device_event(kind, info)`. Providers NEVER decide interaction
outcomes — the engine's state machine owns that — and raw audio is
never persisted (RMS statistics only, buffers discarded per chunk).

Physical capture uses ALSA `arecord` + RMS-energy VAD: zero Python
package dependencies, native on Raspberry Pi OS, robust device
enumeration (`arecord -l`), and no PortAudio/C-extension builds. RMS
energy is sufficient for presence-of-speech detection — this sprint
explicitly excludes transcription/semantics.
"""

import logging
import math
import shutil
import struct
import subprocess
import threading
import time

log = logging.getLogger("runtime.interaction")

_FRAME_S = 0.05                     # 50 ms analysis cadence


class AudioInputProvider:
    """Pluggable capture source. Emits on_level / on_device_event."""
    name = "provider"
    simulated = False

    def __init__(self, cfg=None):
        cfg = cfg or {}
        self.on_level = None         # (level_dbfs, speaking) ->
        self.on_device_event = None  # (kind, info) ->
        self.ambient_dbfs = cfg.get("ambient_dbfs")
        self.sensitivity = float(cfg.get("sensitivity", 60))
        self.device = cfg.get("device")
        self.sample_rate = int(cfg.get("sample_rate", 16000))
        self.channels = int(cfg.get("channels", 1))
        self._open = False
        self._last_capture = None
        self._last_level = None
        self._calibrating = None     # {"until": ts, "samples": []}

    # -- VAD policy --------------------------------------------------------
    def threshold_dbfs(self):
        """Speech threshold = ambient + margin; sensitivity 0..100 maps
        to a 30dB..5dB margin above ambient."""
        base = self.ambient_dbfs if self.ambient_dbfs is not None else -60.0
        margin = 30.0 - (max(0.0, min(100.0, self.sensitivity)) * 0.25)
        return base + margin

    def _is_speaking(self, level_dbfs):
        return level_dbfs is not None and \
            level_dbfs >= self.threshold_dbfs()

    def _emit_level(self, level_dbfs):
        speaking = self._is_speaking(level_dbfs)
        cal = self._calibrating
        if cal is not None:
            cal["samples"].append(level_dbfs)
            if time.time() >= cal["until"]:
                self._finish_calibration()
        self._last_capture = time.time()
        self._last_level = level_dbfs
        if self.on_level:
            try:
                self.on_level(level_dbfs, speaking)
            except Exception:
                pass

    def _emit_device(self, kind, info=None):
        if self.on_device_event:
            try:
                self.on_device_event(kind, info or {})
            except Exception:
                pass

    def _finish_calibration(self):
        cal, self._calibrating = self._calibrating, None
        if cal is None:
            return
        samples = cal["samples"]
        if samples:
            # ambient = 75th percentile of frame energy (robust to a
            # stray noise during the window)
            s = sorted(samples)
            self.ambient_dbfs = s[int(len(s) * 0.75)]
        cb = cal.get("cb")
        if cb:
            try:
                cb(self.ambient_dbfs)
            except Exception:
                pass

    # -- interface ---------------------------------------------------------
    def open(self):
        self._open = True

    def close(self):
        self._open = False

    def devices(self):
        return []

    def select_device(self, device_id):
        self.device = device_id
        return {"selected": device_id}

    def calibrate(self, seconds=2.0, cb=None):
        """Ambient noise calibration — measure the room for `seconds`,
        set ambient_dbfs. Returns immediately; result via cb or status."""
        self._calibrating = {"until": time.time() + max(0.2, seconds),
                           "samples": [], "cb": cb}
        return {"calibrating": True, "seconds": seconds}

    def calibrating(self):
        return self._calibrating is not None

    def status(self):
        return {"provider": self.name, "simulated": self.simulated,
                "capturing": self._open, "device": self.device,
                "sample_rate": self.sample_rate,
                "channels": self.channels,
                "ambient_dbfs": self.ambient_dbfs,
                "threshold_dbfs": self.threshold_dbfs(),
                "sensitivity": self.sensitivity,
                "calibrating": self.calibrating(),
                "level_dbfs": self._last_level,
                "last_capture": self._last_capture}


# ---------------------------------------------------------------------------
# Simulated provider — deterministic, scriptable, clearly labelled
# ---------------------------------------------------------------------------

class SimulatedMicProvider(AudioInputProvider):
    """Scripted input for tests + the Studio Interaction Lab.

    `feed(level_dbfs, speaking)` injects one frame directly — tests
    drive the engine deterministically with it. The Lab uses
    `simulate_*` helpers, which queue a segment the tick thread plays
    back at the real capture cadence so timing behaviour matches the
    physical provider.
    """
    name = "simulated"
    simulated = True

    def __init__(self, cfg=None):
        super().__init__(cfg)
        if self.ambient_dbfs is None:
            self.ambient_dbfs = -55.0
        self._queue = []             # [(dbfs, seconds)] segments
        self._seg_left = 0.0
        self._seg_dbfs = -80.0
        self._fail = None
        self._tick_thread = None
        self._stop = threading.Event()

    def open(self):
        super().open()
        if not self._tick_thread:
            self._stop.clear()
            self._tick_thread = threading.Thread(
                target=self._tick, daemon=True, name="interaction-sim-mic")
            self._tick_thread.start()
        return {"provider": self.name}

    def close(self):
        super().close()
        self._stop.set()
        self._tick_thread = None

    def _tick(self):
        while not self._stop.wait(_FRAME_S):
            if self._fail:
                f, self._fail = self._fail, None
                self._emit_device("error", {"error": f})
                continue
            if self._seg_left <= 0 and self._queue:
                self._seg_dbfs, self._seg_left = self._queue.pop(0)
            if self._seg_left > 0:
                self._seg_left -= _FRAME_S
            self._emit_level(self._seg_dbfs)

    # -- deterministic injection (tests) -------------------------------------
    def feed(self, level_dbfs, speaking=None):
        """One frame, no thread involved — unit-test primitive.
        `speaking` accepted but ignored: the engine-facing VAD decision
        is recomputed from level vs threshold for fidelity."""
        self._emit_level(level_dbfs)

    def advance_silence(self, seconds):
        """Synchronous quiescent feed for tests (no wall-clock wait)."""
        self._emit_level(-80.0)

    # -- lab/test scripts -----------------------------------------------------
    def simulate_speech(self, ms=800, level_dbfs=-30.0):
        self._queue.append((level_dbfs, ms / 1000.0))
        return {"queued": "speech", "ms": ms}

    def simulate_silence(self, ms=2000):
        self._queue.append((-80.0, ms / 1000.0))
        return {"queued": "silence", "ms": ms}

    def simulate_response(self, speech_ms=800, trail_ms=1800):
        """A complete response: speech then the end-of-response silence."""
        self._queue.append((-30.0, speech_ms / 1000.0))
        self._queue.append((-80.0, trail_ms / 1000.0))
        return {"queued": "response",
                "speech_ms": speech_ms, "trail_ms": trail_ms}

    def simulate_timeout(self):
        return {"armed_no_input": True}   # nothing queued — engine times out

    def inject_failure(self, error="simulated device failure"):
        self._fail = error
        return {"failure_queued": error}

    def devices(self):
        return [{"id": "simulated-mic", "name": "Simulated microphone",
                 "simulated": True}]

    def status(self):
        st = super().status()
        st["queued_segments"] = len(self._queue)
        return st


# ---------------------------------------------------------------------------
# Physical provider — ALSA arecord subprocess + RMS-energy VAD
# ---------------------------------------------------------------------------

def arecord_devices():
    """Enumerate ALSA capture devices via `arecord -l`.
    Returns [{"id": "hw:X,Y", "name": ...}]."""
    if not shutil.which("arecord"):
        return []
    try:
        out = subprocess.run(["arecord", "-l"], capture_output=True,
                             text=True, timeout=10).stdout
    except Exception:
        return []
    devs = []
    for line in out.splitlines():
        line = line.strip()
        if not line.startswith("card "):
            continue
        try:
            card = int(line.split()[1].rstrip(":"))
            dev = int(line.split("device ")[1].split(":")[0])
            name = line.split("[")[1].split("]")[0] if "[" in line else line
        except (ValueError, IndexError):
            continue
        devs.append({"id": f"hw:{card},{dev}", "name": name.strip()})
    return devs


def rms_dbfs(pcm_bytes):
    """RMS level of a little-endian s16 PCM chunk in dBFS (<=0)."""
    n = len(pcm_bytes) // 2
    if not n:
        return -120.0
    samples = struct.unpack(f"<{n}h", pcm_bytes[:n * 2])
    energy = sum(s * s for s in samples) / n
    if energy <= 0:
        return -120.0
    return 20.0 * math.log10(math.sqrt(energy) / 32768.0)


class ArecordMicProvider(AudioInputProvider):
    """USB/ALSA capture via an `arecord` subprocess (S16_LE mono raw).

    Read thread consumes PCM at ~50 ms frames → RMS → dBFS → VAD.
    Device loss = arecord exits → report `disconnected` and retry the
    open on a backoff — a yanked USB mic degrades honestly and
    recovers when re-plugged, never wedges the engine.
    """
    name = "arecord"
    simulated = False

    def __init__(self, cfg=None):
        super().__init__(cfg)
        self._proc = None
        self._reader = None
        self._connected = False
        self._last_error = None
        self._reopen_at = 0.0
        self._stop = threading.Event()
        self._mgr = None

    # -- lifecycle -----------------------------------------------------------
    def available(self):
        return bool(shutil.which("arecord"))

    def open(self):
        if not self.available():
            self._last_error = "arecord not installed"
            self._emit_device("error", {"error": self._last_error})
            return {"provider": self.name, "available": False,
                    "error": self._last_error}
        super().open()
        self._stop.clear()
        self._mgr = threading.Thread(target=self._manage, daemon=True,
                                     name="interaction-mic")
        self._mgr.start()
        return {"provider": self.name}

    def close(self):
        super().close()
        self._stop.set()
        self._kill_proc()
        self._mgr = None

    def _kill_proc(self):
        p, self._proc = self._proc, None
        if p and p.poll() is None:
            try:
                p.terminate()
                p.wait(timeout=2)
            except Exception:
                try:
                    p.kill()
                except Exception:
                    pass

    def _manage(self):
        """Supervisor: (re)spawn arecord on failure/disconnect."""
        backoff = 1.0
        while not self._stop.is_set():
            if self._proc is None or self._proc.poll() is not None:
                if time.time() < self._reopen_at:
                    time.sleep(0.2)
                    continue
                if self._spawn():
                    backoff = 1.0
                    if not self._connected:
                        self._connected = True
                        self._emit_device("reconnected",
                                          {"device": self.device})
                else:
                    if self._connected:
                        self._connected = False
                        self._emit_device("disconnected",
                                          {"device": self.device})
                    elif self._last_error is None:
                        self._emit_device("disconnected",
                                          {"device": self.device})
                    self._reopen_at = time.time() + backoff
                    backoff = min(backoff * 2, 10.0)
                    continue
            time.sleep(0.2)

    def _spawn(self):
        dev = self.device or "default"
        args = ["arecord", "-q", "-D", dev, "-f", "S16_LE",
                "-r", str(self.sample_rate), "-c", str(self.channels),
                "-t", "raw"]
        try:
            self._proc = subprocess.Popen(
                args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        except OSError as e:
            self._last_error = str(e)
            self._proc = None
            return False
        self._reader = threading.Thread(
            target=self._read, args=(self._proc,), daemon=True,
            name="interaction-mic-read")
        self._reader.start()
        return True

    def _read(self, proc):
        frame_bytes = max(2, int(self.sample_rate * _FRAME_S)) * \
            2 * self.channels
        while not self._stop.is_set():
            try:
                chunk = proc.stdout.read(frame_bytes)
            except Exception:
                break
            if not chunk:
                break                       # arecord exited
            self._emit_level(rms_dbfs(chunk))
        # reader exit means the stream died — the supervisor reopens.
        self._connected = False

    # -- enumeration ---------------------------------------------------------
    def devices(self):
        return arecord_devices()

    def select_device(self, device_id):
        self.device = device_id
        if self._open:
            self._kill_proc()               # reopen on the new device
            self._reopen_at = time.time() + 0.5
        return {"selected": device_id}

    def status(self):
        st = super().status()
        st.update({
            "connected": self._connected,
            "arecord_available": self.available(),
            "devices": self.devices(),
            "last_error": self._last_error})
        return st
