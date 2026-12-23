"""Playback-integrity diagnostic — passive compositor darkness probe.

Optional, asynchronous, disabled-by-default black-flash measurement
(Tier B of the R0351 follow-up). A bounded worker samples the real
composited frame via `grim -t ppm -` at a configurable rate, classifies
episodes of screen darkness against the playback tracker context, and
emits `black_episode` events correlated to exec/scene/asset identity.

Honesty contract: this measures what the COMPOSITOR shows. If libVLC
renders through a hardware plane the compositor can't composite,
darkness here is compositor darkness — physical display truth is only
established by the camera validation path (see docs). Coverage and
availability are always reported; an incapable or failed sampler
reports 'unavailable'/'degraded', never zero flashes.

The worker owns everything: one daemon thread, a fixed ring buffer,
episode-only event writes, and a subprocess timeout so a wedged grim
can never stall a capture slot. Nothing touches playback-critical
threads — the only shared reads are the tracker snapshot (µs, locked)
and the event log (append-only).
"""

import logging
import shutil
import subprocess
import threading
import time
from collections import deque

import numpy as np

log = logging.getLogger("runtime.black_probe")

PROBE_DEFAULTS = {
    "enabled": False,
    "hz": 5.0,                   # base sampling rate
    "burst_hz": 20.0,            # elevated rate around media transitions —
                               # short flashes cluster at seams (R0351)
    "burst_window_s": 1.5,       # burst duration after a new generation/item
    "capture_timeout_s": 1.0,    # hard kill — a wedged grim can't stall
    "pixel_threshold": 16,       # max-channel below this = dark pixel
    "black_fraction": 0.95,      # sampled dark-pixel share for a dark frame
    "sample_stride": 8,          # measure every Nth pixel (bounded CPU)
    "transition_grace_ms": 250,  # startup/transition darkness beyond this
                               # is unexpected, not a normal seam gap
    "min_episode_ms": 40,        # shorter dark runs are still sampled but
                               # not emitted as episodes
    "ring_samples": 600,         # retained measurement samples
    "ring_episodes": 200,
    "fail_degraded_after": 5,    # consecutive capture failures → degraded
    "retry_unavailable_s": 30.0, # recheck grim/session while unavailable
}

CLASS_EXPECTED = "expected"
CLASS_UNEXPECTED = "unexpected"
CLASS_AMBIGUOUS = "ambiguous"


class ProbeUnavailable(Exception):
    """grim/session missing — the sampler cannot run at all."""


class ProbeCaptureError(Exception):
    """A single capture failed — counted, sampled through."""


def _parse_ppm(buf):
    """P6 header → (w, h, payload bytes). None if malformed/truncated."""
    try:
        fields, idx = [], 0
        while len(fields) < 4:
            while idx < len(buf) and buf[idx:idx+1].isspace():
                idx += 1
            if buf[idx:idx+1] == b"#":            # comment line
                idx = buf.index(b"\n", idx) + 1
                continue
            start = idx
            while idx < len(buf) and not buf[idx:idx+1].isspace():
                idx += 1
            fields.append(buf[start:idx])
        idx += 1                                  # single ws after maxval
        if fields[0] != b"P6":
            return None
        w, h = int(fields[1]), int(fields[2])
        payload = buf[idx:idx + w * h * 3]
        if len(payload) < w * h * 3:
            return None
        return w, h, payload
    except (ValueError, IndexError):
        return None


def _frame_dark(payload, stride, px_threshold, frac):
    """Fraction-of-dark-pixels verdict on strided RGB samples."""
    arr = np.frombuffer(payload, dtype=np.uint8)
    px = arr.reshape(-1, 3)[::max(1, stride)]
    dark = (px.max(axis=1) < px_threshold)
    return bool(dark.mean() >= frac), round(float(dark.mean()), 4)


