"""Guest Interaction Engine (GIE) — runtime-owned response detection.

Pluggable audio-input providers (simulated for tests/labs, ALSA
arecord for USB mics on the Pi) feed a session state machine that
publishes normalized `interaction.*` events to the Experience Director.
"""

from .engine import (CALIBRATION_DEFAULTS, INTERACTION_DEFAULTS,
                     InteractionEngine, make_provider,
                     validate_interaction_config)
from .providers import (ArecordMicProvider, AudioInputProvider,
                        SimulatedMicProvider, arecord_devices)

__all__ = ["CALIBRATION_DEFAULTS", "INTERACTION_DEFAULTS",
           "InteractionEngine", "make_provider",
           "validate_interaction_config", "ArecordMicProvider",
           "AudioInputProvider", "SimulatedMicProvider",
           "arecord_devices", "create_interaction_engine"]


def create_interaction_engine(cfg=None, events_log=None,
                              on_director_event=None,
                              playback_active=None, persist_cb=None):
    """Runtime wiring entry point."""
    cfg = cfg or {}
    engine = InteractionEngine(cfg=cfg, events_log=events_log,
                               on_director_event=on_director_event,
                               playback_active=playback_active,
                               persist_cb=persist_cb)
    return engine
