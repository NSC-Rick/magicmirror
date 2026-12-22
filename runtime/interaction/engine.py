"""Guest Interaction Engine — runtime-owned response detection.

State machine:

    IDLE ──arm──> ARMED ──(playback quiesced + suppress window)──> LISTENING
    LISTENING ──speech──> SPEECH_ACTIVE ──silence──> END_OF_SPEECH_CANDIDATE
    END_OF_SPEECH_CANDIDATE ──speech──> SPEECH_ACTIVE
                          └─(silence >= end_silence_ms)──> RESPONSE_COMPLETE
    LISTENING ──(no speech >= response_timeout_s)──> TIMEOUT
    any active ──(session > max_duration_s)──> TIMEOUT(max_duration)
    any active ──cancel/abort/departure──> CANCELLED
    provider fault ──> ERROR

Concurrency contract (mirrors the v0.6.x playback architecture):
- Provider capture threads ONLY call `on_level`/`on_device_event` —
  they never see the Experience Director and never block it.
- The engine's own `interaction-engine` ticker advances deadlines and
  the ARMED→LISTENING gate; request threads (API, director cues) only
  call `arm`/`cancel`/`update_config`, which are bounded and lock-held
  for microseconds.
- Completion events publish once per session; a session counter makes
  stale provider/device callbacks harmless.
- The engine does no libVLC calls and never persists raw audio.
"""

import logging
import threading
import time
from collections import deque

from shared import constants as C
from .providers import (ArecordMicProvider, AudioInputProvider,
                        SimulatedMicProvider)

log = logging.getLogger("runtime.interaction")

# state names (contract-visible)
STATE_IDLE = "idle"
STATE_ARMED = "armed"
STATE_LISTENING = "listening"
STATE_SPEECH = "speech_active"
STATE_EOS = "end_of_speech_candidate"
STATE_COMPLETE = "response_complete"
STATE_UNRECOGNIZED = "unrecognized"
STATE_TIMEOUT = "timeout"
STATE_CANCELLED = "cancelled"
STATE_ERROR = "error"

ACTIVE_STATES = (STATE_ARMED, STATE_LISTENING, STATE_SPEECH, STATE_EOS)
TERMINAL_STATES = (STATE_COMPLETE, STATE_UNRECOGNIZED, STATE_TIMEOUT,
                   STATE_CANCELLED, STATE_ERROR, STATE_IDLE)

INTERACTION_DEFAULTS = {
    "provider": "auto",            # auto | simulated | arecord
    "device": None,                # ALSA id e.g. "hw:2,0"
    "sensitivity": 60,             # 0..100 VAD margin above ambient
    "ambient_dbfs": None,          # set by calibration
    "sample_rate": 16000,
    "channels": 1,
    "min_speech_ms": 300,
    "bridge_ms": 300,                # silence tolerated inside an
                                     # unqualified utterance before
                                     # discard (syllable-gap bridging)
    "end_silence_ms": 1500,
    "response_timeout_s": 10,
    "unmatched_grace_s": 0,
    "max_duration_s": 30,
    "suppress_ms": 500,            # post-playback acoustic-echo suppression
    "margin_db": None,             # explicit dB margin over ambient —
                                   # overrides sensitivity-derived margin
}

_BOUNDS = {
    "sensitivity": (0, 100, int),
    "sample_rate": (8000, 48000, int),
    "channels": (1, 2, int),
    "min_speech_ms": (50, 10000, int),
    "bridge_ms": (0, 2000, int),
    "end_silence_ms": (100, 10000, int),
    "response_timeout_s": (1, 120, int),
    "unmatched_grace_s": (0, 60, float),
    "max_duration_s": (2, 300, int),
    "suppress_ms": (0, 5000, int),
}


CALIBRATION_DEFAULTS = {
    "seconds": 3.0,              # quiet-room observation window
    "timeout_s": 20.0,           # bounded deadline incl. retries —
                                 # the calibration op can NEVER wedge
    "retries": 2,                # additional attempts on rejection
    "retry_delay_s": 1.0,        # settle pause between attempts
    "min_samples": 10,           # unsuppressed frames required
    "max_peak_dbfs": -35.0,      # hard ceiling — a frame above this is
                                 # speech/noise, not ambient
    "max_contaminated_ms": 250,  # tolerated ceiling-breach time per
                                 # attempt before rejection
    "unstable_db": 12.0,         # p90-p10 spread ceiling — an unstable
                                 # room gives an unusable percentile
}

