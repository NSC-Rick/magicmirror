"""Simulated Magic Mirror Runtime.

Implements the same method surface as RuntimeClient so Studio works end-to-end
with no Raspberry Pi. State transitions, diagnostics and event logs are
simulated — Studio always labels this data as simulated in the UI.
"""

import time
import uuid
from datetime import datetime, timezone

from shared import constants as C
from shared.schemas import ok, err, new_correlation_id


class SimulatedRuntime:
    """In-memory fake runtime bound to a Device row (mode='simulated')."""

    def __init__(self, device=None):
        self.device = device
        self.state = C.STATE_DORMANT
        self.character_id = getattr(device, "active_character_id", None)
        self._volume = 60
        self.started_at = time.time()
        self.current_asset = None
        self._events = []
        self._assets = {}  # asset_id -> meta
        self._experiences = {}
        self._log("runtime_startup", "Simulated runtime initialized")

    # -- helpers -----------------------------------------------------------

    def _log(self, event_type, message, severity="info", data=None):
        self._events.append({
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "severity": severity,
            "source": "simulated_runtime",
            "device_id": getattr(self.device, "id", None),
            "event_type": event_type,
            "message": message,
            "correlation_id": new_correlation_id(),
            "data": data or {},
            "simulated": True,
        })
        self._events = self._events[-500:]

    def _transition(self, target):
        if target not in C.RUNTIME_STATES:
            return err(C.ERR_INVALID_STATE, f"unknown state {target}")
        allowed = C.TRANSITIONS.get(self.state, [])
        if target not in allowed:
            return err(
                C.ERR_INVALID_STATE,
                f"cannot transition {self.state} -> {target}",
            )
        prev = self.state
        self.state = target
        self._log("state_transition", f"{prev} -> {target}")
        return ok({"state": self.state})

    # -- client-compatible API ---------------------------------------------

    def health(self):
        return ok({
            "status": "ok",
            "runtime": C.RUNTIME_NAME,
            "version": C.VERSION,
            "simulated": True,
            "device_id": getattr(self.device, "id", "sim-device"),
        })

    def status(self):
        return ok({
            "state": self.state,
            "active_character_id": self.character_id,
            "current_asset": self.current_asset,
            "volume": self._volume,
            "uptime_sec": round(time.time() - self.started_at, 1),
            "simulated": True,
        })

    def diagnostics(self):
        return ok({
            "uptime_sec": round(time.time() - self.started_at, 1),
            "cpu_percent": 4.2,
            "memory_percent": 31.5,
            "cpu_temp_c": None,
            "storage_free_mb": 8192,
            "state": self.state,
            "simulated": True,
        })

    def capabilities(self):
        return ok({
            "playback": ["video", "audio", "image"],
            "volume_control": True,
            "experiences": True,
            "simulated_events": True,
            "restart": True,
            "simulated": True,
        })

    def events(self, limit=100):
        return ok({"events": self._events[-limit:], "simulated": True})

    def assets(self):
        return ok({"assets": list(self._assets.values()), "simulated": True})

    def upload_asset(self, file_path, meta):
        asset_id = meta.get("asset_id") or uuid.uuid4().hex
        self._assets[asset_id] = dict(meta, asset_id=asset_id, simulated=True)
        self._log("asset_transfer", f"simulated upload {asset_id}",
                  data={"asset_id": asset_id})
        return ok({"asset_id": asset_id, "checksum_verified": True})

    def play(self, asset_id=None, path=None, loop=False, media_type=None):
        if self.state in (C.STATE_DORMANT,):
            self._transition(C.STATE_AWAKENING)
        self.current_asset = asset_id or path
        self._log("playback_started", f"simulated playback of {self.current_asset}",
                  data={"loop": loop})
        return ok({"playing": self.current_asset, "state": self.state})

    def stop(self):
        self.current_asset = None
        self._log("playback_stopped", "simulated playback stopped")
        return ok({"stopped": True, "state": self.state})

    def black(self):
        self.current_asset = None
        if self.state != C.STATE_DORMANT:
            # Force-return to dormant; black is always a legal recovery target.
            prev = self.state
            self.state = C.STATE_DORMANT
            self._log("state_transition", f"{prev} -> {C.STATE_DORMANT}")
        self._log("playback_stopped", "display returned to black")
        return ok({"state": self.state, "black": True})

    def set_volume(self, level):
        try:
            self._volume = max(0, min(100, int(level)))
        except (TypeError, ValueError):
            return err(C.ERR_VALIDATION, "volume must be 0-100")
        return ok({"volume": self._volume})

    def volume(self, level):
        return self.set_volume(level)

    def select_character(self, character_id):
        self.character_id = character_id
        self._log("character_selected", f"active character {character_id}")
        return ok({"active_character_id": character_id})

    def deploy_experience(self, experience):
        self._experiences[experience["id"]] = experience
        self._log("experience_executed", f"experience {experience['id']} deployed")
        return ok({"deployed": experience["id"]})

    def execute_experience(self, experience_id=None, experience=None):
        exp = experience or self._experiences.get(experience_id)
        if not exp:
            return err(C.ERR_NOT_FOUND, "experience not deployed")
        self._log("experience_executed", f"experience {exp['id']} executed",
                  data={"steps": len(exp.get("steps", []))})
        # Simulate running the steps synchronously in-memory.
        for step in exp.get("steps", []):
            action = step.get("action")
            params = step.get("params", {})
            if action in (C.ACTION_PLAY_VIDEO, C.ACTION_PLAY_AUDIO, C.ACTION_LOOP_MEDIA):
                self.current_asset = params.get("asset_id")
            elif action == C.ACTION_SET_VOLUME:
                self.set_volume(params.get("volume", self._volume))
            elif action == C.ACTION_SET_STATE:
                self._transition(params.get("state", self.state))
            elif action == C.ACTION_BLACK:
                self.black()
        return ok({"executed": exp["id"], "state": self.state})

    def stop_experience(self):
        self._log("playback_stopped", "experience execution stopped")
        return ok({"stopped": True})

    def simulate_event(self, event_name, params=None):
        self._log("simulated_event", f"simulated event: {event_name}",
                  data=params or {})
        if event_name == "presence" and self.state == C.STATE_DORMANT:
            self._transition(C.STATE_AWAKENING)
        return ok({"event": event_name, "state": self.state})

    def restart(self):
        self.started_at = time.time()
        self.state = C.STATE_DORMANT
        self._log("runtime_startup", "simulated runtime restarted")
        return ok({"restarted": True})
