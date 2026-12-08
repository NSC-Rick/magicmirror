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
STATE_TIMEOUT = "timeout"
STATE_CANCELLED = "cancelled"
STATE_ERROR = "error"

ACTIVE_STATES = (STATE_ARMED, STATE_LISTENING, STATE_SPEECH, STATE_EOS)
TERMINAL_STATES = (STATE_COMPLETE, STATE_TIMEOUT, STATE_CANCELLED,
                   STATE_ERROR, STATE_IDLE)

INTERACTION_DEFAULTS = {
    "provider": "auto",            # auto | simulated | arecord
    "device": None,                # ALSA id e.g. "hw:2,0"
    "sensitivity": 60,             # 0..100 VAD margin above ambient
    "ambient_dbfs": None,          # set by calibration
    "sample_rate": 16000,
    "channels": 1,
    "min_speech_ms": 300,
    "end_silence_ms": 1500,
    "response_timeout_s": 10,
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
    "end_silence_ms": (100, 10000, int),
    "response_timeout_s": (1, 120, int),
    "max_duration_s": (2, 300, int),
    "suppress_ms": (0, 5000, int),
}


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
        self._speech_ms = 0.0
        self._speech_started_at = None
        self._eos_at = None
        self._listen_at = None
        self._armed_at = None
        self._last_frame_at = None
        self._last_playback_at = 0.0
        self._last_event = None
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
            self.session += 1
            self.state = STATE_ARMED
            self.result = None
            self._armed_at = self._now()
            self._listen_at = None
            self._speech_ms = 0.0
            self._speech_started_at = None
            self._eos_at = None
            self._emit("interaction.armed", {"params": params})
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
            self._emit("interaction.listening")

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

    # -- provider callbacks (capture thread — bounded work only) ----------------
    def on_level(self, level_dbfs, speaking):
        with self._lock:
            if self.state not in (STATE_LISTENING, STATE_SPEECH,
                                  STATE_EOS):
                return                        # stale/idle frames ignored
            self._last_frame_at = self._now()
            if speaking:
                if self.state in (STATE_LISTENING, STATE_EOS):
                    self.state = STATE_SPEECH
                    self._eos_at = None
                    self._emit("interaction.speech_started",
                               {"level_dbfs": round(level_dbfs, 1)})
                self._speech_ms += _frame_ms(self._cfg)
            else:
                if self.state == STATE_SPEECH:
                    if self._speech_ms >= self._cfg["min_speech_ms"]:
                        self.state = STATE_EOS
                        self._eos_at = self._now()
                    else:
                        # noise blip below min_speech — discard, still
                        # listening; does not count as a response
                        self.state = STATE_LISTENING
                        self._speech_ms = 0.0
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
        if self.state == STATE_EOS and \
                (now - self._eos_at) * 1000 >= self._cfg["end_silence_ms"]:
            data = {"speech_ms": int(self._speech_ms),
                    "duration_s": round(now - (self._listen_at or now), 2)}
            self._emit("interaction.speech_ended", data)
            self._finish_locked(STATE_COMPLETE,
                                "interaction.response_complete", data)
            return
        if self.state == STATE_LISTENING and \
                (now - self._listen_at) >= self._cfg["response_timeout_s"]:
            self._finish_locked(STATE_TIMEOUT, "interaction.timeout",
                                {"reason": "no_response",
                                 "timeout_s":
                                 self._cfg["response_timeout_s"]})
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
                "suppressed": self.suppressed(),
                "provider": self.provider.status(),
                "config": dict(self._cfg),
                "last_event": self._last_event}

    def health(self):
        p = self.provider.status()
        return {"state": self.state,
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