_CALIB_BOUNDS = {
    "seconds": (0.5, 30.0, float),
    "timeout_s": (2.0, 120.0, float),
    "retries": (0, 5, int),
    "retry_delay_s": (0.0, 10.0, float),
    "min_samples": (4, 600, int),
    "max_peak_dbfs": (-80.0, 0.0, float),
    "max_contaminated_ms": (0.0, 5000.0, float),
    "unstable_db": (2.0, 40.0, float),
}


def _calib_params(params):
    """Normalize calibration cue/lab params against bounds."""
    clean = dict(CALIBRATION_DEFAULTS)
    for k, (lo, hi, cast) in _CALIB_BOUNDS.items():
        if k in (params or {}) and params[k] is not None:
            try:
                v = cast(params[k])
                clean[k] = min(max(v, lo), hi)
            except (TypeError, ValueError):
                pass
    return clean


def validate_interaction_config(cfg):
    """Validate + normalize an interaction config dict.
    Returns (clean_cfg, [errors]) — mirrors validate_display_config."""
    clean = dict(INTERACTION_DEFAULTS)
    errors = []
    cfg = cfg or {}
    clean.update({k: v for k, v in cfg.items()
                  if k in INTERACTION_DEFAULTS})
    prov = clean.get("provider")
    if prov not in ("auto", "simulated", "arecord"):
        errors.append(f"provider must be auto|simulated|arecord, got "
                      f"{prov!r}")
        clean["provider"] = INTERACTION_DEFAULTS["provider"]
    for k, (lo, hi, cast) in _BOUNDS.items():
        v = clean.get(k)
        try:
            v = cast(v)
        except (TypeError, ValueError):
            errors.append(f"{k} must be numeric, got {v!r}")
            v = INTERACTION_DEFAULTS[k]
        if not (lo <= v <= hi):
            errors.append(f"{k} out of range {lo}..{hi}, got {v}")
            v = INTERACTION_DEFAULTS[k]
        clean[k] = v
    amb = clean.get("ambient_dbfs")
    if amb is not None:
        try:
            clean["ambient_dbfs"] = float(amb)
        except (TypeError, ValueError):
            errors.append("ambient_dbfs must be numeric or null")
            clean["ambient_dbfs"] = None
    mg = clean.get("margin_db")
    if mg is not None:
        try:
            mg = float(mg)
            if not (0.0 <= mg <= 30.0):
                errors.append(f"margin_db out of range 0..30, got {mg}")
                mg = None
            clean["margin_db"] = mg
        except (TypeError, ValueError):
            errors.append("margin_db must be numeric or null")
            clean["margin_db"] = None
    if clean["min_speech_ms"] >= clean["end_silence_ms"] * 2:
        errors.append("min_speech_ms should stay well under "
                      "end_silence_ms")
    if clean["response_timeout_s"] >= clean["max_duration_s"]:
        errors.append("response_timeout_s must be < max_duration_s")
    if clean["unmatched_grace_s"] and \
            clean["unmatched_grace_s"] >= clean["response_timeout_s"]:
        errors.append("unmatched_grace_s must be < response_timeout_s "
                      "to act as an early fallback")
    return clean, errors


def make_provider(cfg, simulated_only=False):
    """Instantiate the configured provider; 'auto' prefers arecord on
    ALSA-capable hosts and degrades to simulated — a missing microphone
    must never prevent runtime startup."""
    prov = (cfg or {}).get("provider", "auto")
    if prov == "simulated" or simulated_only:
        return SimulatedMicProvider(cfg)
    if prov == "arecord":
        return ArecordMicProvider(cfg)
    cand = ArecordMicProvider(cfg)          # auto
    return cand if cand.available() else SimulatedMicProvider(cfg)


