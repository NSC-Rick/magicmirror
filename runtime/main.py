"""Magic Mirror Runtime — entry point.

Runs standalone on the Pi (no Studio required). Loads config, wires the
state machine, media engine, asset store, sequence engine and REST API.
"""

import json
import logging
import sys
import threading
import time
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    __package__ = "runtime"

from flask import Flask

from shared import constants as C
from .config import Config
from .state_machine import StateMachine, InvalidTransition
from .media_engine import MediaEngine
from .asset_manager import AssetManager
from .event_manager import EventManager
from .sequence_engine import SequenceEngine
from .api import create_api
from . import diagnostics

log = logging.getLogger("runtime")


class RuntimeContext:
    def __init__(self, config):
        self.config = config
        self.events = EventManager(config.log_file)
        self.sm = StateMachine(
            timeouts=config.state_timeouts,
            on_transition=self._on_transition)
        self.media = MediaEngine(config)
        self.assets = AssetManager(config.media_dir)
        self.sequences = SequenceEngine(self.sm, self.media, self.events,
                                        self.assets)
        self.active_character = None
        self.experiences = {}
        self._exp_file = Path(config.media_dir) / ".experiences.json"
        self._restart_requested = False
        self._load_experiences()

        self.events.log("runtime_startup",
                        f"{C.RUNTIME_NAME} {C.VERSION} started",
                        device_id=config.device_id,
                        data={"backend": self.media.backend.name,
                              "orientation": config.orientation})
        self.sm.transition(C.STATE_DORMANT, "startup complete")
        if config.orientation == "portrait":
            log.info("Portrait orientation configured — ensure the OS "
                     "display is rotated accordingly")

    # -- state ------------------------------------------------------------

    def _on_transition(self, prev, new, reason):
        self.events.log("state_transition", f"{prev} -> {new}",
                        device_id=self.config.device_id,
                        data={"from": prev, "to": new, "reason": reason})

    # -- media ops ----------------------------------------------------------

    def play_media(self, path, loop=False, media_type=None, label=None,
                   corr=None):
        """Single entry point for playback — serializes through the SM so
        overlapping commands can't produce inconsistent state."""
        self.sequences.stop()  # a manual command cancels a running sequence
        self.media.play(path, loop=loop, media_type=media_type)
        if self.sm.state == C.STATE_DORMANT:
            try:
                self.sm.transition(C.STATE_AWAKENING, "playback start")
            except InvalidTransition:
                pass
        self.sm.context["current_asset"] = label or path
        self.events.log("playback_started", f"playing {label or path}",
                        device_id=self.config.device_id,
                        correlation_id=corr,
                        data={"loop": loop, "backend": self.media.backend.name})

    def stop_playback(self, corr=None):
        self.media.stop()
        self.sm.context["current_asset"] = None
        self.events.log("playback_stopped", "playback stopped",
                        device_id=self.config.device_id, correlation_id=corr)

    def go_dormant(self, corr=None):
        self.sequences.stop()
        self.media.black()
        self.sm.context["current_asset"] = None
        if self.sm.state != C.STATE_DORMANT:
            self.sm.force(C.STATE_DORMANT, "return to black")
        self.events.log("playback_stopped", "display black, dormant",
                        device_id=self.config.device_id, correlation_id=corr)

    # -- events --------------------------------------------------------------

    def handle_simulated_event(self, name, params, corr=None):
        self.events.log("simulated_event", f"simulated event: {name}",
                        device_id=self.config.device_id,
                        correlation_id=corr, data=params)
        if name == "presence" and self.sm.state == C.STATE_DORMANT:
            self.sm.transition(C.STATE_AWAKENING, "presence detected")
        elif name == "presence_lost" and self.sm.state == C.STATE_IDLE:
            try:
                self.sm.transition(C.STATE_DEPARTING, "presence lost")
            except InvalidTransition:
                pass
        return {"event": name, "state": self.sm.state}

    # -- experiences -----------------------------------------------------------

    def _load_experiences(self):
        try:
            self.experiences = json.loads(self._exp_file.read_text())
        except (OSError, ValueError):
            self.experiences = {}

    def save_experiences(self):
        try:
            self._exp_file.write_text(json.dumps(self.experiences, indent=2))
        except OSError:
            pass

    # -- system -----------------------------------------------------------------

    def diag(self):
        return diagnostics.collect(self.config.media_dir)

    def request_restart(self):
        """Graceful in-process restart: stop playback, reset to dormant.
        A full process restart is handled by systemd (Restart=always)."""
        self.go_dormant()
        self.sm.force(C.STATE_INITIALIZING, "restart requested")
        self.sm.transition(C.STATE_DORMANT, "restart complete")
        self.events.log("runtime_startup", "runtime restarted (soft)",
                        device_id=self.config.device_id)


def create_app(config=None):
    config = config or Config.load()
    ctx = RuntimeContext(config)
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = \
        int(config.max_upload_mb) * 1024 * 1024
    app.register_blueprint(create_api(ctx))
    app.ctx = ctx
    return app


def main():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s")
    config = Config.load()
    if getattr(config, "_token_ephemeral", False):
        log.warning("No api_token configured — generated an ephemeral "
                    "development token. Set api_token in config.yaml or "
                    "MM_API_TOKEN for real devices.")
        log.warning("Ephemeral token for this session: %s", config.api_token)
    app = create_app(config)
    app.run(host=config.host, port=config.port, debug=False,
            threaded=True)


if __name__ == "__main__":
    main()