class BlackProbe:
    """Bounded darkness sampler — start()/stop() own the daemon."""

    def __init__(self, cfg=None, events_log=None, context_cb=None,
                 display_env=None, capture_cb=None, now=None):
        c = dict(PROBE_DEFAULTS)
        c.update(cfg or {})
        self._cfg = c
        self._events = events_log
        self._context_cb = context_cb or (lambda: {})
        self._display_env = display_env
        self._capture_cb = capture_cb      # test/bench injection point
        self._now = now or time.monotonic
        self._wall = time.time
        self._stop = threading.Event()
        self._thread = None
        self._lock = threading.Lock()
        self._samples = deque(maxlen=c["ring_samples"])
        self._episodes = deque(maxlen=c["ring_episodes"])
        self._open_ep = None
        self._available = None           # None=unchecked, True, False
        self._unavail_reason = None
        self._degraded = False
        self._consec_fail = 0
        self._burst_until = 0.0
        self._last_gen = None
        self._last_item = None
        self._last_retry = 0.0
        self._m = {"samples": 0, "dark_samples": 0, "captures_failed": 0,
                   "missed_samples": 0, "slots": 0,
                   "latency_last_ms": None, "latency_avg_ms": None,
                   "latency_max_ms": None, "interval_last_ms": None,
                   "interval_avg_ms": None, "interval_max_ms": None,
                   "episodes": {CLASS_EXPECTED: 0, CLASS_UNEXPECTED: 0,
                                CLASS_AMBIGUOUS: 0},
                   "episode_max_ms": 0.0, "episode_total_ms": 0.0}
        self._lat_sum = 0.0
        self._int_sum = 0.0
        self._started_at = None

    # -- lifecycle ---------------------------------------------------------
    def start(self):
        if self._thread is not None:
            return
        self._started_at = self._now()
        self._check_available()
        if self._available:
            self._emit("black_probe_started",
                       {"hz": self._cfg["hz"],
                        "burst_hz": self._cfg["burst_hz"],
                        "method": "grim-ppm"})
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name="black-probe")
        self._thread.start()

    def stop(self, timeout=2.0):
        self._stop.set()
        t = self._thread
        if t is not None:
            t.join(timeout)
        self._thread = None
        self._close_episode(self._now())

    def _check_available(self):
        if self._capture_cb is not None:
            self._available = True
            return
        from . import diagnostics
        session, _ = diagnostics.session_env(self._display_env)
        if session not in ("wayland", "xwayland"):
            self._available = False
            self._unavail_reason = f"no wayland session ({session})"
            return
        if not shutil.which("grim"):
            self._available = False
            self._unavail_reason = "grim not installed"
            return
        self._available = True
        self._unavail_reason = None

    # -- worker -------------------------------------------------------------
    def _run(self):
        prev = None
        while not self._stop.is_set():
            now = self._now()
            if not self._available:
                if now - self._last_retry < \
                        self._cfg["retry_unavailable_s"]:
                    self._stop.wait(1.0)
                    continue
                self._last_retry = now
                self._check_available()
                if self._available:
                    self._emit("black_probe_started",
                               {"hz": self._cfg["hz"], "recovered": True})
                continue
            interval = 1.0 / (self._cfg["burst_hz"]
                              if now < self._burst_until
                              else self._cfg["hz"])
            self._m["slots"] += 1
            self._sample_once()
            after = self._now()
            if prev is not None:
                iv = (after - prev) * 1000.0
                self._m["interval_last_ms"] = round(iv, 1)
                self._int_sum += iv
                self._m["interval_avg_ms"] = round(
                    self._int_sum / max(1, self._m["slots"]), 1)
                self._m["interval_max_ms"] = max(
                    self._m["interval_max_ms"] or 0.0, iv)
                if iv > interval * 1000.0 * 1.5:
                    self._m["missed_samples"] += \
                        int(iv / (interval * 1000.0)) - 1
            prev = after
            self._stop.wait(interval)

    def _sample_once(self):
        t0 = self._now()
        try:
            buf, _meta = self._grab()
        except ProbeUnavailable as e:
            with self._lock:
                self._available = False
                self._unavail_reason = str(e)
            self._emit("black_probe_unavailable", {"reason": str(e)},
                       severity="warning")
            return
        except Exception as e:
            self._consec_fail += 1
            self._m["captures_failed"] += 1
            if self._consec_fail >= self._cfg["fail_degraded_after"] \
                    and not self._degraded:
                self._degraded = True
                self._emit("black_probe_degraded",
                           {"reason": f"{self._consec_fail} consecutive "
                                      f"capture failures: {e}"},
                           severity="warning")
            return
        latency_ms = (self._now() - t0) * 1000.0
        self._consec_fail = 0
        self._m["latency_last_ms"] = round(latency_ms, 1)
        self._lat_sum += latency_ms
        self._m["latency_avg_ms"] = round(
            self._lat_sum / max(1, self._m["samples"] + 1), 1)
        self._m["latency_max_ms"] = max(
            self._m["latency_max_ms"] or 0.0, latency_ms)

        parsed = _parse_ppm(buf)
        if parsed is None:
            self._m["captures_failed"] += 1
            return
        _w, _h, payload = parsed
        dark, dark_frac = _frame_dark(
            payload, self._cfg["sample_stride"],
            self._cfg["pixel_threshold"], self._cfg["black_fraction"])
        ctx = self._context() or {}
        ts = self._now()
        self._m["samples"] += 1
        if dark:
            self._m["dark_samples"] += 1
        with self._lock:
            self._samples.append({"t_mono": round(ts, 3),
                                  "t_wall": self._wall(),
                                  "dark": dark,
                                  "dark_frac": dark_frac})
        # transition burst — a new generation or item arms the fast rate
        # (the first observed context is a baseline, not a transition)
        gen = ctx.get("generation")
        item = ctx.get("item_index")
        if gen is not None and self._last_gen is not None and \
                (gen != self._last_gen or item != self._last_item):
            self._burst_until = ts + self._cfg["burst_window_s"]
        self._last_gen, self._last_item = gen, item
        self._feed(ts, dark, ctx)

    def _grab(self):
        if self._capture_cb is not None:
            return self._capture_cb()
        from . import diagnostics
        session, env = diagnostics.session_env(self._display_env)
        if session not in ("wayland", "xwayland"):
            raise ProbeUnavailable(f"no wayland session ({session})")
        if not shutil.which("grim"):
            raise ProbeUnavailable("grim not installed")
        try:
            r = subprocess.run(["grim", "-t", "ppm", "-"], env=env,
                               capture_output=True,
                               timeout=self._cfg["capture_timeout_s"])
        except subprocess.TimeoutExpired:
            raise ProbeCaptureError(
                f"grim exceeded {self._cfg['capture_timeout_s']}s")
        if r.returncode != 0 or not r.stdout:
            raise ProbeCaptureError(
                f"grim rc={r.returncode} "
                f"{(r.stderr or b'')[:120]!r}")
        return r.stdout, {"method": "grim"}

    def _context(self):
        try:
            return self._context_cb()
        except Exception:
            return {}

    # -- episode state machine ----------------------------------------------
    def _feed(self, ts, dark, ctx):
        if dark and self._open_ep is None:
            self._open_ep = {"start": ts, "min_frac": 1.0,
                             "ctx": ctx, "samples": 1}
        elif dark:
            self._open_ep["samples"] += 1
        elif self._open_ep is not None:
            self._close_episode(ts)

    def _close_episode(self, end_ts):
        ep = self._open_ep
        self._open_ep = None
        if ep is None:
            return
        dur_ms = (end_ts - ep["start"]) * 1000.0
        if dur_ms < self._cfg["min_episode_ms"]:
            return
        cls = self._classify(ep["ctx"], dur_ms)
        rec = {"t_mono": round(ep["start"], 3),
               "duration_ms": round(dur_ms, 1),
               "samples": ep["samples"],
               "classification": cls,
               "confidence": "compositor_grim",
               **{k: (ep["ctx"] or {}).get(k) for k in
                  ("exec_id", "scene_id", "asset_id", "asset_name",
                   "status", "state", "internal", "vout_mapped",
                   "loop", "generation", "item_index")}}
        with self._lock:
            self._episodes.append(rec)
        self._m["episodes"][cls] += 1
        self._m["episode_max_ms"] = max(self._m["episode_max_ms"], dur_ms)
        self._m["episode_total_ms"] += dur_ms
        self._emit("black_episode", rec,
                   severity="warning" if cls == CLASS_UNEXPECTED
                   else "info")

    def _classify(self, ctx, dur_ms):
        ctx = ctx or {}
        status = ctx.get("status")
        state = (ctx.get("state") or "").upper()
        if ctx.get("internal") or state in ("DORMANT", "MAINTENANCE") \
                or status in (None, "stopped", "completed", "failed"):
            return CLASS_EXPECTED         # nothing should be on screen
        if status in ("active", "paused") and ctx.get("vout_mapped"):
            return CLASS_UNEXPECTED       # darkness under live content
        if status in ("starting", "received", "validated") or \
                (status == "active" and not ctx.get("vout_mapped")):
            # seam window — a gap past the grace bound is a flash,
            # inside it is ordinary startup latency
            return CLASS_UNEXPECTED \
                if dur_ms > self._cfg["transition_grace_ms"] \
                else CLASS_EXPECTED
        return CLASS_AMBIGUOUS

    # -- reporting ------------------------------------------------------------
    def _emit(self, etype, data=None, severity="info"):
        if self._events:
            try:
                self._events.log(etype, f"black_probe: {etype}",
                                 severity=severity,
                                 source="black_probe", data=data or {})
            except Exception:
                pass

    def snapshot(self):
        """Metrics + recent episodes — 'unavailable' when the sampler
        can't run, never a synthesized zero."""
        m = dict(self._m)
        with self._lock:
            m["episodes_recent"] = list(self._episodes)[-10:]
            m["samples_recent"] = list(self._samples)[-10:]
        elapsed = (self._now() - self._started_at) \
            if self._started_at else 0.0
        m["enabled"] = True
        m["available"] = self._available
        m["unavailable_reason"] = self._unavail_reason
        m["degraded"] = self._degraded
        m["coverage"] = (round(self._m["samples"] /
                               max(1, self._m["slots"]), 3)
                         if self._m["slots"] else None)
        m["armed_s"] = round(elapsed, 1)
        m["config"] = {"hz": self._cfg["hz"],
                       "burst_hz": self._cfg["burst_hz"],
                       "transition_grace_ms":
                           self._cfg["transition_grace_ms"],
                       "pixel_threshold": self._cfg["pixel_threshold"],
                       "black_fraction": self._cfg["black_fraction"]}
        return m