class InteractionEngine:
    """Owns one guest-interaction session at a time."""

    def __init__(self, provider=None, events_log=None, cfg=None,
                 on_director_event=None, playback_active=None,
                 now=None, auto_tick=True, persist_cb=None):
        self._lock = threading.RLock()
        self._events = events_log          # EventLog.log signature
        self._director_event = on_director_event
        self._playback_active = playback_active or (lambda: False)
        self._now = now or time.time
        self._persist_cb = persist_cb      # system-level config save hook
        self._cfg, self._cfg_errors = validate_interaction_config(cfg)
        self.provider = provider or make_provider(self._cfg)
        self.provider.on_level = self.on_level
        self.provider.on_device_event = self.on_device_event
        self.provider.open()

        self.state = STATE_IDLE
        self.session = 0                   # generation counter
        self.result = None                 # terminal outcome
        self.category = None               # classified response category
        self.last_classification = None    # {category, text, confidence}
        self.on_terminal = None            # (state, session) -> called
                                           # once, under lock, on any
                                           # terminal transition
        self._session_spec = None          # responses spec (classify)
        self._session_timeout_s = None
        self._session_exec_id = None
        self._heard_speech = False
        self._classify_inbox = deque()     # lock-free handoff from the
                                           # speech engine's callback
        self._unmatched_inbox = deque()    # completed-but-unmatched
                                           # final notifications
        self._unmatched_at = None
        self._utterance_starts = 0         # P2a session speech evidence:
        self._qualified_utterances = 0     # raw acoustic activity vs a
        self._discarded_starts = 0         # qualified utterance
        self._session_peak_dbfs = None
        self._speech_ms = 0.0
        self._total_speech_ms = 0.0
        self._speech_started_at = None
        self._eos_at = None
        self._listen_at = None
        self._armed_at = None
        self._peak_dbfs = None
        self._last_frame_at = None
        self._last_playback_at = 0.0
        self._last_event = None
        # ambient calibration session (P1a) — engine-owned so progress,
        # qualification, retries and terminal events ride the same tick
        # + frame pipeline as detection; ONE mic capture process serves
        # both (the provider taps every frame into on_level)
        self._calib = None
        self._calib_seq = 0
        self.calibration_outcome = None   # last terminal result dict
        self.on_calibration = None        # hook fired (under lock, must
        #                                   # stay bounded) at calibration
        #                                   # end — InteractionSubsystem
        #                                   # restores speech mode there;
        #                                   # its return merges into the
        #                                   # terminal event payload
        self._stop = threading.Event()
        self._ticker = None
        if auto_tick:
            self._ticker = threading.Thread(
                target=self._tick_loop, daemon=True,
                name="interaction-engine")
            self._ticker.start()

    # -- event publication -----------------------------------------------------
    def _emit(self, etype, data=None):
        data = dict(data or {})
        data.setdefault("session", self.session)
        if self._session_exec_id:
            data.setdefault("exec_id", self._session_exec_id)
        self._last_event = {"type": etype, "ts": self._now(),
                            "data": data}
        if self._events:
            try:
                self._events.log(etype, f"interaction: {etype}",
                                 source="interaction", data=data)
            except Exception:
                pass
        if self._director_event:
            try:
                self._director_event({"type": etype, "data": data,
                                      "ts": self._now()})
            except Exception:
                pass

    # -- session lifecycle -----------------------------------------------------
    def arm(self, params=None):
        """Begin a session. Returns an ack — never blocks on capture."""
        params = params or {}
        with self._lock:
            if self._calib is not None:
                return {"armed": False, "reason": "calibration_active",
                        "calibration_id": self._calib["id"]}
            self.session += 1
            self.state = STATE_ARMED
            self.result = None
            self.category = None
            self.last_classification = None
            self._heard_speech = False
            self._classify_inbox.clear()
            self._unmatched_inbox.clear()
            self._unmatched_at = None
            self._utterance_starts = 0
            self._qualified_utterances = 0
            self._discarded_starts = 0
            self._session_peak_dbfs = None
            self._session_spec = params.get("responses") \
                if isinstance(params.get("responses"), dict) else None
            self._session_timeout_s = None
            if self._session_spec:
                try:
                    ts = float(self._session_spec.get("timeout_s"))
                    if 1 <= ts <= 120:
                        self._session_timeout_s = ts
                except (TypeError, ValueError):
                    pass
            self._session_exec_id = params.get("exec_id")
            self._armed_at = self._now()
            self._listen_at = None
            self._speech_ms = 0.0
            self._total_speech_ms = 0.0
            self._speech_started_at = None
            self._eos_at = None
            self._peak_dbfs = None
            # capture-time detection geometry — the run report's answer
            # to "what threshold was actually in effect when this armed"
            try:
                thr = round(self.provider.threshold_dbfs(), 1)
            except Exception:
                thr = None
            self._emit("interaction.armed",
                       {"params": params,
                        "threshold_dbfs": thr,
                        "ambient_dbfs": getattr(
                            self.provider, "ambient_dbfs", None),
                        "sensitivity": getattr(
                            self.provider, "sensitivity", None)})
            # fast path — suppression may already be clear
            self._maybe_listen_locked()
        return {"armed": True, "session": self.session,
                "state": self.state}

    def _maybe_listen_locked(self):
        if self.state != STATE_ARMED:
            return
        suppress_s = self._cfg["suppress_ms"] / 1000.0
        quiet = not self._playback_active() and \
            (self._now() - self._last_playback_at) >= suppress_s
        if quiet:
            self.state = STATE_LISTENING
            self._listen_at = self._now()
            self._emit("interaction.listening",
                       {"armed_to_listening_ms": round(
                           (self._listen_at - (self._armed_at or
                                               self._listen_at))
                           * 1000)})

    def cancel(self, reason="cancelled"):
        with self._lock:
            if self.state in ACTIVE_STATES:
                self._finish_locked(STATE_CANCELLED,
                                    "interaction.cancelled",
                                    {"reason": reason})
                return {"cancelled": True, "session": self.session}
            return {"cancelled": False, "state": self.state}

    def _finish_locked(self, state, etype, data=None):
        """Terminal transition — publishes the outcome exactly once."""
        if self.state in TERMINAL_STATES:
            return
        self.state = state
        self.result = state
        self._emit(etype, data)
        cb = self.on_terminal            # InteractionSubsystem uses
        if cb:                           # this to close the speech
            try:                         # recognition session — runs
                cb(state, self.session)  # under lock, must stay bounded
            except Exception:
                pass

    # -- response classification (speech engine -> session) --------------------
    def queue_classify(self, category, meta=None, session=None):
        """Lock-free handoff for the speech engine's classify callback —
        it runs under the speech lock and must never wait on ours.
        Drained on the next tick/on_level, before deadline checks."""
        self._classify_inbox.append(
            (session, category, dict(meta or {})))

    def queue_unmatched(self, meta=None, session=None):
        """Lock-free handoff for a completed-but-unmatched final —
        the speech engine's on_unmatched callback (same contract as
        queue_classify). A qualified utterance that produced NO
        category match is distinct evidence from incidental acoustic
        activity and grounds the optional early-fallback deadline."""
        self._unmatched_inbox.append((session, dict(meta or {})))

    def _speech_evidence(self):
        return {"speech_starts": self._utterance_starts,
                "qualified_utterances": self._qualified_utterances,
                "discarded_starts": self._discarded_starts,
                "peak_dbfs": round(self._session_peak_dbfs, 1)
                if self._session_peak_dbfs is not None else None,
                "total_speech_ms": int(self._total_speech_ms)}

    def classify(self, category, meta=None, session=None):
        """Terminal classification — records the category and publishes
        interaction.classified exactly once. Rejects stale sessions and
        non-classifying/closed sessions."""
        with self._lock:
            return self._classify_locked(category, meta, session)

    def _classify_locked(self, category, meta, session):
        if session is not None and session != self.session:
            return {"classified": False, "reason": "stale_session"}
        if self.state not in ACTIVE_STATES or not self._session_spec:
            return {"classified": False, "state": self.state}
        meta = dict(meta or {})
        self.category = category
        self.last_classification = {
            "category": category, "text": meta.get("text"),
            "normalized": meta.get("normalized"),
            "confidence": meta.get("confidence")}
        self._finish_locked(STATE_COMPLETE, "interaction.classified",
                            {"category": category, **meta})
        return {"classified": True, "category": category,
                "session": self.session}

    # -- ambient calibration (P1a — experience-driven quiet-room measurement) --
    def calibrate(self, params=None):
        """Begin an asynchronous ambient calibration — the magical
        awakening path. Runs on the existing capture pipeline + engine
        tick; never blocks the caller. Terminal outcome arrives as
        interaction.calibration_completed / _failed / _cancelled.

        Frames captured while playback-echo suppression is active are
        EXCLUDED — feedback chimes/prompts cannot contaminate the
        measurement window; the window only accumulates quiet samples.
        A failed or cancelled calibration preserves the previous
        ambient floor."""
        raw = dict(params or {})
        exec_id = raw.get("exec_id")
        params = _calib_params(raw)
        with self._lock:
            if self._calib is not None:
                return {"calibrating": False,
                        "reason": "already_calibrating",
                        "id": self._calib["id"]}
            if self.state in ACTIVE_STATES:
                return {"calibrating": False,
                        "reason": "session_active"}
            self._calib_seq += 1
            now = self._now()
            self._calib = {
                "id": self._calib_seq,
                "exec_id": exec_id,
                "params": params,
                "attempt": 1,
                "max_attempts": 1 + int(params["retries"]),
                "started_at": now,
                "deadline": now + params["timeout_s"],
                "until": None,           # observation window opens on
                #                          # the first unsuppressed frame
                "retry_at": None,
                "samples": [],
                "suppressed_ms": 0.0,
                "contaminated_ms": 0.0,
                "peak_dbfs": None,
                "last_progress_emit": 0.0,
                "prev_ambient": getattr(
                    self.provider, "ambient_dbfs", None),
            }
            self.calibration_outcome = None
            self._emit("interaction.calibration_started", {
                "session": None,
                "calibration_id": self._calib["id"],
                "exec_id": self._calib["exec_id"],
                "observe_s": params["seconds"],
                "timeout_s": params["timeout_s"],
                "attempts_planned": self._calib["max_attempts"],
                "max_peak_dbfs": params["max_peak_dbfs"],
                "prev_ambient_dbfs": self._calib["prev_ambient"],
                "threshold_dbfs": round(
                    self.provider.threshold_dbfs(), 1)})
            return {"calibrating": True, "id": self._calib["id"],
                    "timeout_s": params["timeout_s"]}

    def cancel_calibration(self, reason="cancelled"):
        with self._lock:
            if self._calib is None:
                return {"cancelled": False}
            self._calib_end_locked(
                "cancelled",
                {"reason": reason,
                 "prev_ambient_dbfs": self._calib["prev_ambient"]})
            return {"cancelled": True}

    def calibrating(self):
        return self._calib is not None

    def _calib_frame_locked(self, level_dbfs):
        """One captured frame during calibration — capture thread,
        bounded. Suppressed frames (playback/feedback in flight) never
        enter the sample set AND don't advance the window."""
        c = self._calib
        if c is None or c["retry_at"] is not None:
            return
        now = self._now()
        fms = _frame_ms(self._cfg)
        if self.suppressed():
            c["suppressed_ms"] += fms
            return
        if c["until"] is None:
            c["until"] = now + c["params"]["seconds"]
        if now > c["until"]:
            return                  # evaluate handles close-out
        c["samples"].append(level_dbfs)
        if c["peak_dbfs"] is None or level_dbfs > c["peak_dbfs"]:
            c["peak_dbfs"] = level_dbfs
        if level_dbfs >= c["params"]["max_peak_dbfs"]:
            c["contaminated_ms"] += fms

    def _check_calib_locked(self):
        c = self._calib
        if c is None:
            return
        now = self._now()
        if c["retry_at"] is not None:
            if now >= c["retry_at"]:
                c["retry_at"] = None
                self._emit("interaction.calibration_retry_wait_over",
                           {"session": None,
                            "calibration_id": c["id"],
                            "exec_id": c["exec_id"],
                            "attempt": c["attempt"]})
            return
        if c["until"] is not None and now >= c["until"]:
            self._calib_evaluate_locked(c)
            return
        if now >= c["deadline"]:
            reason = ("no_quiet_window" if not c["samples"]
                      else "timeout")
            self._calib_end_locked(
                "failed",
                {"reason": reason,
                 "attempt": c["attempt"],
                 "samples": len(c["samples"]),
                 "suppressed_ms": int(c["suppressed_ms"]),
                 "prev_ambient_dbfs": c["prev_ambient"]})
            return
        # progress heartbeat — bounded rate, scene can drive a "magic
        # is listening" indicator off it
        if now - c["last_progress_emit"] >= 0.4 and c["until"]:
            c["last_progress_emit"] = now
            observe_ms = c["params"]["seconds"] * 1000.0
            elapsed = (c["until"] - now) * 1000.0
            self._emit("interaction.calibration_progress", {
                "session": None,
                "calibration_id": c["id"],
                "exec_id": c["exec_id"],
                "attempt": c["attempt"],
                "observed_ms": int(observe_ms - elapsed),
                "observe_ms": int(observe_ms),
                "samples": len(c["samples"]),
                "suppressed_ms": int(c["suppressed_ms"]),
                "deadline_in_s": round(c["deadline"] - now, 1)})

    def _calib_evaluate_locked(self, c):
        """Attempt window closed — qualify the sample set, then accept
        (persist through update_config) or reject (maybe retry)."""
        s = sorted(c["samples"])
        n = len(s)
        peak = c["peak_dbfs"]
        contaminated = c["contaminated_ms"]
        spread = (s[int(n * 0.9)] - s[int(n * 0.1)]) if n >= 5 else None
        observed_ms = int(c["params"]["seconds"] * 1000)
        quality = {"samples": n, "observed_ms": observed_ms,
                   "suppressed_ms": int(c["suppressed_ms"]),
                   "peak_dbfs": round(peak, 1) if peak is not None
                   else None,
                   "spread_db": round(spread, 1)
                   if spread is not None else None,
                   "contaminated_ms": int(contaminated)}
        reason = None
        if n < c["params"]["min_samples"]:
            reason = "insufficient_samples"
        elif contaminated > c["params"]["max_contaminated_ms"]:
            reason = "speech_or_noise_detected"
        elif spread is not None and spread > c["params"]["unstable_db"]:
            reason = "unstable_level"
        if reason is None:
            ambient = s[int(n * 0.75)]        # 75th percentile floor
            res = self.update_config({"ambient_dbfs": ambient})
            applied = res.get("applied") or {}
            persisted = "ambient_dbfs" in applied
            try:
                thr = round(self.provider.threshold_dbfs(), 1)
                margin = round(self.provider.effective_margin_db(), 1)
            except Exception:
                thr = margin = None
            self._calib_end_locked("completed", {
                "ambient_dbfs": round(ambient, 1),
                "prev_ambient_dbfs": c["prev_ambient"],
                "threshold_dbfs": thr,
                "margin_db": margin,
                "sensitivity": self.provider.sensitivity,
                "attempts": c["attempt"],
                "persisted": persisted,
                **quality})
            return
        # rejected sample set — retry within budget else fail
        if c["attempt"] < c["max_attempts"]:
            c["attempt"] += 1
            c["samples"] = []
            c["peak_dbfs"] = None
            c["contaminated_ms"] = 0.0
            c["suppressed_ms"] = 0.0
            c["until"] = None
            c["retry_at"] = self._now() + c["params"]["retry_delay_s"]
            self._emit("interaction.calibration_retry", {
                "session": None,
                "calibration_id": c["id"],
                "exec_id": c["exec_id"],
                "attempt": c["attempt"],
                "attempts_planned": c["max_attempts"],
                "reject_reason": reason,
                "retry_in_s": c["params"]["retry_delay_s"],
                **quality})
            return
        self._calib_end_locked("failed", {
            "reason": reason,
            "attempts": c["attempt"],
            "prev_ambient_dbfs": c["prev_ambient"],
            "ambient_retained": c["prev_ambient"],
            **quality})

    def _calib_end_locked(self, outcome, data):
        """Terminal calibration transition — fires on_calibration hook
        FIRST (speech-mode restore contributes restored_mode to the
        event), then publishes exactly one terminal event."""
        c = self._calib
        if c is None:
            return
        self._calib = None
        result = {"session": None,
                  "calibration_id": c["id"],
                  "exec_id": c["exec_id"],
                  "outcome": outcome,
                  "elapsed_s": round(self._now() - c["started_at"], 2),
                  **data}
        self.calibration_outcome = dict(result)
        hook = self.on_calibration
        if hook:
            try:
                extra = hook(outcome, dict(result))
                if extra:
                    result.update(extra)
                    self.calibration_outcome.update(extra)
            except Exception:
                pass
        self._emit(f"interaction.calibration_{outcome}", result)

    # -- provider callbacks (capture thread — bounded work only) ----------------
    def on_level(self, level_dbfs, speaking):
        with self._lock:
            if self._calib is not None:
                # calibration owns the frame pipeline — samples still
                # feed detection history, but session VAD stays idle
                self._calib_frame_locked(level_dbfs)
            if self.state not in (STATE_LISTENING, STATE_SPEECH,
                                  STATE_EOS):
                return                        # stale/idle frames ignored
            self._last_frame_at = self._now()
            if speaking:
                if self.state in (STATE_LISTENING, STATE_EOS):
                    self.state = STATE_SPEECH
                    self._eos_at = None
                    self._peak_dbfs = level_dbfs
                    self._utterance_starts += 1
                    self._emit("interaction.speech_started",
                               {"level_dbfs": round(level_dbfs, 1)})
                elif self._peak_dbfs is None or \
                        level_dbfs > self._peak_dbfs:
                    self._peak_dbfs = level_dbfs
                if self._session_peak_dbfs is None or \
                        level_dbfs > self._session_peak_dbfs:
                    self._session_peak_dbfs = level_dbfs
                self._speech_ms += _frame_ms(self._cfg)
                self._total_speech_ms += _frame_ms(self._cfg)
                if self._speech_ms >= self._cfg["min_speech_ms"]:
                    # a qualified utterance is in flight even before
                    # its EOS — a deadline hit mid-speech is
                    # 'unrecognized', never 'no_response'
                    self._heard_speech = True
            else:
                if self.state == STATE_SPEECH:
                    self.state = STATE_EOS
                    self._eos_at = self._now()
                    if self._speech_ms >= self._cfg["min_speech_ms"]:
                        self._heard_speech = True   # qualified utterance
                        self._qualified_utterances += 1
                    # else: unqualified burst holds EOS for bridge_ms —
                    # syllable gaps don't fragment the utterance
                    # (speech resumes into SPEECH and keeps
                    # accumulating); silence past the window discards
                    # it in _check_deadlines_locked.
            self._check_deadlines_locked()

    def on_device_event(self, kind, info=None):
        with self._lock:
            if kind == "error":
                if self.state in ACTIVE_STATES:
                    self._finish_locked(STATE_ERROR, "interaction.error",
                                        dict(info or {}))
                else:
                    self._emit("interaction.error", dict(info or {}))
            elif kind in ("disconnected", "reconnected"):
                self._emit("interaction.device",
                           {"kind": kind, **(info or {})})

    # -- deadlines ---------------------------------------------------------------
    def _tick_loop(self):
        while not self._stop.wait(0.025):
            with self._lock:
                self._maybe_listen_locked()
                self._check_deadlines_locked()

    def tick(self):
        """Manual tick — tests with auto_tick=False call this."""
        with self._lock:
            self._maybe_listen_locked()
            self._check_deadlines_locked()

    def _check_deadlines_locked(self):
        now = self._now()
        self._check_calib_locked()
        # drain queued classifications first — a match that arrived
        # during an in-flight utterance wins over a same-tick timeout
        while self._classify_inbox:
            session, category, meta = self._classify_inbox.popleft()
            self._classify_locked(category, meta, session)
            if self.state in TERMINAL_STATES:
                return
        while self._unmatched_inbox:
            session, meta = self._unmatched_inbox.popleft()
            if session is not None and session != self.session:
                continue
            self._unmatched_at = now
            self._emit("interaction.unmatched_utterance",
                       {k: meta.get(k) for k in
                        ("reason", "text", "normalized", "confidence",
                         "latency_ms", "candidates", "category",
                         "phrase", "categories")
                        if meta.get(k) is not None})
        if self.state == STATE_EOS:
            qualified = self._speech_ms >= self._cfg["min_speech_ms"]
            # An unqualified burst is only bridged — silence outlasting
            # bridge_ms discards it exactly as the old immediate
            # discard did; a qualified utterance keeps the full
            # end_silence_ms endpoint window.
            deadline_ms = self._cfg["end_silence_ms"] if qualified \
                else self._cfg["bridge_ms"]
            if (now - self._eos_at) * 1000 >= deadline_ms:
                if not qualified:
                    # noise blip below min_speech — discard, still
                    # listening; does not count as a response
                    self._discarded_starts += 1
                    self.state = STATE_LISTENING
                    self._speech_ms = 0.0
                    self._peak_dbfs = None
                    self._eos_at = None
                else:
                    data = {"speech_ms": int(self._speech_ms),
                            "peak_dbfs": round(self._peak_dbfs, 1)
                            if self._peak_dbfs is not None else None,
                            "duration_s":
                                round(now - (self._listen_at or now), 2)}
                    self._peak_dbfs = None
                    self._emit("interaction.speech_ended", data)
                    if self._session_spec:
                        # classifying session — an unmatched utterance
                        # does NOT close the window; recycle to
                        # listening (the window still measures from the
                        # original _listen_at)
                        self.state = STATE_LISTENING
                        self._speech_ms = 0.0
                        self._eos_at = None
                    else:
                        self._finish_locked(
                            STATE_COMPLETE,
                            "interaction.response_complete",
                            {**data,
                             "session_evidence": self._speech_evidence()})
                        return
        timeout_s = self._session_timeout_s or \
            self._cfg["response_timeout_s"]
        # The response window measures from LISTENING entry. For
        # classifying sessions it applies in every active state —
        # repeated speech activity (echo flutter, out-of-grammar
        # chatter) must not postpone the deadline indefinitely; an
        # unclassified utterance at the boundary is 'unrecognized'.
        # Non-classifying sessions keep the narrower rule: the window
        # only elapses while actually listening (an in-flight utterance
        # completes via the end_silence check above).
        window_states = (STATE_LISTENING, STATE_SPEECH, STATE_EOS) \
            if self._session_spec else (STATE_LISTENING,)
        # Optional early fallback (R0077: 6.6 s dead-air after a
        # completed-but-unmatched final). Disabled at the shipped
        # default (0); when enabled it fires only while quiescent —
        # new speech activity keeps the window open so a guest can
        # keep talking or correct an answer.
        grace = self._cfg.get("unmatched_grace_s") or 0
        if grace > 0 and self._session_spec and self._heard_speech \
                and self._unmatched_at is not None \
                and self.state == STATE_LISTENING \
                and (now - self._unmatched_at) >= grace:
            self._finish_locked(
                STATE_UNRECOGNIZED, "interaction.unrecognized",
                {"reason": "unmatched_utterance",
                 "grace_s": grace,
                 "early_fallback_ms": int(
                     (now - self._unmatched_at) * 1000),
                 **self._speech_evidence()})
            return
        if self.state in window_states and \
                self._listen_at is not None and \
                (now - self._listen_at) >= timeout_s:
            if self._session_spec and self._heard_speech:
                # speech was heard but never classified — distinct from
                # silence even when both route to the same scene
                self._finish_locked(
                    STATE_UNRECOGNIZED, "interaction.unrecognized",
                    {"reason": "no_category_match",
                     "timeout_s": timeout_s,
                     **self._speech_evidence()})
            else:
                self._finish_locked(STATE_TIMEOUT, "interaction.timeout",
                                    {"reason": "no_response",
                                     "timeout_s": timeout_s,
                                     **self._speech_evidence()})
            return
        armed_since = self._armed_at or now
        if self.state in ACTIVE_STATES and \
                (now - armed_since) >= self._cfg["max_duration_s"]:
            self._finish_locked(STATE_TIMEOUT, "interaction.timeout",
                                {"reason": "max_duration",
                                 "max_duration_s":
                                 self._cfg["max_duration_s"]})

    # -- playback-echo suppression ----------------------------------------------
    def notify_playback_event(self, kind=""):
        """Runtime calls this on media/audio playback events — arms wait
        until playback is quiescent + suppress_ms so character dialogue
        can't trigger the guest's own detector."""
        self._last_playback_at = self._now()

    def suppressed(self):
        suppress_s = self._cfg["suppress_ms"] / 1000.0
        return self._playback_active() or \
            (self._now() - self._last_playback_at) < suppress_s

    # -- control surface ---------------------------------------------------------
    def update_config(self, cfg):
        clean, errors = validate_interaction_config({**self._cfg, **cfg})
        applied = {}
        for k in _BOUNDS:
            if k in cfg:
                self._cfg[k] = clean[k]
                applied[k] = clean[k]
        for k in ("device", "sensitivity", "ambient_dbfs", "margin_db"):
            if k in cfg:
                self._cfg[k] = clean[k]
                applied[k] = clean[k]
        if "sensitivity" in applied:
            self.provider.sensitivity = self._cfg["sensitivity"]
        if "ambient_dbfs" in applied:
            self.provider.ambient_dbfs = self._cfg["ambient_dbfs"]
        if "margin_db" in applied:
            self.provider.margin_db = self._cfg["margin_db"]
        if "device" in applied:
            self.provider.select_device(self._cfg["device"])
        # readback — Studio shows the effective detection geometry
        readback = {"threshold_dbfs":
                    round(self.provider.threshold_dbfs(), 1),
                    "margin_db":
                    round(self.provider.effective_margin_db(), 1),
                    "ambient_dbfs": self.provider.ambient_dbfs,
                    "sensitivity": self.provider.sensitivity,
                    "device": self.provider.device}
        if applied and self._persist_cb:
            try:
                self._persist_cb(dict(self._cfg))
            except Exception:
                pass
        if errors:
            return {"applied": applied, "errors": errors,
                    "readback": readback}
        return {"applied": applied, "readback": readback}

    def status(self):
        return {"state": self.state, "session": self.session,
                "result": self.result,
                "category": self.category,
                "classifying": self._session_spec is not None,
                "heard_speech": self._heard_speech,
                "speech_evidence": self._speech_evidence(),
                "last_classification": self.last_classification,
                "suppressed": self.suppressed(),
                "calibrating": self.calibrating(),
                "calibration_outcome": self.calibration_outcome,
                "provider": self.provider.status(),
                "config": dict(self._cfg),
                "last_event": self._last_event}

    def health(self):
        p = self.provider.status()
        return {"state": self.state,
                "classifying": self._session_spec is not None,
                "provider": p.get("provider"),
                "simulated": p.get("simulated"),
                "capturing": p.get("capturing"),
                "connected": p.get("connected"),
                "device": p.get("device"),
                "last_capture": p.get("last_capture"),
                "config_errors": self._cfg_errors,
                "last_error": p.get("last_error"),
                "last_event": self._last_event}

    def shutdown(self):
        self._stop.set()
        try:
            self.provider.close()
        except Exception:
            pass


def _frame_ms(cfg):
    return 50.0                        # provider frame cadence
